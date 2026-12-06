"""Projections v0: derived views over the event log. Pure functions, no state of their own, rebuildable at any time.

The log is the truth: drop any projection and rebuild it from `store.iter_events()`. A run.summary event (written when the
store prunes a run) is a DELTA over the pruned events, so a run's totals are its summaries plus its live events. Each event is
counted once by event_id even if a caller passes the same event twice.

RULE FOR STREAM READERS (a reader that keeps running totals and only reads events with seq above what it has seen):
a run.summary carries `replaces_through_seq`, the highest seq of the events it replaced (they are deleted from the store).
If the reader already counted ANY event of that run, adding the summary on top would count the pruned events twice. So for
every run in `stale_runs(counted_runs, new_events)` the reader must drop its totals for that run and rebuild the run from the
store (`store.events(run_id=...)`: summaries and live events together, which is what the functions below compute). A reader
that never counted the run simply adds the summary. The same rebuild applies when the store reports `reassigned > 0` from
append(): an event moved to another run (a better owner was found) keeps its seq, so a running total cannot see the move.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from . import test_scope

TOKEN_KEYS = ("input", "output", "cache_read", "cache_write")


def stale_runs(counted_runs, new_events) -> set[str]:
    """Run ids a stream reader must rebuild: `counted_runs` are the runs it has already counted events for; `new_events`
    are (seq, event) pairs it just read. A run is stale when a new run.summary arrives for a run it already counted."""
    return {e["run_id"] for _, e in new_events if e["type"] == "run.summary" and e["run_id"] in counted_runs}


@dataclass
class RunRow:
    run_id: str
    parent_run_id: str | None
    root_run_id: str
    link: str | None
    agent_kind: str
    start: str
    last_seen: str
    outcome: str = "unknown"
    model: str | None = None
    events: int = 0
    _model_ts: str = field(default="", repr=False)
    _end_ts: str = field(default="", repr=False)


def _unique(events):
    seen = set()
    for event in events:
        if event["event_id"] not in seen:
            seen.add(event["event_id"])
            yield event


def runs(events) -> dict[str, RunRow]:
    """One row per run: id, parent, root, start, last seen, outcome, model."""
    rows: dict[str, RunRow] = {}
    for event in _unique(events):
        data, etype, ts = event["data"], event["type"], event["ts"]
        row = rows.get(event["run_id"])
        if row is None:
            row = rows[event["run_id"]] = RunRow(event["run_id"], event["parent_run_id"], event["root_run_id"],
                                                 event["link"], event["agent"]["kind"], ts, ts)
        row.start = min(row.start, data["first_ts"] if etype == "run.summary" else ts)
        row.last_seen = max(row.last_seen, ts)
        row.events += data["events"] if etype == "run.summary" else 1
        if etype in ("usage", "run.started", "run.summary") and data.get("model"):
            model_ts = "" if etype == "run.started" else ts  # run.started's model only fills a gap
            if model_ts >= row._model_ts:
                row.model, row._model_ts = data["model"], model_ts
        if etype == "run.ended" and ts >= row._end_ts:
            row.outcome, row._end_ts = data["outcome"], ts
        elif etype == "run.summary" and not row._end_ts and data["outcome"] != "unknown":
            row.outcome = data["outcome"]
    return rows


def _add(total: dict, source: dict, requests: int = 0) -> None:
    for key in TOKEN_KEYS:
        total[key] = total.get(key, 0) + source[key]
    total["requests"] = total.get("requests", 0) + requests


def _usage(events, key_of) -> dict:
    totals: dict = {}
    for event in _unique(events):
        if event["type"] == "usage":
            _add(totals.setdefault(key_of(event, None), {}), event["data"], 1)
        elif event["type"] == "run.summary":
            for day, *vals in event["data"]["days"]:
                key = key_of(event, day)
                if key is not None:
                    _add(totals.setdefault(key, {}), dict(zip(TOKEN_KEYS, vals)), 0)
    return totals


def usage_by_run(events) -> dict[str, dict]:
    """Token totals per run: {run_id: {input, output, cache_read, cache_write, requests}} (requests excludes pruned ones)."""
    return _usage(events, lambda e, day: e["run_id"])


def usage_by_root(events) -> dict[str, dict]:
    """Token totals per root run (a session and all its subagents)."""
    return _usage(events, lambda e, day: e["root_run_id"])


def usage_by_day(events) -> dict[str, dict]:
    """Token totals per UTC day (YYYY-MM-DD)."""
    return _usage(events, lambda e, day: day if day is not None else e["ts"][:10])


# --- A2: status, attention, families, the live board ---------------------------------------------------------------------
# Status is stored as OBSERVATIONS (run.status: status + waiting_for at a source ts), never as transitions. The tracker below
# derives transitions by ordering observations by (ts, seq): ties and sources that arrive out of order are fine because the
# order is recomputed, not appended. run.ended counts as an `ended` observation at its ts, so a run that is observed again
# later (a resumed session) reopens. Runs with no registry observation (subagents, CLI sessions the registry does not list,
# history from before the collector ran) get a status derived from transcript activity.
#
# Events must be fed in store order (seq order, as store.iter_events() / store.events() return them): the position is the
# tie-breaker. Feeding the same events in chunks gives the same snapshot as feeding them at once (rebuild == incremental).

LIVE_STATUSES = frozenset({"starting", "working", "waiting_input", "waiting_approval", "idle", "stopping"})
ATTENTION_STATUSES = ("waiting_approval", "waiting_input")
ACTIVE_WINDOW_S = 120.0  # transcript activity this recent counts as "working" when no registry observation exists
FAILED_WINDOW_S = 24 * 3600.0  # failed runs stay on the attention list this long
IGNORED_TYPES = frozenset({"usage.reported"})  # A3d: the instance's own usage ledger: read by the API's usage only
# B7: the launcher's facts about an owned run (schema.LAUNCH_TYPES) are read by the API's launches answer, never by status:
# the run's status comes from its transcript and hooks, like any other run.
IGNORED_TYPES = IGNORED_TYPES | {"run.launched", "launch.stop_requested", "launch.ended"}
IGNORED_TYPES = IGNORED_TYPES | {"review.verdict", "fix.reported"}  # B8a: a reviewer's verdict, a fix round's counts
IGNORED_TYPES = IGNORED_TYPES | {"launch.requested", "launch.request_ended"}  # B8c: launch requests (history only)
# B8b: a stage-end checks command's facts and a harness version are read by the API only (never a status or attention);
# an eval.score is a script run's activity (below), so a loop that keeps scoring stays live and a silent one goes stale
IGNORED_TYPES = IGNORED_TYPES | {"checks.command", "harness.proposed", "harness.accepted", "harness.rejected"}
# C5b: a loop's own facts (its start and stop, its promotion cards) are read by the API only
IGNORED_TYPES = IGNORED_TYPES | {"loop.started", "loop.stopped", "loop.card"}
SCRIPT_ACTIVITY_TYPES = frozenset({"eval.score"})
MAX_OBSERVATIONS = 64  # per run, newest by (ts, seq): enough history for transitions, bounded memory
MAX_FAMILY_DEPTH = 32
# A3b: a run that is idle (or unknown) with no activity for LONGER than this is "stale": left out of the live board and its
# counts (listed apart as "older idle"), never ended. The store and history are unchanged, and any activity makes it live
# again at once. Attention (waiting, failed) never consults it.
STALE_IDLE_S = 6 * 3600.0
STALE_STATUSES = frozenset({"idle", "unknown"})
# A3b: activity that is NEWER than a REGISTRY `idle` observation and recent (ACTIVE_WINDOW_S) means the run is working: a
# desktop session started before the hooks has only the registry, which can keep saying idle while the session runs tools
# (the "Idle while working" report). A turn.ended as the newest activity keeps it idle. A hook's idle (Stop) is never
# overridden (fix round: a late PostToolUse, held by hook_ingest, must not undo a Stop through its tool.ended).
OVERRIDABLE_BY_ACTIVITY = frozenset({"idle"})
_ALLOW_LIKE = frozenset({"allow", "accept"})
_DENY_LIKE = frozenset({"deny", "reject"})


def decision_class(decision: str | None) -> str:
    """Readers' view of approval.decided.decision: real transcripts write accept/reject, the docs say allow/deny. The stored
    value is never rewritten (A2 decision); readers group with this. Anything else is returned as it is ("ask", "other"...)."""
    if decision in _ALLOW_LIKE:
        return "allow"
    if decision in _DENY_LIKE:
        return "deny"
    return decision or "other"


def _flag(value) -> bool | None:
    """CS fix round M1: a stored boolean as it is, anything else (absent, null, a forged non-boolean) unknown."""
    return value if type(value) is bool else None


def _parse_ts(ts: str) -> float:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp()


@dataclass
class RunStatus:
    run_id: str
    status: str
    waiting_for: str | None
    since: str  # when the run entered `status` (source clock)
    source: str  # "observed" (run.status / run.ended) | "transcript" (derived from activity) | "none"
    outcome: str
    parent_run_id: str | None
    root_run_id: str
    link: str | None
    desktop_id: str | None = None
    model: str | None = None
    effort: str | None = None
    permission_mode: str | None = None
    archived: bool | None = None
    transitions: list = field(default_factory=list)  # [(ts, status, waiting_for)], oldest first
    pid: int | None = None  # the pid of the latest observation that names one (the live instance after a resume)
    last_active: str = ""  # A3b: the newest activity of any kind (an observation, transcript activity, a run.info)
    stale: bool = False  # A3b: idle or unknown, and nothing happened for longer than STALE_IDLE_S
    # A4: (status, entered_at) of the status the run was in just before its retained observations, when older ones were
    # trimmed (MAX_OBSERVATIONS): a run whose whole window is one status entered it at `entered_at`, not at the window's start
    entered_before: tuple | None = None
    turn: "TurnFacts | None" = None  # B4: what your_turn.py and stuck.py read (turn ends, prompts, tool results, retries)
    # CS fix round M1: the desktop index's spawnedFrom.wakeParent for a side session (the latest run.info): True, False,
    # or None (unknown: not a side session, no desktop entry, an older index). Read by your_turn.quiet_side_session only.
    wake_parent: bool | None = None
    # 5.2 focus-seen: the newest run.info.last_focused_ts (the desktop app's lastFocusedAt: when the user last switched
    # into the chat), or None. Read by your_turn.your_turn only (a focus at or after the turn end is a seen mark); it is
    # never served in any answer.
    last_focused: str | None = None
    # 5.2 BG: an idle run's open background work, "tests" | "other" (BG_LABELS), else None. Read by the board, the
    # status route's rows and your_turn (its row waits while background work is open)
    background: str | None = None
    # 5.2 BG (fix round 5): the status _derive replaced with "idle" only because background work was open
    # ("unknown" | "ended"), so a later pass that closes the work can put it back. Never served.
    bg_promoted_from: str | None = None
    # 5.2 ETA: the start ts of the first-started open test item (only while `background` is "tests"), else None. Read by
    # eta.run_eta only, which serves it beside the usual duration
    bg_tests_since: str | None = None
    # 5.2 BW: ((start, closed at, "tests" | "other"), ...) of the run's background items that are closed at snapshot
    # time, by the rule that judges them open (bg_closed). Read by your_turn only (work_ended_at); never served
    bg_closed: tuple = ()
    # 5.2 BW: the start of the open tool call that makes this run "working" (OPEN_CALL_CAP_S), else None. Read by
    # your_turn only (a run in a tool call is not "finished"); never served
    open_call: str | None = None
    # 5.2 BW fix round: the parent-side completion whose grace closes this subagent's open items (COMPLETION_GRACE_S),
    # else "". Read by _bg_session_exit only (the same rule); never served
    bg_grace: str = ""
    # 5.2 BC fix round: the anchors that rule (_grace_of: ((ts, the subagent's own doing after it or ""), ...)); bg_grace
    # is the newest with nothing after it. Read by _bg_session_exit only; never served
    bg_anchors: tuple = ()
    # 5.2 TL: the end-of-turn label that applies now (label_of: "needs_you" | "your_turn" | "continuing"), else None.
    # Read by your_turn only (a "needs_you" label has already made the row waiting_input); never served
    turn_label: str | None = None
    # 5.2 D8x: for a subagent under a loop's grader session (link "subagent" hops up to a run with link "loop"): the
    # ancestors from its parent up to that grader, then the grader's own parent (the loop run), from the resolved family
    # edges (grader_path). Else (). Read by named_project only (through api._named_project and status_route.row_label);
    # never served
    grader_path: tuple = ()
    # 5.3 E2b item 2: the run's own open background work at snapshot time, "tests" | "other", WHATEVER its status (the
    # served `background` is an idle run's only), else None. Read by stuck.py only (a run waiting on its own background
    # work is never "may be stuck"); never served
    own_work: str | None = None
    # 5.3 E2b item 7: the newest turn start of any source (every turn.prompted, a turn.started; _RunState.turn_begun),
    # else "". Read by finished_mark_holds only (a new turn start ends a Mark finished); never served
    turn_begun: str = ""
    # 5.3 E2b item 7: the user's Mark finished is in force on this row (apply_marks: the collector's mark, judged by
    # finished_mark_holds). Read by done_row and your_turn; never served (the row's place, the Finished fold, says it)
    marked_finished: bool = False
    # 5.3 E2b item 5: the user pressed Seen on this run's failure (apply_marks: a seen mark at or after the failure's
    # `since`). Read by needs_attention and alerts.current_reason (off Needs you, its count and its alert); never served
    failure_seen: bool = False

    def seconds_in_status(self, now: datetime) -> float:
        return max(0.0, now.timestamp() - _parse_ts(self.since))


@dataclass
class _RunState:
    first_parent: str | None = None
    first_root: str | None = None
    first_link: str | None = None
    obs: list = field(default_factory=list)  # [(ts, seq, status, waiting_for, event_id)] sorted, bounded
    ended_outcome: tuple = ("", -1, "unknown")  # (ts, seq, outcome) of the latest run.ended
    last_activity: str = ""
    last_activity_kind: str = ""
    busy_since: str = ""  # A3b: the first activity after the latest turn.ended (when the current turn's work began)
    info: tuple = ("", -1, None)  # (ts, seq, run.info event) latest
    focused: str = ""  # 5.2: the newest last_focused_ts of any run.info (an older event never moves it back)
    model: tuple = ("", None)
    pid: tuple = ("", -1, None)  # (ts, seq, pid) of the latest observation carrying a pid
    registry_obs: set = field(default_factory=set)  # A3b: event ids of the retained observations the registry made
    trimmed: tuple = ("", "", "")  # A4: (ts, status, entered_at) of the newest trimmed observation and when its status began
    b4: "_TurnState" = field(default_factory=lambda: _TurnState())  # B4
    born: int = field(default=0, compare=False)  # B6b: the feed position that created it (the tracker's own order)
    # wi-n: the API's meta rule (api.AgentsView._feed), kept here so the collector's status judgement needs no store read:
    # the run's stored agent kind (its first verified event's) and its client-script mark (/ingest/report's runs)
    kind: str | None = None
    client_script: bool = False
    # 5.2 BG: item -> [start ts, end ts, label] of the run's background items (bg.started / bg.ended), bounded
    bg: dict = field(default_factory=dict)
    # 5.2 ETA fix round: item -> [scope, how] of those items (bg.started.scope "focused", bg.ended.how of the earliest
    # end), only when given (an older event has neither: a "suite" item, an end as before); the same keys as `bg`
    bg_meta: dict = field(default_factory=dict)
    # 5.2 ETA: the run's own repo key as the views name a run (api's meta project, kept here so eta.repo_of needs no
    # store read): the first run.started's project_label (a salted hash or a user label). Its launch repo's project is
    # the tracker's _launch_projects (a run.launched never makes a run here)
    project: str | None = None
    # 5.2 BW: item -> [start ts, due ts or ""] of a wake-up's or a monitor's item (bg.started.wait), from its earliest
    # start: it closes by itself at that time (its own limit plus WAIT_MARGIN_S); the same keys as `bg`
    bg_due: dict = field(default_factory=dict)
    # 5.2 BW, the open-call rule: tool_use_id -> start ts of recent tool calls, tool_use_id -> ts of their results (both
    # bounded, the oldest by ts go first, so the result is order-free), the newest activity that is not a tool call or
    # result (a usage record, a turn end), and the event ids of the retained idle observations that are no turn end (a
    # SessionStart hook's: SOFT_IDLE_REASONS)
    calls: dict = field(default_factory=dict)
    call_ends: dict = field(default_factory=dict)
    last_other: str = ""
    soft_obs: set = field(default_factory=set)
    # 5.2 BW fix round: the newest turn starts (a hook's turn.prompted from a prompt or a wake-up, a turn.started), by
    # ts, bounded: a wake-up ends at the first one after its start
    turn_starts: list = field(default_factory=list)
    # 5.2 BC fix round: the newest run.ended ts (sorted, bounded: MAX_TURN_ENDS), a subagent's turn ends the grace reads,
    # and its activity by minute ({"YYYY-MM-DDTHH:MM": [earliest ts, newest ts]}, the newest MAX_ACTIVE_MINUTES), so
    # "did it do anything in the grace after this turn end" is answered from the events alone (order-free)
    turn_ends: list = field(default_factory=list)
    active_minutes: dict = field(default_factory=dict)
    # 5.2 TL: (ts, label) of the newest turn.labeled (the louder label on a tie, order-free), and the newest turn start of
    # ANY source (every turn.prompted, a turn.started): a label ends at the next one (label_of)
    label: tuple = ("", None)
    turn_begun: str = ""
    tool_begun: str = ""  # (TL review 1) the newest tool.started of the run: work after a label ends it
    # (TL fix round 1) the newest hook tool.started, kept apart: the hooks are async, so the label's own call's
    # PreToolUse can arrive just after the label (LABEL_HOOK_LAG_S)
    hook_tool_begun: str = ""
    # (TL fix round 2) the run's Agent calls: tool_use_id -> start ts (the newest MAX_CALLS): one open at the label's time
    # means a subagent may have posted it under this session's id
    agent_calls: dict = field(default_factory=dict)
    # (TL fix round 2, second) the starts of the run's transcript calls that ran tools/turn_label.py (label_call), newest
    # MAX_LABEL_CALLS: they tell the session's own label from a subagent's
    label_calls: list = field(default_factory=list)
    # (5.2 FX2, D9 S-M1 review) every label value seen -> its newest MAX_PER_LABEL ts (sorted), kept per value so a
    # flood of one forged value never pushes out the session's own label: label_of reads which labels its call answers
    labels_seen: dict = field(default_factory=dict)
    # (5.2 FX2 review M1) the earliest MAX_IDLE_SEEN idle observation times at or after the last activity: the turn's
    # first end, which bounds a held label (_hold_open); later idles (a forger's Stops) are the ones dropped
    idle_seen: list = field(default_factory=list)


# --- 5.2 BG: background work (docs/briefs/s5-2-background-work.md) ----------------------------------------------------------
# An idle run that started background work (a background command, a background agent) that has not ended shows the
# sub-state "background", labelled "tests" when an open item is a test run (tests win), else "other" (an agent counts as
# other). An item is open while it has a start and no end, and closes: at its end (bg.ended: the notice, a stop, a start
# that never ran), when the run ends (a top-level run's end at or after its start: a session's exit takes its commands
# with it), when the run goes stale, or BG_CAP_S after it began (a lost end never shows background for ever). A
# subagent's end does NOT close its items: a subagent that ends its turn waiting on its own background work is shown as
# idle with background under its parent (not ended) until they close. Folded per run from the events alone (order-free:
# the earliest start and the earliest end of an item), so a restart or a refold rebuilds the same state.
BG_TYPES = frozenset({"bg.started", "bg.ended"})
BG_CAP_S = 6 * 3600.0  # = STALE_IDLE_S: an idle run is stale by then anyway
MAX_BG_ITEMS = 32  # per run: the oldest closed items go first, then the oldest open ones
MAX_AGENT_ENDS = 4096  # background agents' ends kept by the tracker (the oldest go first)
ETA_TYPES = frozenset({"bg.started", "bg.ended", "run.started", "run.ended"})  # 5.2 ETA fix round: what it reads
MAX_LAUNCH_PROJECTS = 500  # 5.2 ETA: launched runs' repos kept by the tracker (api.MAX_LAUNCHES_KEPT: a test checks)
BG_LABELS = ("tests", "other")  # the served sub-state labels (schema.BG_LABEL's "agent" is served as "other")
# 5.2 BW (docs/briefs/s5-2-bg-subagent-wait.md): a wake-up (ScheduleWakeup) or a monitor (Monitor) is a background
# item labelled "other" with `wait` set and its own time limit (`limit_s`: the wake-up's delay, the monitor's timeout).
# It closes like any item, and also by itself WAIT_MARGIN_S after that limit (a lost end, a wake-up whose next turn
# never came). The adapter ends a wake-up at the session's next prompt, at a ScheduleWakeup with stop, or when a new one
# replaces it; a monitor at its notice or a stop.
WAIT_KINDS = frozenset({"wakeup", "monitor"})
WAIT_MARGIN_S = 300.0
MAX_WAIT_LIMIT_S = 6 * 3600  # = schema's bound on bg.started.limit_s (BG_CAP_S closes any item by then anyway)
# 5.2 BW: a parent-side end of a background agent item closes the subagent's own items only when it is a stop
# (bg.ended.how "stop": TaskStop, or a notice whose status is not a completion) or a start that never ran ("error"), or
# an older end without `how` (as before). A completion ("notice") closes nothing: the subagent may have ended its turn
# to wait on its own background work, which then closes by its own notice, a stop, the cap, staleness or the session's
# exit.
AGENT_END_CLOSES = frozenset({"stop", "error", None})
# 5.2 BW fix round (review finding 1): a completion closes nothing at once, but a subagent that does nothing of its own
# after its newest completion (it did not resume) had its turn's end: its items still open then close by this grace
# after that completion, by label (a full test suite takes 30 to 42 min under load; anything else 10 min). A wait
# (wake-up, monitor) keeps its own time and margin instead. A resume (activity newer than the completion) clears the
# grace; the next completion starts a new one. Ends stored by adapter 1.9.0 carry how "notice": they get the grace too.
# 5.2 BC (docs/briefs/s5-2-bg-close.md): a resumed subagent's later turns bring no new parent-side completion (one end
# per item), so each of its own turn ends (its run.ended) is a grace anchor too, unless a tool call was still waiting
# for its result then (a quiet end the adapter gives mid-call). Subagents only (foreground ones too). Fix round: an
# item closes at the FIRST anchor at or after its start whose grace passed with nothing of the subagent's own inside it
# (no activity, no observation other than idle or ended), plus that grace, and stays closed whatever a later resume
# does; a resume inside the grace voids that anchor (the next one counts). The newest completion is an anchor the same
# way (its own times only: one kept per subagent).
COMPLETION_GRACE_S = {"tests": 3600.0, "other": 600.0, "agent": 600.0}
# 5.2 FN (docs/briefs/s5-2-finished-notice.md): each completion notice of a background agent is a bg.notice on its
# parent's run, with a fixed state. A "finished" notice (the helper stopped with no background work of its own left)
# closes the helper's items begun by then, at that notice, as a stop does (waits too); a "waiting" notice closes
# nothing (the grace above stays the rule). Items begun after it (a resume) are open by the usual rules. Kept per
# subagent as a sorted set of times (the newest MAX_FINISHED), so any order and a refold give the same answer. The
# grace and the cap remain the safety net for a helper with no notice at all.
# 5.2 WN (docs/briefs/s5-2-wn-waiting-notice.md): a "waiting" notice says the helper still runs work of its own, so a
# grace anchor (a completion or a turn end of the subagent) followed at or after it by a "waiting" notice, with nothing
# of the subagent's own in between, is no grace anchor: its items close only at their own end, a stop, a later
# "finished" notice, staleness, the session's exit or BG_CAP_S. A resume after the notice brings the usual rules back
# (its next turn end is a new anchor). The "waiting" times are kept per subagent like the "finished" ones.
NOTICE_TYPE = "bg.notice"
MAX_FINISHED = 32
MAX_TURN_ENDS = 32  # per run: the newest run.ended times kept for the grace
MAX_ACTIVE_MINUTES = 512  # per run: minutes with activity kept (more than BG_CAP_S's 360: every one an open item spans)
# 5.2 BW fix round (review finding 4): a wake-up also ends at the run's first turn start after it (a hook's
# turn.prompted from these sources, or a turn.started). A task's notice ("system") or a poll event wakes the agent but
# leaves the wake-up scheduled, as the adapter's rule; a monitor runs across turns and ends on its own notice.
WAKE_PROMPT_SOURCES = frozenset({"user", None, "sdk", "loop_wakeup", "schedule_wakeup"})
MAX_TURN_STARTS = 32
# 5.2 BW, the open-call rule: a run whose newest activity is a tool call (any tool, from the transcript or a hook) with
# no result yet is "working", whatever idle observation came before it, and whatever idle that is no turn end came after
# it (the desktop's registry, a SessionStart hook: SOFT_IDLE_REASONS). A real turn end after the call (a transcript
# turn.ended, a Stop hook's idle), a waiting status, the run's end, a parent-side stop of the subagent after the call
# (_agent_ends), or OPEN_CALL_CAP_S past the call's start give
# today's rules back. The cap: Bash and PowerShell allow a foreground command up to 10 min, plus 2 min of margin; past
# it the stuck check can flag the run. Pairs a call with its result by tool_use_id only.
OPEN_CALL_CAP_S = 12 * 60.0
SOFT_IDLE_REASONS = frozenset({"startup", "resume", "clear", "fork"})  # = hook_ingest.SESSION_START_STATUS (a test)
MAX_CALLS = 32  # per run: the newest calls (and, at twice this, results) kept, by ts
# a call that waits on the user (a question, the plan's approval) is not work: never an open call, so a session asking
# the user is never shown as working because of it
USER_WAIT_TOOLS = frozenset({"AskUserQuestion", "ExitPlanMode"})

# --- 5.2 TL: the end-of-turn label (docs/briefs/s5-2-turn-label.md) --------------------------------------------------------
# An agent ends its turn with one fixed label (tools/turn_label.py -> turn.labeled): "needs_you", "your_turn" or
# "continuing". It is the agent's own word for the turn it is ending, so it applies to the FIRST turn end at or after it
# (a transcript turn.ended that is the run's newest activity, or a newest observation "idle" that nothing newer
# followed), at most LABEL_LEAD_S after it, until a new turn begins: any turn.prompted (the user's, a wake-up's, a task
# notice's) or turn.started after it, or any activity after that end (the fallback without hooks: the next turn's work).
# It lapses STALE_IDLE_S after the end (the age Your turn and staleness stop at). A subagent's label is never read (the
# command names the session; a subagent's end is not a turn of the user's). No label: today's rules, unchanged.
#   * needs_you: the row is "waiting_input" (LABEL_WAITING) from the turn end, whatever background work is open: on the
#     Needs you list, with its alert, on the board as waiting (only from idle or unknown: never over working, a real
#     wait, or an ended session).
#   * your_turn: Your turn even with background work open (your_turn.your_turn skips the background hold); the row
#     keeps its background sub-state and words.
#   * continuing: never Your turn (no alert); the row stays Idle · background, or Idle.
#   * done (5.2 SY, docs/briefs/s5-2-side-session-turn.md): "my work is finished and my result has gone to my planner".
#     An idle row with it is a done row (done_row): never Your turn (no alert, no sound), off the board (Running now and
#     its counts) and in the live answer's `finished` list instead, its pill "done"; its background work and family
#     summary are still served on that row. A new turn clears it as any label.
TURN_LABELS = ("needs_you", "your_turn", "continuing", "done")  # = schema.TURN_LABEL (a test checks); the louder first on a tie
LABEL_LEAD_S = 5 * 60.0  # the label is the turn's last action, posted while its own command runs: only the final
# message comes between it and the turn end (TL review 1: was 15 min; any tool call after the label ends it anyway)
LABEL_HOOK_LAG_S = 2.0  # (TL fix round 1) a hook tool.started this soon after the label is the label's own call's
AGENT_TOOLS = frozenset({"Agent", "Task"})  # (TL fix round 2) the calls that run a subagent
LABEL_CALL_BEFORE_S = 60.0  # (TL fix round 2) a label call's record time is this much before the label at most
MAX_LABEL_CALLS = 8  # (TL fix round 2) per run: the newest label calls kept
LABEL_AGENT_CAP_S = 2 * 3600.0  # (TL fix round 2) an Agent call with no result counts as open this long at most
LABEL_WAITING = "input needed"  # the waiting_for a needs_you label gives (hook_ingest's for agent_needs_input)
LABEL_TAKES = frozenset({"idle", "unknown"})  # the statuses a needs_you label turns into waiting_input
# 5.2 FX2 (D9 S-M1): the labels that quiet a finished turn ("done" skips Your turn and its alert, "continuing" can hold it
# back) apply only with the session's own label call in its transcript near the label's time. The ingest token is
# readable by every agent, so a label alone is a claim anyone can post for any session id; the louder labels
# ("needs_you", "your_turn") can only add a row or an alert and keep the hooks-only rule.
LABEL_NEEDS_OWN_CALL = frozenset({"done", "continuing"})
# (FX2 self-review) Two more rules close the rest of S-M1 without hiding a real label:
# - one label per label call: when the session's own newest call near the label answers several labels (its real one
#   and a forged one posted under its id within the call's window), the louder one applies, so a forged "done" never
#   silences a real "your_turn" or "needs_you";
# - a quieting label with no call seen yet holds the row back for at most LABEL_CALL_WAIT_S (the
#   transcript poll is about 5 s) after its turn end, so a real "done" never flashes a Your turn row and its toast
#   first, and a forged one delays the row by that much at most (then it is listed, with its alert). Held rows read
#   turn_label HELD_LABEL.
MAX_PER_LABEL = 4
MAX_IDLE_SEEN = 4
LABEL_CALL_WAIT_S = 15.0  # (review M1) counted from the turn's FIRST end, so a forger re-posting a label and a Stop
# every few seconds cannot keep a row held
HELD_LABEL = "held"  # a turn_label value only (never posted: not in TURN_LABELS); your_turn skips it as it skips "done"


def _label_feed(state: "_RunState", ts: str, data: Mapping) -> None:
    """5.2 TL: the newest turn.labeled (a fixed label only; on a tie the louder one, so the result is order-free)."""
    value = data.get("label")
    if value not in TURN_LABELS:
        return
    seen = state.labels_seen.setdefault(value, [])
    if ts not in seen:  # (FX2) per value, the newest MAX_PER_LABEL (order-free: sorted, then cut)
        seen.append(ts)
        seen.sort()
        del seen[:-MAX_PER_LABEL]
    held_ts, held = state.label
    if ts > held_ts or (ts == held_ts and TURN_LABELS.index(value) < TURN_LABELS.index(held)):
        state.label = (ts, value)


def _label_tool_feed(state: "_RunState", ts: str, data: Mapping, hook: bool) -> None:
    """5.2 TL: a tool call's part in label_of: the newest start (a hook's apart: LABEL_HOOK_LAG_S), and Agent calls."""
    if hook:
        if ts > state.hook_tool_begun:
            state.hook_tool_begun = ts
    elif data.get("label_call") is True:
        _label_call_feed(state.label_calls, ts)  # (TL fix round 2) the label's own call: never work after the label
    elif ts > state.tool_begun:
        state.tool_begun = ts  # (TL review 1) the transcript's record time: the label's own call comes before the label
    tool_id = data.get("tool_use_id")
    if data.get("tool") in AGENT_TOOLS and isinstance(tool_id, str):
        held = state.agent_calls.setdefault(tool_id, [ts, state.call_ends.get(tool_id, "")])
        held[0] = min(held[0], ts)
        while len(state.agent_calls) > MAX_CALLS:
            state.agent_calls.pop(min(state.agent_calls, key=lambda k: (state.agent_calls[k][0], k)))


def _label_tool_end_feed(state: "_RunState", ts: str, data: Mapping) -> None:
    """5.2 TL fix round 2: an Agent call's result (kept with its start: the general results are bounded apart)."""
    held = state.agent_calls.get(data.get("tool_use_id"))
    if held is not None and (not held[1] or ts < held[1]):
        held[1] = ts


def _agent_open_at(state: "_RunState", ts: str) -> bool:
    """5.2 TL fix round 2: an Agent call had started and had no result yet at `ts` (within LABEL_AGENT_CAP_S of it)."""
    at = _parse_ts(ts)
    return any(start <= ts and (not end or end > ts) and at - _parse_ts(start) <= LABEL_AGENT_CAP_S
               for start, end in state.agent_calls.values())


def _label_call_feed(calls: list, ts: str) -> None:
    """5.2 TL fix round 2: a transcript call that ran tools/turn_label.py (label_call), the newest MAX_LABEL_CALLS."""
    if ts not in calls:
        calls.append(ts)
        calls.sort()
        del calls[:-MAX_LABEL_CALLS]


def descendant_label_calls(states: dict) -> dict[str, tuple]:
    """5.2 TL fix round 2: per run, the label calls (label_call ts) of the runs under it (not its own; family_activity's
    walk), so a label a subagent posted under the shared session id is told from the session's own."""
    by_desktop = _desktop_map(states)
    found: dict[str, set] = {}
    for run_id, s in states.items():
        if not s.label_calls:
            continue
        node, seen = _parent_candidate(s, by_desktop), {run_id}
        for _ in range(MAX_FAMILY_DEPTH):
            if node is None or node in seen:
                break
            seen.add(node)
            found.setdefault(node, set()).update(s.label_calls)
            node = _parent_candidate(states[node], by_desktop) if node in states else None  # (up a level)
    return {run_id: tuple(sorted(calls)) for run_id, calls in found.items()}


def _label_call_near(calls, ts: str) -> bool:
    """5.2 TL fix round 2: a label call started within [label - LABEL_CALL_BEFORE_S, label + LABEL_HOOK_LAG_S]."""
    at = _parse_ts(ts)
    return any(-LABEL_CALL_BEFORE_S <= _parse_ts(c) - at <= LABEL_HOOK_LAG_S for c in calls)


def label_of(state: "_RunState", now: datetime, kids: tuple = ()) -> tuple | None:
    """5.2 TL: (label, the turn end it applies to) when the run's newest label applies now (see TURN_LABELS), else None.
    `kids`: the label calls of the runs under it (descendant_label_calls)."""
    ts, value = state.label
    if not ts or value not in TURN_LABELS or state.turn_begun > ts or state.tool_begun > ts:
        return None  # no label, a new turn began after it, or the run went on working after it (TL review 1: a label
        # posted mid-turn, or by a subagent, which shares its parent's session id, is not this turn's last word)
    if state.hook_tool_begun and _parse_ts(state.hook_tool_begun) - _parse_ts(ts) > LABEL_HOOK_LAG_S:
        return None  # (TL fix round 1) a hook's call well after the label: work went on
    # (5.2 FX2, D9 S-M1) a quieting label needs the session's own label call: until its transcript is read it holds the
    # row back (LABEL_CALL_WAIT_S after its turn end at most), and a label for this id that no call of its own ran
    # (another agent posting under its id) never applies, so a finished turn keeps its Your turn and its alert
    pending = value in LABEL_NEEDS_OWN_CALL and not _label_call_near(state.label_calls, ts)
    if value in LABEL_NEEDS_OWN_CALL and not pending:
        value = _answered_label(state, ts, value)  # one label per call: a forged one beside the real one loses
    if _label_call_near(state.label_calls, ts):
        pass  # (TL fix round 2, second) the run's own transcript ran the label command: the session's own label
    elif _label_call_near(kids, ts):
        return None  # only a subagent under it ran the command then: the subagent's label (it shares the session id)
    elif _agent_open_at(state, ts):
        return None  # no call seen yet (hooks only, or the transcript not read yet): an Agent call open at the label's
        # time means it may be the subagent's (a later read of the transcripts decides it, order-free)
    ends = []
    if state.last_activity_kind == "turn.ended" and state.last_activity >= ts:
        ends.append(state.last_activity)  # the transcript's turn end, and nothing newer
    last = state.obs[-1] if state.obs else None
    if last is not None and last[2] == "idle" and last[0] >= ts and last[0] >= state.last_activity:
        ends.append(last[0])  # an observed idle (a Stop hook, the registry), and no activity after it
    if not ends:
        return None  # the turn it labels has not ended yet, or a new turn's work followed its end
    end = min(ends)
    # 5.3 E2b item 3: the label lapses on the row's staleness anchor (last_active_of: the newest activity, observation
    # or run.info), not its turn end, so a "done" row never falls back to plain Idle in the gap between the two six-hour
    # marks (an idle observation seconds after the end moved staleness, not the label): it goes straight to stale
    if _parse_ts(end) - _parse_ts(ts) > LABEL_LEAD_S or now.timestamp() - _parse_ts(last_active_of(state)) > STALE_IDLE_S:
        return None
    if pending:  # (FX2) no own call read yet: held while the transcript poll may still bring it, then never applied
        return (HELD_LABEL, end) if _hold_open(state, ts, now) else None
    return value, end


def last_active_of(state: "_RunState") -> str:
    """A3b: a run's newest activity of any kind (transcript activity, an observation, a run.info): RunStatus.last_active,
    the anchor STALE_IDLE_S counts from. 5.3 E2b item 3: the end-of-turn label lapses on it too (label_of)."""
    last_active = max(state.last_activity, state.obs[-1][0] if state.obs else "", state.info[0])
    return last_active


def _idle_seen_feed(state: "_RunState", ts: str) -> None:
    """5.2 FX2 (review M1): keep the EARLIEST MAX_IDLE_SEEN idle times at or after the last activity (later ones go
    first), so the turn's first end survives any number of later idles."""
    seen = state.idle_seen
    if ts not in seen:
        seen.append(ts)
    seen[:] = sorted(t for t in seen if t >= state.last_activity)[:MAX_IDLE_SEEN]


def _hold_open(state: "_RunState", ts: str, now: datetime) -> bool:
    """5.2 FX2 (review M1): a pending quieting label holds the row back only within LABEL_CALL_WAIT_S of the turn's
    FIRST end (the first idle seen after its last activity, or the transcript's turn end). A forger who posts a new
    label and a new Stop (idle) every few seconds moves neither: a later idle is not the first one after the activity,
    and a hold never outlives the window after the turn really ended (moving the activity needs forged tool calls, the
    planner's M2)."""
    firsts = [t for t in (*state.idle_seen, *(o[0] for o in state.obs if o[2] == "idle")) if t >= state.last_activity]
    if state.last_activity_kind == "turn.ended":
        firsts.append(state.last_activity)
    if not firsts:
        return False
    # (no separate bound on the label's own time is needed: label_of already requires the end within LABEL_LEAD_S of
    # the label, and the first end is at or before that end, so the hold is within LABEL_CALL_WAIT_S + LABEL_LEAD_S)
    return now.timestamp() - _parse_ts(min(firsts)) < LABEL_CALL_WAIT_S


def _answered_label(state: "_RunState", ts: str, value: str) -> str:
    """5.2 FX2 (D9 S-M1 review): the label the session's own newest label call near `ts` answers. Every label of this
    turn posted within that call's window counts (labels_seen); when there are several (the real one and one posted
    under its id by another agent), the louder one wins, so a forged quieting label never silences a real louder one."""
    at = _parse_ts(ts)
    near = [c for c in state.label_calls if -LABEL_CALL_BEFORE_S <= _parse_ts(c) - at <= LABEL_HOOK_LAG_S]
    call = _parse_ts(max(near))
    answered = [v for v, seen in state.labels_seen.items() if v in TURN_LABELS and any(
        t >= state.turn_begun and -LABEL_CALL_BEFORE_S <= call - _parse_ts(t) <= LABEL_HOOK_LAG_S for t in seen)]
    return min([value, *answered], key=TURN_LABELS.index)


def _call_feed(state: "_RunState", etype: str, ts: str, data: Mapping) -> None:
    """5.2 BW: one activity event's part in the open-call rule (the earliest start and result per tool_use_id, so a
    hook's copy and the transcript's give one call, order-free)."""
    tool_id = data.get("tool_use_id")
    if etype == "tool.started" and data.get("tool") in USER_WAIT_TOOLS:
        return  # it waits on the user, not on work: no open call (its own waiting status, if any, says so)
    if etype in ("tool.started", "tool.ended") and isinstance(tool_id, str):
        kept, bound = (state.calls, MAX_CALLS) if etype == "tool.started" else (state.call_ends, 2 * MAX_CALLS)
        if tool_id not in kept or ts < kept[tool_id]:
            kept[tool_id] = ts
        while len(kept) > bound:
            kept.pop(min(kept, key=lambda k: (kept[k], k)))
    elif etype not in ("tool.started", "tool.ended") and ts > state.last_other:
        state.last_other = ts


# 5.2 stuck row (docs/briefs/s5-2-stuck-subagent-report.md): a session that had ended and is opened again in the Claude
# app (the user clicks it) gets a fresh process: SessionStart's idle and the registry's idle ("reopened"), and then
# nothing until someone writes to it. The app can keep that process for hours, so the row sat on Running now as Idle
# (seen: 4 h 28 min, a side session whose work was long done; 36 such reopens over an hour in two weeks). Such a reopen
# changes nothing: until a new turn, a tool call or any other activity after the end, the run stays the end it was
# (status "ended", since the end, the reopen's idle stretch left out of its transitions).
#   * Only a stretch of the registry's idle or unknown observations and SessionStart idles (soft_obs) after the end
#     counts: working, a wait or an approval is a real resume, and so is any other idle (a hook's Stop is a turn end:
#     its prompt may have been stored unverified and its records not read yet), as is any turn start, tool call or
#     activity after the end (measured from the cluster's newest end: a record flushed at exit is no resume).
#   * Only a REAL end counts: one end of the newest end's cluster comes from any source but the registry (e.g. the
#     SessionEnd hook). The registry also ends a live session whose file was missing for two polls and
#     writes "reopened" when it is back (HR: its end is no news); that session never ended, so it comes back as before.
#     The SessionStart hook's own idle cannot be the sign: the collector often stores it unverified (claim "dead": the
#     new process is not yet in the registry), and such a claim never shapes status. A session without hooks (registry
#     ends only) is never matched.
def untouched_reopen(state: "_RunState", transitions: list) -> tuple[str, int] | None:
    """(the end's ts, the index of its `transitions` entry) when the run's newest end is a real one (not the registry's
    alone) and was followed only by idle or unknown observations (or none: the row is that end anyway), with no turn start
    or activity after it; else None. An end trimmed out of the window (MAX_OBSERVATIONS) is not known: then never matched."""
    obs = state.obs
    i = len(obs) - 1
    while i >= 0 and obs[i][2] in STALE_STATUSES and (obs[i][4] in state.registry_obs or obs[i][4] in state.soft_obs):
        i -= 1
    if i < 0 or obs[i][2] != "ended":
        return None  # no end, or something else (working, a wait, a Stop's idle) came after it
    newest_end = obs[i][0]
    real = False
    while i >= 0 and obs[i][2] == "ended":
        real = real or obs[i][4] not in state.registry_obs
        i -= 1
    if not real:
        return None  # the registry's end alone: a missed file, not a closed session
    if max(state.turn_begun, state.last_activity) > newest_end:  # (a tool call of either source is activity)
        return None
    if any(start > newest_end for start, _end, _label in state.bg.values()):  # background work started after the end
        return None  # is work too (merged-suite catch: a top-level run's later bg.started)
    index = max(n for n, entry in enumerate(transitions) if entry[1] == "ended")
    return transitions[index][0], index


def open_call_of(state: "_RunState") -> str:
    """5.2 BW: the start of the newest tool call with no result that nothing but other calls and results followed
    ("": none)."""
    return max((ts for tool_id, ts in state.calls.items()
                if tool_id not in state.call_ends and ts >= state.last_other), default="")


def _bg_feed(items: dict, etype: str, ts: str, data: Mapping) -> None:
    item = data.get("item")
    if not isinstance(item, str):
        return
    entry = items.get(item)
    if entry is None:
        entry = items[item] = ["", "", None]
    slot = 0 if etype == "bg.started" else 1
    if not entry[slot] or ts < entry[slot]:
        entry[slot] = ts
    label = data.get("label")
    if label in ("tests", "other", "agent") and (entry[2] is None or etype == "bg.started"):
        entry[2] = label
    while len(items) > MAX_BG_ITEMS:
        closed = [k for k, (start, end, _l) in items.items() if end or not start]
        pool = closed or list(items)
        items.pop(min(pool, key=lambda k: (items[k][0], k)))


def _where_of(data: Mapping) -> str | None:
    """5.2 SL: a bg.started's `where` when it is a well-formed checkout word, else None."""
    value = data.get("where")
    return value if isinstance(value, str) and test_scope.WHERE_RX.fullmatch(value) else None


def _bg_meta_feed(meta: dict, items: Mapping, etype: str, ts: str, data: Mapping) -> None:
    """5.2 ETA fix round: an item's scope and how it ended, from its EARLIEST bg.started and bg.ended (the ones `items`
    keeps; the smaller value on a tie, so the result is order-free; an older event without the field gives None), as
    [scope, how, start ts, end ts], kept beside `items` and trimmed with it."""
    item = data.get("item")
    entry = items.get(item) if isinstance(item, str) else None
    if entry is not None:
        got = meta.get(item) or [None, None, "", "", None, False]
        slot, field_, known = (0, "scope", ("suite", "focused")) if etype == "bg.started" else (1, "how", ("notice",
                                                                                                         "stop", "error"))
        value = data.get(field_) if data.get(field_) in known else None
        if entry[slot] == ts:  # this event is the item's earliest start (or end) so far
            if got[slot + 2] != ts:
                got[slot], got[slot + 2] = value, ts
                if etype == "bg.started":
                    got[4] = _where_of(data)  # (5.2 SL) the checkout the item ran in: from the same earliest start
                    got[5] = data.get("untimed") is True  # (5.2 SL) a test script's run
            else:  # a tie (the same ts): the order-free choice
                if value is not None:
                    got[slot] = value if got[slot] is None else min(got[slot], value)
                if etype == "bg.started":
                    where = _where_of(data)
                    got[4] = min(w for w in (got[4], where) if w is not None) if where or got[4] else None
                    got[5] = got[5] or data.get("untimed") is True
        meta[item] = got
    for gone in [k for k in meta if k not in items]:
        del meta[gone]


def _bg_due_feed(due: dict, items: Mapping, etype: str, ts: str, data: Mapping) -> None:
    """5.2 BW: a wake-up's or a monitor's own close time, from its EARLIEST bg.started (the one `items` keeps; the
    smaller limit on a tie, so the result is order-free), kept beside `items` and trimmed with it. A start without
    `wait` (a command, an agent) gives "" (no own limit)."""
    item = data.get("item")
    entry = items.get(item) if isinstance(item, str) and etype == "bg.started" else None
    if entry is not None and entry[0] == ts:
        limit = data.get("limit_s")
        value = _ts(_parse_ts(ts) + limit + WAIT_MARGIN_S) if data.get("wait") in WAIT_KINDS and type(limit) is int \
            and 0 <= limit <= MAX_WAIT_LIMIT_S else ""
        wakeup = bool(value) and data.get("wait") == "wakeup"  # (fix round: a wake-up also ends at the next turn)
        held = due.get(item)
        if held is None or held[0] != ts:
            due[item] = [ts, value, wakeup]
        else:
            held[2] = held[2] or wakeup  # (any copy at the earliest start that says wake-up: order-free)
            if value and (not held[1] or value < held[1]):
                held[1] = value
    for gone in [k for k in due if k not in items]:
        del due[gone]


def _bg_due(due: Mapping | None, item: str) -> str:
    held = (due or {}).get(item)
    return held[1] if held else ""


def _turn_start_feed(state: "_RunState", etype: str, ts: str, data: Mapping) -> None:
    """5.2 BW fix round: a turn start a wake-up ends at (WAKE_PROMPT_SOURCES), kept sorted and bounded (the newest)."""
    if etype == "turn.prompted" and data.get("source") not in WAKE_PROMPT_SOURCES:
        return
    if ts not in state.turn_starts:
        state.turn_starts.append(ts)
        state.turn_starts.sort()
        del state.turn_starts[:-MAX_TURN_STARTS]


def _turn_end_feed(state: "_RunState", ts: str) -> None:
    """5.2 BC fix round: a run.ended ts, kept sorted and bounded (the newest MAX_TURN_ENDS)."""
    if ts not in state.turn_ends:
        state.turn_ends.append(ts)
        state.turn_ends.sort()
        del state.turn_ends[:-MAX_TURN_ENDS]


def _active_feed(state: "_RunState", ts: str) -> None:
    """5.2 BC fix round: an activity ts in its minute's [earliest, newest] (the newest MAX_ACTIVE_MINUTES minutes)."""
    held = state.active_minutes.get(ts[:16])
    if held is None:
        state.active_minutes[ts[:16]] = [ts, ts]
        while len(state.active_minutes) > MAX_ACTIVE_MINUTES:
            del state.active_minutes[min(state.active_minutes)]
    else:
        held[0], held[1] = min(held[0], ts), max(held[1], ts)


def _own_after(state: "_RunState", end: str) -> str:
    """5.2 BC fix round: a time at or before the subagent's first own doing after `end` and within a minute of it (its
    first activity, or an observation other than idle or ended), else "": exact enough against a grace of 10 min or
    more."""
    found = []
    held = state.active_minutes.get(end[:16])
    if held is not None and held[1] > end:
        found.append(held[1])  # (something in end's own minute came after it)
    later = [k for k in state.active_minutes if k > end[:16]]
    if later:
        found.append(state.active_minutes[min(later)][0])
    found += [o[0] for o in state.obs if o[0] > end and o[2] not in ("idle", "ended")]
    return min(found, default="")


def _call_open_at(state: "_RunState", ts: str) -> bool:
    """5.2 BC (review 1): a tool call had started (within OPEN_CALL_CAP_S) and had no result yet at `ts`."""
    at = _parse_ts(ts)
    return any(start <= ts and at - _parse_ts(start) <= OPEN_CALL_CAP_S
               and not (tool_id in state.call_ends and state.call_ends[tool_id] <= ts)
               for tool_id, start in state.calls.items())


def _grace_close(start: str, label, grace) -> str:
    """5.2 BC fix round: when the grace closes an item that began at `start`, else "". Anchors with nothing of the
    subagent's own between them are one rest (a turn end and its parent's completion, a transcript's end and a hook's),
    timed from its newest anchor (as BW: the newer wins). The first rest whose newest anchor is at or after the start
    and whose grace passed with nothing of its own inside it closes the item, at that anchor plus the grace."""
    span = COMPLETION_GRACE_S.get(label, COMPLETION_GRACE_S["other"])
    anchors = sorted(grace or ())
    i = 0
    while i < len(anchors):
        j = i
        while j + 1 < len(anchors) and (not anchors[j][1] or anchors[j][1] > anchors[j + 1][0]):
            j += 1  # (the next anchor came before any doing of its own: the same rest)
        last, after = anchors[j]
        close = _ts(_parse_ts(last) + span)
        if start <= last and (not after or after >= close):
            return close
        i = j + 1
    return ""


def _finished_close(start: str, done) -> str:
    """5.2 FN: the first "finished" notice (in `done`, sorted) at or after `start`, else ""."""
    return next((t for t in done or () if t >= start), "")


def _bg_extra_closes(item: str, start: str, label, due: Mapping | None, grace, turns, done=()) -> list:
    """5.2 BW fix round: an item's close times beyond its end, the run's end, its cap and its own time: the completion
    grace (an item started by an anchor in `grace`, not a wait) and, for a wake-up, the first turn start after it.
    (5.2 FN) And the first "finished" notice at or after its start (`done`), whatever kind of item it is."""
    out = []
    finished = _finished_close(start, done)
    if finished:
        out.append(finished)
    held = (due or {}).get(item)
    close = _grace_close(start, label, grace)
    if close and not (held and held[1]):
        out.append(close)
    if held and len(held) > 2 and held[2]:
        nxt = next((t for t in turns or () if t > start), None)
        if nxt is not None:
            out.append(nxt)
    return out


def bg_open(items: Mapping, now: datetime, *, ended: str = "", subagent: bool = False,
            due: Mapping | None = None, grace=(), turns=(), done=()) -> str | None:
    """The served background label of a run's items at `now` ("tests" | "other"), or None when none is open. `ended`:
    the run's newest run.ended ts (it closes the items a top-level run started before it); `subagent`: a subagent's end
    closes nothing; `due` (5.2 BW): the run's bg_due (a wake-up or a monitor closes by itself at its own time); `grace`
    and `turns` (BW fix round): the subagent's grace anchors ((ts, its own doing after it), ...: BC fix round), the
    run's turn starts; `done` (5.2 FN): the subagent's "finished" notices, sorted."""
    if not items:
        return None
    at = _ts(now.timestamp())  # (5.2 BW)
    cut = _ts(now.timestamp() - BG_CAP_S)
    found = None
    for item, (start, end, label) in items.items():
        if not start or end or start < cut or (not subagent and ended and start <= ended):
            continue
        own = _bg_due(due, item)
        if own and own <= at:
            continue
        if any(t <= at for t in _bg_extra_closes(item, start, label, due, grace, turns, done)):
            continue  # (fix round: the completion grace, a wake-up's next turn)
        if label == "tests":
            return "tests"
        found = "other"
    return found


def bg_tests_since(items: Mapping, now: datetime, *, ended: str = "", subagent: bool = False,
                   grace=(), done=()) -> str | None:
    """5.2 ETA: the start of the first-started open test item, by bg_open's rule for an open item (the same `ended` and
    `subagent`), or None. With several test runs open, the first started is the one the user waits on."""
    cut = _ts(now.timestamp() - BG_CAP_S)
    return min((start for start, end, label in items.values()
                if label == "tests" and start and not end and start >= cut
                and not (not subagent and ended and start <= ended)
                and not ("" < _grace_close(start, "tests", grace) <= _ts(now.timestamp()))
                and not ("" < _finished_close(start, done) <= _ts(now.timestamp()))),  # (5.2 FN)
               default=None)


def bg_closed(items: Mapping, now: datetime, *, ended: str = "", subagent: bool = False,
              due: Mapping | None = None, grace=(), turns=(), done=()) -> tuple:
    """5.2 BW: ((start, closed at, served label), ...) of the items bg_open judges closed at `now` (the same `ended`,
    `subagent` and `due`), oldest first. When it closed: the earliest of its stored end, the closing end, its cap and
    its own time limit (only the ones that apply)."""
    at = _ts(now.timestamp())
    out = []
    for item, (start, end, label) in items.items():
        if not start:
            continue
        times = [end] if end else []
        if not subagent and ended and start <= ended:
            times.append(ended)
        cap = _ts(_parse_ts(start) + BG_CAP_S)
        if cap < at:
            times.append(cap)
        own = _bg_due(due, item)
        if own and own <= at:
            times.append(own)
        times += [t for t in _bg_extra_closes(item, start, label, due, grace, turns, done) if t <= at]  # (fix round)
        if times:
            out.append((start, min(times), "tests" if label == "tests" else "other"))
    return tuple(sorted(out))


def _bg_session_exit(rows: dict, states: dict, now: datetime) -> None:
    """5.2 BG, after the families resolve: a subagent's items close when its session (the family's root) ends after they
    began, as a top-level run's own do (the session's exit takes its shells with it). A subagent shown idle only for
    that work is ended again."""
    import dataclasses
    for run_id, row in list(rows.items()):
        state = states.get(run_id)
        if row.background is None or state is None or state.first_link != "subagent" or row.root_run_id == run_id:
            continue
        root = states.get(row.root_run_id)
        if root is None or not root.ended_outcome[0]:
            continue
        if bg_open(state.bg, now, ended=root.ended_outcome[0], due=state.bg_due, grace=row.bg_anchors,
                   turns=state.turn_starts) is not None:
            # (5.2 FN: its "finished" notices need no pass here: one that closes work begun after the session's end
            # also closes everything begun before it, so the row would carry no background to begin with)
            continue  # work it started after the session's end (a resumed session) is still open
        back = row.bg_promoted_from  # (fix round 5) the status it had before its work made it idle
        rows[run_id] = dataclasses.replace(row, background=None, bg_promoted_from=None, bg_tests_since=None,
                                           **({"status": back, "stale": False} if back else {}))


def _bg_maybe_open(items: Mapping, cut: str) -> bool:
    """_relevant's cheap test: an item that started after `cut` and has no end (the run's end is judged later)."""
    return any(start and not end and start >= cut for start, end, _l in items.values())


# --- B4: turn ends, prompts, tool results and API retries per run (read by your_turn.py and stuck.py) ---------------------
# Metadata only, bounded per run, ordered by SOURCE ts (events can arrive out of order: hooks are timed on receipt), so a
# rebuild from seq 0 and an incremental feed derive the same facts. Unverified hook claims never get here (_one drops them).
B4_MAX_RESULTS = 32  # the newest tool results kept per run (a failure streak longer than this keeps its newest part)
B4_MAX_RETRIES = 32  # the newest API retries kept per run
B4_MAX_OPEN_TOOLS = 32  # tool_use_id -> tool name, for results that come before their start (bounded, oldest dropped)
PROGRESS_TYPES = frozenset({"usage", "tool.started", "tool.ended", "turn.started", "turn.ended"})
USER_PROMPT_SOURCES = frozenset({"user", None})  # turn.prompted.source: the user's own prompt (absent counts as the user)
SCRIPT_PROMPT_SOURCES = frozenset({"sdk"})  # B4 defaults: a run driven by a script (user, 2026-11-18: "a script waiting on
# itself isn't you being needed"); your_turn.py leaves out a run with such a prompt and no prompt from the user
SDK_ENTRY_SOURCES = frozenset({"claude.transcript", "claude.registry"})  # b9b S4: read by us, never sent to an ingest
SCRIPT_LEAD_S = 5.0  # b9b B2: the run's first sdk prompt may come this long after its first progress (two clocks)
TURN_END_FROM = frozenset({"starting", "working", "stopping"})  # -> idle: a turn end (review R6: waiting -> idle is the
# user answering or dismissing a prompt, at the desk: no "finished" for them)


@dataclass
class _TurnState:
    transcript_end: str = ""  # the newest turn.ended
    user_prompt: str = ""  # the newest turn.prompted from the user (source user, or absent)
    machine_prompt: str = ""  # the newest turn.prompted from anything else (sdk, system, wake-ups, other)
    script_prompt: str = ""  # B4 defaults: the newest turn.prompted with a SCRIPT_PROMPT_SOURCES source (also a machine one)
    first_script_prompt: str = ""  # b9b B2: the oldest such prompt, and the oldest progress: a script leads its run
    first_progress: str = ""
    sdk_entry: bool = False  # b9b S4: a transcript or registry record named an sdk-* entrypoint
    progress: str = ""  # the newest usage / tool / turn event (an API retry is not progress)
    work: str = ""  # fix round L1: the newest progress other than a turn.ended (a sign that a new turn began)
    tools: dict = field(default_factory=dict)  # tool_use_id -> (tool name, start ts) (from tool.started), bounded
    results: list = field(default_factory=list)  # [(ts, tool_use_id, failed, tool name or None)] by ts, bounded, one per
    # tool_use_id (the name taken from its start when that was seen: the start may be gone from `tools` by the trim)
    retries: list = field(default_factory=list)  # [ts] of API retries, sorted, bounded
    # fix round L6: what trimming drops is summed up, so a streak longer than the bound keeps its first ts (the alert id)
    fail_lead: tuple = ()  # (first ts, tool name, count): the failures of one tool at the end of the dropped results
    retry_start: str = ""  # the first API retry after the newest progress, kept when trimmed ("" or <= progress: none)
    retry_dropped: int = 0  # retries after the newest progress dropped by the bound


@dataclass(frozen=True)
class TurnFacts:
    """B4: one run's turn facts at snapshot time (projections derive them; your_turn.py and stuck.py read only these)."""
    turn_end: str  # the newest turn end: a transcript turn.ended, or an observed idle right after a working-like status
    user_prompt: str
    machine_prompt: str
    progress: str
    results: tuple  # ((ts, tool name or None, failed), ...) oldest first
    retries: tuple  # (ts, ...) oldest first
    open_tool: str = ""  # review R3: the start of the newest tool call with no result yet, after the turn end ("": none)
    fail_lead: tuple = ()  # fix round L6: (first ts, tool, count) of the dropped failures right before `results`
    retry_start: str = ""  # fix round L6: the first retry after `progress`, even when no longer in `retries`
    retry_dropped: int = 0
    work: str = ""  # fix round L1: the newest progress other than a turn.ended (a turn.ended is no new work)
    script_prompt: str = ""  # B4 defaults: the newest sdk prompt ("": none); with no user_prompt the run is script-driven
    sdk_entry: bool = False  # wi-n item 3: the session's own transcript or registry named an sdk-* entrypoint (b9b S4)


def _b4_feed(state: _TurnState, etype: str, ts: str, data: dict) -> None:
    if etype in PROGRESS_TYPES and (not state.first_progress or ts < state.first_progress):
        state.first_progress = ts
    if etype in PROGRESS_TYPES and ts > state.progress:
        state.progress = ts
        if state.retry_start and ts >= state.retry_start:  # the burst is over: the next one starts after this progress
            state.retry_start = next((r for r in state.retries if r > ts), "")
            state.retry_dropped = 0
    if etype in PROGRESS_TYPES and etype != "turn.ended" and ts > state.work:
        state.work = ts
    if etype == "turn.ended" and ts > state.transcript_end:
        state.transcript_end = ts
    elif etype == "turn.prompted":
        slot = "user_prompt" if data.get("source") in USER_PROMPT_SOURCES else "machine_prompt"
        if ts > getattr(state, slot):
            setattr(state, slot, ts)
        if data.get("source") in SCRIPT_PROMPT_SOURCES and ts > state.script_prompt:
            state.script_prompt = ts
        if data.get("source") in SCRIPT_PROMPT_SOURCES and (not state.first_script_prompt or ts < state.first_script_prompt):
            state.first_script_prompt = ts
    elif etype == "tool.started" and isinstance(data.get("tool_use_id"), str):
        state.tools.pop(data["tool_use_id"], None)
        state.tools[data["tool_use_id"]] = (data.get("tool"), ts)
        state.results = [(r[0], r[1], r[2], data.get("tool")) if r[1] == data["tool_use_id"] and r[3] is None else r
                         for r in state.results]  # a result that came before its start
        while len(state.tools) > B4_MAX_OPEN_TOOLS:
            state.tools.pop(next(iter(state.tools)))
    elif etype == "tool.ended" and isinstance(data.get("tool_use_id"), str):
        failed = data.get("ok") is False and data.get("interrupted") is not True \
            and data.get("error_kind") not in ("interrupted", "denied")  # fix round L2: a denial is the user's choice
        state.results = [r for r in state.results if r[1] != data["tool_use_id"]]  # a replaced copy: the newest says
        state.results.append((ts, data["tool_use_id"], failed, state.tools.get(data["tool_use_id"], (None, ""))[0]))
        state.results.sort(key=lambda r: r[0])
        for old_ts, _old_id, old_failed, name in state.results[:-B4_MAX_RESULTS]:  # oldest first
            if not old_failed or name is None:
                state.fail_lead = ()
            elif state.fail_lead and state.fail_lead[1] == name:
                state.fail_lead = (state.fail_lead[0], name, state.fail_lead[2] + 1)
            else:
                state.fail_lead = (old_ts, name, 1)
        del state.results[:-B4_MAX_RESULTS]
    elif etype == "error" and data.get("kind") == "api" and data.get("attempt") is not None \
            and data.get("fatal") is not True and ts not in state.retries:
        state.retries.append(ts)
        state.retries.sort()
        if ts > state.progress and (not state.retry_start or state.retry_start <= state.progress or ts < state.retry_start):
            state.retry_start = ts
        state.retry_dropped += sum(1 for r in state.retries[:-B4_MAX_RETRIES] if r > state.progress)
        del state.retries[:-B4_MAX_RETRIES]


def feed_turn(b4: _TurnState, event: Mapping) -> None:
    """wi-n: one event's part in a run's B4 turn state (factored out of StatusTracker._one, unchanged, so the collector's
    turn cache folds a run's events with exactly the page's rule). The caller has already skipped what _one skips first
    (claims that are not live, IGNORED_TYPES)."""
    etype = event["type"]
    if event["source"]["kind"] in SDK_ENTRY_SOURCES \
            and str((event.get("agent") or {}).get("entrypoint") or "").startswith("sdk-"):  # (b9b V4: turn state)
        b4.sdk_entry = True  # b9b S4: the session's own records say an SDK started it (no hook claim can)
    if etype in PROGRESS_TYPES or etype in ("turn.prompted", "error"):  # B4
        _b4_feed(b4, etype, event["ts"], event["data"])


def _b4_facts(state: _RunState, transitions: list) -> TurnFacts:
    return turn_facts(state.b4, transitions)


def turn_facts(b4: _TurnState, transitions: list) -> TurnFacts:
    """B4: a run's turn facts from its turn state and its transitions (wi-n: shared with the collector's turn cache)."""
    idle_end = ""
    for (_ts0, before, _w0), (ts, status, _w) in zip(transitions, transitions[1:]):
        if status == "idle" and before in TURN_END_FROM and ts > idle_end:
            idle_end = ts
    # fix round L1: a transcript turn.ended and an observed idle a few seconds apart are ONE turn end, and that turn keeps
    # the earlier of the two (its alert id and its seen mark stay put when the second source catches up). The later one
    # wins only when a new turn began between them: work or a prompt after the earlier end, up to the later.
    early, late = sorted((b4.transcript_end, idle_end))
    end = early if early and not any(early < sign <= late for sign in (b4.work, b4.user_prompt, b4.machine_prompt)) \
        else late
    results = tuple((ts, name, failed) for ts, _tool_id, failed, name in b4.results)
    done = {tool_id for _ts, tool_id, _failed, _name in b4.results}
    open_tool = max((ts for tool_id, (_name, ts) in b4.tools.items() if tool_id not in done and ts > end), default="")
    retry_start = b4.retry_start if b4.retry_start > b4.progress else ""
    # b9b B2 (stage-end security review): a script drives its run from the start, so an sdk prompt counts only when the
    # run's first one came before (or within SCRIPT_LEAD_S after) the run's first progress. A forged sdk prompt sent to a
    # live session that already worked (any ingest-token holder can send one, at any time) would otherwise hide that
    # session's every later turn end, which is more than §4's "disappears early".
    # b9b S4 (planner code review): a real SDK loop whose first prompt event was lost (a collector restart, a 429 from
    # the shared bucket, hooks installed late) still has the unforgeable sign: its transcript's sdk-* entrypoint.
    led = bool(b4.first_script_prompt) and (b4.sdk_entry or not b4.first_progress or _parse_ts(
        b4.first_script_prompt) <= _parse_ts(b4.first_progress) + SCRIPT_LEAD_S)
    return TurnFacts(end, b4.user_prompt, b4.machine_prompt, b4.progress, results, tuple(b4.retries), open_tool,
                     b4.fail_lead, retry_start, b4.retry_dropped if retry_start else 0, b4.work,
                     b4.script_prompt if led else "", b4.sdk_entry)


MAX_LOOP_CLAIMS = 4096  # C9 fix: the loop links kept from claims (a loop's eval calls: about 30 to 100 an hour)


def is_loop_claim(event: Mapping) -> bool:
    """C9 fix: a hook claim on a session the collector had never seen ("unknown"), carrying the loop link the ingest set
    after the launcher verified its marker. Readers that skip claims (A5) may still feed these, for the link only."""
    source = event.get("source")
    return (isinstance(source, Mapping) and source.get("kind") == "claude.hook" and source.get("claim") == "unknown"
            and event.get("link") == "loop" and isinstance(event.get("parent_run_id"), str)
            and event.get("parent_run_id") != event.get("run_id") and event.get("type") != "run.info")


class StatusTracker:
    """Incremental status projection. feed() events in seq order; snapshot(now) derives everything. drop() forgets a run
    (the A1 rebuild rule: when stale_runs() names a run, or append() reports reassigned > 0, drop the affected runs and feed
    them again from store.events(run_id=...))."""

    def __init__(self, *, turns: bool = True):
        self._turns = turns  # b9b: False skips the B4 turn state (the collector's health counts never read it; RAM budget)
        self._runs: dict[str, _RunState] = {}
        self._seq = 0
        self._agent_ends: dict[str, str] = {}  # 5.2 BG: subagent run id -> its background agent item's end
        self._agent_done: dict[str, str] = {}  # 5.2 BW fix round: subagent run id -> its newest completion's ts
        self._agent_finished: dict[str, list] = {}  # 5.2 FN: subagent run id -> its "finished" notices' ts, sorted
        self._agent_waiting: dict[str, list] = {}  # 5.2 WN: subagent run id -> its "waiting" notices' ts, sorted
        self._kids: tuple | None = None  # 5.2 TL fix round 2: (seq, descendant_label_calls), the same way
        self._families: tuple | None = None  # hand checks: (seq, family_activity) while no event arrived since
        self._meaningful: tuple | None = None  # HR: (seq, meaningful_family_activity), the same way
        # C9 fix: loop links kept from claims on sessions never seen before (the view reads them; the collector's own
        # tracker keeps them too, for the same rows, though its health counts never read them)
        self._loop_claims: dict[str, tuple[str, str]] = {}
        # 5.2 ETA: (rev, eta.build_history(self)) while no event that can change it arrived (fix round: `_eta_rev` moves
        # only on what the history reads: a BG event, a run's start or end, a launch fact, a new run or parent link, a
        # drop; a usage or tool event, most of the feed, keeps the cached history)
        self._eta: tuple | None = None
        self._eta_rev = 0
        # 5.2 ETA: run id -> (ts, project) of the newest run.launched naming it with a valid project hash (the API's
        # launch_of facts, for eta.repo_of), bounded at MAX_LAUNCH_PROJECTS (the oldest go first)
        self._launch_projects: dict[str, tuple[str, str]] = {}
        self._launches: dict[str, tuple[str, str | None]] = {}  # launch id -> (ts, project) of its run.launched
        self._launch_forks: dict[str, tuple[str, str]] = {}  # run id -> (ts, launch id) of a launch.ended naming it


    def feed(self, events) -> "StatusTracker":
        for event in events:
            self._seq += 1
            self._one(event, self._seq)
        return self

    def _agent_end(self, etype: str, ts: str, data: Mapping) -> None:
        """5.2 BG fix round 3: a background agent item's end names the subagent's run (`agent_run`): that subagent's
        items that began by then are closed (a stopped subagent's shells go with it). 5.2 BW: only an end that is a stop
        (AGENT_END_CLOSES); a completion closes nothing. The earliest such end is kept, order-free; bounded."""
        sub = data.get("agent_run")
        if etype == "bg.ended" and isinstance(sub, str) and data.get("how") == "notice":
            if ts > self._agent_done.get(sub, ""):  # BW fix round: the newest completion (COMPLETION_GRACE_S)
                self._agent_done[sub] = ts
            while len(self._agent_done) > MAX_AGENT_ENDS:
                self._agent_done.pop(min(self._agent_done, key=lambda k: (self._agent_done[k], k)))
        if etype != "bg.ended" or not isinstance(sub, str) or data.get("how") not in AGENT_END_CLOSES:
            return  # 5.2 BW: a completion closes nothing (AGENT_END_CLOSES)
        if sub not in self._agent_ends or ts < self._agent_ends[sub]:
            self._agent_ends[sub] = ts
        while len(self._agent_ends) > MAX_AGENT_ENDS:
            self._agent_ends.pop(min(self._agent_ends, key=lambda k: (self._agent_ends[k], k)))

    def _agent_notice(self, ts: str, data: Mapping) -> None:
        """5.2 FN: a background agent's "finished" notice (bg.notice) for its subagent's run: kept as a sorted set of
        times, the newest MAX_FINISHED per subagent and MAX_AGENT_ENDS subagents (the one whose newest notice is oldest
        goes first). 5.2 WN: a "waiting" notice is kept the same way, apart: it closes nothing, but voids the grace
        anchors before it (_grace_of)."""
        sub = data.get("agent_run")
        kept = {"finished": self._agent_finished, "waiting": self._agent_waiting}.get(data.get("state"))
        if kept is None or not isinstance(sub, str) or not isinstance(ts, str):
            return
        held = kept.setdefault(sub, [])
        if ts not in held:
            held.append(ts)
            held.sort()
            del held[:-MAX_FINISHED]
        while len(kept) > MAX_AGENT_ENDS:
            kept.pop(min(kept, key=lambda k: (kept[k][-1], k)))

    def _grace_of(self, run_id: str, state: "_RunState") -> tuple:
        """5.2 BW fix round: the grace anchors, as ((ts, the subagent's first own doing after it, or ""), ...) sorted: its
        newest completion and (5.2 BC) each of a subagent's own turn ends with no tool call open then (see
        COMPLETION_GRACE_S; _grace_close picks the one that closes an item). 5.2 WN: an anchor with a "waiting" notice
        and nothing of the subagent's own between them is left out (the helper said its own work goes on), whichever
        comes first (review 1: a hook's turn end is stamped when it is received, so it can come after the notice).
        `_own_after` keeps activity per minute: a doing in the anchor's (or the notice's) own minute reads as that
        minute's newest, so a resume a few seconds before the notice, with more doing later in that minute, can void
        the anchor; the item then only stays open longer (until its end, a stop, a "finished" notice or the cap)."""
        done = self._agent_done.get(run_id, "")
        ends = {done} if done else set()
        if state.first_link == "subagent":
            ends.update(e for e in state.turn_ends if not _call_open_at(state, e))  # (review 1: mid-call is no end)
        waits = self._agent_waiting.get(run_id, ())
        out = []
        for e in sorted(ends):
            after = _own_after(state, e)
            wait = next((w for w in waits if w >= e), "")  # (the nearest on each side: a farther one has more between)
            if wait and (not after or after > wait):
                continue  # 5.2 WN: waiting on its own work since this anchor, no resume before the notice
            before = next((w for w in reversed(waits) if w < e), "")
            since = _own_after(state, before) if before else ""
            if before and (not since or since > e):
                continue  # (WN review 1) a late copy of the same turn end (a SubagentStop hook stamped when received)
            out.append((e, after))
        return tuple(out)

    def drop(self, run_id: str) -> None:
        self._runs.pop(run_id, None)
        self._loop_claims.pop(run_id, None)
        self._families = None
        self._kids = None
        self._meaningful = None
        self._eta_rev += 1  # 5.2 ETA: the cached history is built again on its next read

    def tests_history(self) -> dict:
        """5.2 ETA: eta.build_history(the runs), computed again only after an event it reads (or a drop)."""
        return self._eta_cached()[1]

    def tests_runs(self) -> dict:
        """5.2 TL: eta.build_runs(the runs) (the history with each run's end), cached with tests_history."""
        return self._eta_cached()[2]

    def _eta_cached(self) -> tuple:
        if self._eta is None or self._eta[0] != self._eta_rev:
            from . import eta
            runs = eta.build_runs(self)
            self._eta = (self._eta_rev, {k: tuple(s for _e, s in v) for k, v in runs.items()}, runs)
        return self._eta

    def _launch_project(self, event: dict) -> None:
        """5.2 ETA: api.b7_feed's launch_of rule for a run's launch repo: a run.launched names its run (the newest
        launch wins); a launch.ended on another run (a resume that forked) names that run too, unless it has its own."""
        from . import agents_settings, schema
        data, run_id, ts = event["data"], event["run_id"], event["ts"]
        launch = data.get("launch_id")
        if not isinstance(run_id, str) or not isinstance(ts, str) or not isinstance(launch, str) \
                or not schema.UUID_RX.fullmatch(launch):
            return
        if event["type"] == "run.launched":
            project = data.get("project") if agents_settings.valid_project_hash(data.get("project")) else None
            self._launches[launch] = (ts, project)
            held = self._launch_projects.get(run_id)
            if held is None or ts >= held[0]:  # (the newest launch wins, as the API's; one with no project shadows)
                self._launch_projects[run_id] = (ts, project)
        else:  # launch.ended: a resume that forked names its run too, whatever order the two arrive in
            self._launch_forks.setdefault(run_id, (ts, launch))
        for kept in (self._launches, self._launch_projects, self._launch_forks):
            while len(kept) > MAX_LAUNCH_PROJECTS:
                kept.pop(min(kept, key=lambda k: (kept[k][0], k)))

    def launch_project_of(self, run_id: str) -> tuple[bool, str | None]:
        """5.2 ETA: (a launch owns the run, the launch repo's project or None): its own newest run.launched, else the
        launch whose end named it (a forked resume). api._launch_project's facts."""
        if run_id in self._launch_projects:
            return True, self._launch_projects[run_id][1]
        fork = self._launch_forks.get(run_id)
        if fork is not None and fork[1] in self._launches:
            return True, self._launches[fork[1]][1]
        return False, None

    def _loop_claim(self, event: dict) -> None:
        """C9 fix (unfiled loop sessions): a loop's short `claude -p` calls (the grader's model calls) send their first hooks
        before the registry's next poll lists the pid, so the ingest stores them as claims that are not live, and the row's
        status comes from the registry, which knows no parent: the session showed unfiled while it worked. The loop link
        on such a claim is not the claim's word alone: the ingest set it only after the launcher matched the marker to a
        loop child it started (hook_ingest._loop_parent). So the link (never the status, A5) is kept, from a claim on a
        session the collector had never seen ("unknown": never a session another source already showed, so a forged
        claim cannot move a known session out of Needs you). Only a session's own top-level loop link from a hook, and
        never over a parent another source gave."""
        if not is_loop_claim(event):
            return
        run_id = event["run_id"]
        if run_id in self._loop_claims:
            return
        if len(self._loop_claims) >= MAX_LOOP_CLAIMS:  # bounded: the oldest goes (insertion order)
            self._loop_claims.pop(next(iter(self._loop_claims)))
        self._loop_claims[run_id] = (event["parent_run_id"], event["root_run_id"])
        state = self._runs.get(run_id)
        if state is not None and state.first_parent is None:
            state.first_parent, state.first_root, state.first_link = event["parent_run_id"], event["root_run_id"], "loop"
            self._eta_rev += 1  # 5.2 ETA fix round
            self._families = None
            self._kids = None
            self._meaningful = None

    def _family_activity(self) -> dict[str, str]:
        """family_activity(), computed again only when an event arrived (or a run was dropped) since the last call."""
        if self._families is None or self._families[0] != self._seq:
            self._families = (self._seq, family_activity(self._runs))
        return self._families[1]

    def _descendant_label_calls(self) -> dict[str, tuple]:
        """5.2 TL fix round 2: descendant_label_calls(), computed again only when an event arrived (or a run dropped)."""
        if self._kids is None or self._kids[0] != self._seq:
            self._kids = (self._seq, descendant_label_calls(self._runs))
        return self._kids[1]

    def _meaningful_activity(self) -> dict[str, str]:
        """HR: meaningful_family_activity(), computed again only when an event arrived (or a run was dropped)."""
        if self._meaningful is None or self._meaningful[0] != self._seq:
            self._meaningful = (self._seq, meaningful_family_activity(self._runs))
        return self._meaningful[1]

    def is_open(self, run_id: str) -> bool:
        """HR: the tracker holds this run and its newest observation is not an end (a run a hide can name)."""
        state = self._runs.get(run_id)
        return state is not None and not (state.obs and state.obs[-1][2] == "ended")

    def _one(self, event: dict, seq: int) -> None:
        if event["source"].get("claim", "live") != "live":
            self._loop_claim(event)
            return  # A5: a hook claim the collector could not cross-check never shapes status or attention (channel doc 11.3)
        if event["type"] == NOTICE_TYPE:
            self._agent_notice(event["ts"], event["data"])  # 5.2 FN: the subagent's, never its parent's activity
            return
        if event["type"] in ("run.launched", "launch.ended"):
            self._launch_project(event)  # 5.2 ETA: its launch repo (read before the skip below: never a status)
            self._eta_rev += 1
        if event["type"] in IGNORED_TYPES:
            return  # A3d: a ledger line's pseudo run is no session: never a board row, an attention item or a status
        run_id, etype, ts, data = event["run_id"], event["type"], event["ts"], event["data"]
        state = self._runs.get(run_id)
        if state is None:  # a run.info's links are handled by _resolve_families, not as the run's own first link
            state = self._runs[run_id] = (_RunState(None, run_id, None) if etype == "run.info" else
                                          _RunState(event["parent_run_id"], event["root_run_id"], event["link"]))
            state.born = seq
            self._eta_rev += 1  # 5.2 ETA fix round: a new run (its parent link, a repo key) can change the history
            if state.first_parent is None and run_id in self._loop_claims:
                state.first_parent, state.first_root = self._loop_claims[run_id]
                state.first_link = "loop"
        elif state.first_parent is None and event["parent_run_id"] and etype != "run.info":
            state.first_parent, state.first_root, state.first_link = (event["parent_run_id"], event["root_run_id"],
                                                                      event["link"])
            self._eta_rev += 1
        if etype in ETA_TYPES:
            self._eta_rev += 1  # 5.2 ETA fix round: an event the history reads
        agent_kind = (event.get("agent") or {}).get("kind")
        if state.kind is None and isinstance(agent_kind, str):
            state.kind = agent_kind  # wi-n (the API's state.meta kind)
        if agent_kind == "script" and event["source"].get("kind") == "script.client":
            state.client_script = True  # wi-n (the API's client_script: the collector's own route sets this source)
        if etype == "run.started" and state.project is None and isinstance(data.get("project_label"), str) \
                and data["project_label"]:
            state.project = data["project_label"]  # 5.2 ETA: the API's meta project (the first one fed wins)
        if etype in ("run.status", "run.ended"):
            if any(o[4] == event["event_id"] for o in state.obs):  # the same observation fed twice (bounded memory: only
                return  # the retained observations are remembered; an older duplicate sorts first and is trimmed again)
            status = data["status"] if etype == "run.status" else "ended"
            if data.get("pid") is not None and (ts, seq) >= state.pid[:2]:
                state.pid = (ts, seq, data["pid"])
            state.obs.append((ts, seq, status, data.get("waiting_for") if etype == "run.status" else None,
                              event["event_id"]))
            state.obs.sort(key=lambda o: (o[0], o[1]))
            for old in state.obs[:-MAX_OBSERVATIONS]:  # oldest first
                last_ts, last_status, entered = state.trimmed
                if old[0] < last_ts:
                    continue  # an older observation that arrived late: it can't be placed in the trimmed history
                state.trimmed = (old[0], old[2], entered if old[2] == last_status else old[0])
            del state.obs[:-MAX_OBSERVATIONS]
            if status == "idle":  # (5.2 FX2 review M1) the earliest idles since the last activity, kept apart from obs
                _idle_seen_feed(state, ts)  # so a flood of later (forged) observations never pushes the first one out
            if event["source"]["kind"] == "claude.registry":
                state.registry_obs.add(event["event_id"])
            state.registry_obs.intersection_update(o[4] for o in state.obs)  # bounded like obs
            if status == "idle" and event["source"]["kind"] == "claude.hook" and data.get("reason") in SOFT_IDLE_REASONS:
                state.soft_obs.add(event["event_id"])  # 5.2 BW: a SessionStart's idle is no turn end
            state.soft_obs.intersection_update(o[4] for o in state.obs)
            if etype == "run.ended":
                _turn_end_feed(state, ts)  # 5.2 BC fix round: a grace anchor (subagents)
            if etype == "run.ended" and (ts, seq) >= state.ended_outcome[:2]:
                state.ended_outcome = (ts, seq, data["outcome"])
        elif etype == "run.info":
            if (ts, seq) >= state.info[:2]:
                state.info = (ts, seq, event)
            focused = data.get("last_focused_ts")
            if isinstance(focused, str) and focused > state.focused:
                state.focused = focused  # 5.2: kept apart from the latest run.info (ordered by lastActivityAt, not focus)
        elif etype in BG_TYPES:
            self._agent_end(etype, ts, data)  # (fix round 3) a background agent's end closes its subagent's items
            _bg_feed(state.bg, etype, ts, data)  # 5.2 BG: never activity (a notice's end must not make a run working)
            _bg_meta_feed(state.bg_meta, state.bg, etype, ts, data)  # 5.2 ETA fix round: its scope and how it ended
            _bg_due_feed(state.bg_due, state.bg, etype, ts, data)  # 5.2 BW: a wake-up's or a monitor's own time
        elif etype == "turn.labeled":
            _label_feed(state, ts, data)  # 5.2 TL: never activity (it is read against the turn end that follows it)
        elif etype != "run.title" and (event["source"]["kind"] == "claude.transcript"
                                       or etype in ("usage", "tool.started", "tool.ended", "turn.ended", "turn.started")
                                       or etype in SCRIPT_ACTIVITY_TYPES):  # B8b
            # (A3b review R1: a title line is a rename, not work: it never makes a run working or revives a stale one)
            _call_feed(state, etype, ts, data)  # 5.2 BW: the open-call rule's facts
            _active_feed(state, ts)  # 5.2 BC fix round: the grace's "did it do anything after its turn end"
            if etype == "tool.started":
                _label_tool_feed(state, ts, data, event["source"]["kind"] == "claude.hook")  # 5.2 TL (label_of)
            elif etype == "tool.ended":
                _label_tool_end_feed(state, ts, data)
            # A3b: a turn.ended at the same time as the turn's last usage record wins the tie (the turn is over)
            if ts > state.last_activity or (ts == state.last_activity and etype == "turn.ended"):
                if etype != "turn.ended" and (state.last_activity_kind == "turn.ended" or not state.busy_since):
                    state.busy_since = ts
                state.last_activity, state.last_activity_kind = ts, etype
        if etype in ("turn.prompted", "turn.started"):
            _turn_start_feed(state, etype, ts, data)  # 5.2 BW fix round: a wake-up ends at the next turn
            if ts > state.turn_begun:
                state.turn_begun = ts  # 5.2 TL: any new turn ends a label
        if self._turns:
            feed_turn(state.b4, event)  # B4 (wi-n: factored out, unchanged)
        elif etype == "turn.ended" and ts > state.b4.transcript_end:
            # wi-n: without turn state (the collector's tracker) only the newest transcript turn end is kept, one string
            # per run: _relevant's "a turn ended within the stale window" clause then picks the same rows as the page's
            state.b4.transcript_end = ts
        if etype in ("usage", "run.started") and data.get("model"):
            model_ts = "" if etype == "run.started" else ts
            if model_ts >= state.model[0]:
                state.model = (model_ts, data["model"])

    # --- derivation ---------------------------------------------------------------------------------------------------------
    def _derive(self, run_id: str, state: _RunState, now: datetime) -> RunStatus:
        transitions = []
        for ts, _seq, status, waiting, _eid in state.obs:
            if not transitions or transitions[-1][1:] != (status, waiting):
                transitions.append((ts, status, waiting))
        outcome = state.ended_outcome[2]
        if transitions:  # observed (registry status, or a run.ended): activity after an end does NOT reopen a run,
            since, status, waiting = transitions[-1]  # only a newer observation does
            source = "observed"
            if status in OVERRIDABLE_BY_ACTIVITY and state.obs[-1][4] in state.registry_obs \
                    and state.last_activity > state.obs[-1][0] \
                    and state.last_activity_kind != "turn.ended" \
                    and now.timestamp() - _parse_ts(state.last_activity) <= ACTIVE_WINDOW_S:
                # A3b: newer, recent transcript activity outranks an idle observation (OVERRIDABLE_BY_ACTIVITY)
                status, waiting, source = "working", None, "transcript"
                since = max(state.busy_since or state.last_activity, state.obs[-1][0])
        elif state.last_activity:
            source = "transcript"
            waiting = None
            age = now.timestamp() - _parse_ts(state.last_activity)
            if age <= ACTIVE_WINDOW_S:
                status = "idle" if state.last_activity_kind == "turn.ended" else "working"
            else:
                status = "unknown"
            since = state.last_activity
        else:
            status, waiting, since, source = "unknown", None, state.info[0] or "1970-01-01T00:00:00.000Z", "none"
        reopen_end = untouched_reopen(state, transitions)  # (an end already newest: the same row)
        if reopen_end is not None:  # 5.2 stuck row: opened in the app, nothing run since: still the end it was
            status, waiting, since, source = "ended", None, reopen_end[0], "observed"
            transitions = transitions[:reopen_end[1] + 1]
        open_call = None  # 5.2 BW: the open-call rule (OPEN_CALL_CAP_S)
        call = open_call_of(state)
        if call and now.timestamp() - _parse_ts(call) <= OPEN_CALL_CAP_S \
                and self._agent_ends.get(run_id, "") < call:  # (review: a subagent stopped mid-call is not working)
            last = state.obs[-1] if state.obs else None
            soft = last is not None and (last[0] < call or last[4] in state.registry_obs or last[4] in state.soft_obs)
            if (status == "unknown" and source == "transcript") or (status == "idle" and soft):
                status, waiting, since, source = "working", None, call, "transcript"  # (since: the call, order-free)
                open_call = call
        info = state.info[2]
        idata = info["data"] if info else {}
        last_active = last_active_of(state)  # (5.3 E2b item 3: the one staleness anchor, shared with label_of)
        quiet = (
            not last_active or now.timestamp() - _parse_ts(last_active) > STALE_IDLE_S)
        background, promoted = None, None
        own_work = None  # 5.3 E2b item 2
        tests_since = None  # 5.2 ETA
        closed = ()  # 5.2 BW
        grace = ()  # BW fix round (BC fix round: the anchors)
        if state.bg and not quiet:  # 5.2 BG (a stale run's items are closed)
            subagent = state.first_link == "subagent"
            stopped = self._agent_ends.get(run_id, "")  # (fix round 3) its parent's item for it ended: stopped/done
            closer = {"ended": stopped, "subagent": False} if stopped else \
                {"ended": state.ended_outcome[0], "subagent": subagent}
            grace = () if stopped else self._grace_of(run_id, state)  # BW fix round: a completion's grace
            done = tuple(self._agent_finished.get(run_id, ()))  # 5.2 FN: its "finished" notices close at once
            more = {"grace": grace, "turns": state.turn_starts, "done": done}
            background = bg_open(state.bg, now, due=state.bg_due, **closer, **more)
            own_work = background  # 5.3 E2b item 2: whatever the status (the served one is cut to idle rows below)
            closed = bg_closed(state.bg, now, due=state.bg_due, **closer, **more)  # 5.2 BW: by the same rule
            if background is not None and status == "unknown" and source == "transcript" \
                    and state.last_activity_kind == "turn.ended":
                status, promoted = "idle", "unknown"  # quiet transcript activity, but its work goes on: idle
            elif background is not None and status == "ended" and subagent and outcome != "fail":
                status, promoted = "idle", "ended"  # a subagent that ended its turn waiting on its own work
            elif status != "idle":
                background = None  # working, waiting: as before
            if background == "tests":  # 5.2 ETA: the open test run's start, by the rule that found it open
                tests_since = bg_tests_since(state.bg, now, ended=stopped, subagent=False, done=done) if stopped else \
                    bg_tests_since(state.bg, now, ended=state.ended_outcome[0], subagent=subagent, grace=grace,
                                   done=done)
        turn_label = None  # 5.2 TL
        served = transitions  # (the turn facts below read the observed ones only)
        labelled = None if state.first_link == "subagent" else \
            label_of(state, now, self._descendant_label_calls().get(run_id, ()))
        if labelled is not None:
            turn_label = labelled[0]
            if turn_label == "needs_you" and status in LABEL_TAKES:
                # whatever background is open; its entry into waiting is a transition, so the alert machinery (alerts.
                # entries) raises it once, keyed on that time (at the turn end, kept after the newest observation)
                # (TL review 3) an observed idle at or after the label keys it, so a transcript end read later (a
                # late write, a skewed clock) never moves the time and raises the alert a second time
                newest = transitions[-1] if transitions else None
                observed = newest is not None and newest[1] == "idle" and newest[0] >= state.label[0]
                at = newest[0] if observed else max(labelled[1], newest[0]) if newest else labelled[1]
                status, waiting, since = "waiting_input", LABEL_WAITING, at
                background, promoted, tests_since = None, None, None
                served = transitions + [(at, status, waiting)]
        stale = status in STALE_STATUSES and quiet
        return RunStatus(run_id, status, waiting, since, source, outcome, state.first_parent, state.first_root or run_id,
                         state.first_link, idata.get("desktop_id"), state.model[1] or idata.get("model"),
                         idata.get("effort"), idata.get("permission_mode"), idata.get("archived"), served,
                         state.pid[2], last_active, stale,
                         (state.trimmed[1], state.trimmed[2]) if state.trimmed[0] else None,
                         _b4_facts(state, transitions),
                         wake_parent=_flag(idata.get("wake_parent")), last_focused=state.focused or None,
                         background=background, bg_promoted_from=promoted, bg_tests_since=tests_since,
                         bg_closed=closed, open_call=open_call, bg_grace=max((e for e, after in grace if not after), default=""),
                         bg_anchors=grace, turn_label=turn_label, own_work=own_work, turn_begun=state.turn_begun)

    def snapshot(self, now: datetime | None = None, *, relevant_only: bool = False) -> dict[str, RunStatus]:
        """Current status per run, with families resolved (parent, root, link) across run.info and envelope links.
        relevant_only: derive only the runs that can be live or need attention (observed and not ended, recent transcript
        activity, failed recently) plus their ancestors, so a long history costs a cheap string comparison per run, not a
        derivation (R4). The rows it returns are the same as in the full snapshot."""
        now = now or datetime.now(timezone.utc)
        runs = self._runs if not relevant_only else {r: self._runs[r] for r in self._relevant(now)}
        rows = {run_id: self._derive(run_id, state, now) for run_id, state in runs.items()}
        finish_rows(rows, self._runs, now, self._family_activity)
        return rows

    def _relevant(self, now: datetime) -> set:
        active = _ts(now.timestamp() - ACTIVE_WINDOW_S)
        failed = _ts(now.timestamp() - FAILED_WINDOW_S)
        finished = _ts(now.timestamp() - STALE_IDLE_S)  # B4: a turn that ended within the stale window can be "your turn"
        background = _ts(now.timestamp() - BG_CAP_S)  # 5.2 BG: an open background item (a quiet or ended run may be idle)
        calling = _ts(now.timestamp() - OPEN_CALL_CAP_S)  # 5.2 BW: a tool call that may still be open
        chosen = {run_id for run_id, s in self._runs.items()
                  if (s.obs and s.obs[-1][2] != "ended") or (not s.obs and s.last_activity >= active)
                  or (not s.obs and s.calls and max(s.calls.values()) >= calling)
                  or (s.ended_outcome[2] == "fail" and s.ended_outcome[0] >= failed)
                  or (s.bg and _bg_maybe_open(s.bg, background))
                  # 5.2 BW: an item that ended within the stale window can be a listed turn's work_ended_at (a
                  # subagent's, whose own row is ended)
                  or (s.bg and any(end >= finished for _start, end, _l in s.bg.values()))
                  or (not s.obs and s.b4.transcript_end >= finished)}
        # (b9b V1; wi-n: a tracker made with turns=False, the collector's, keeps the transcript turn end for this clause
        # alone. Such a run has no observation, so its status is idle or unknown from its transcript: it adds to no live
        # count and no attention item, but it is on the rows the page judges Your turn and the stuck runs' families on)
        by_desktop = _desktop_map(self._runs)
        for run_id in list(chosen):  # ancestors, so parents and roots resolve exactly as in the full snapshot
            node = run_id
            for _ in range(MAX_FAMILY_DEPTH):
                node = _parent_candidate(self._runs[node], by_desktop) if node in self._runs else None
                if node is None or node in chosen or node not in self._runs:
                    if node is not None and node in self._runs:
                        chosen.add(node)
                    break
                chosen.add(node)
        return chosen


def _ts(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _desktop_map(states: dict) -> dict:
    return {s.info[2]["data"]["desktop_id"]: run_id for run_id, s in states.items() if s.info[2] is not None}


def _parent_candidate(state: _RunState, by_desktop: dict) -> str | None:
    info = state.info[2]
    if info is not None:
        parent = info["parent_run_id"] or by_desktop.get(info["data"].get("parent_desktop_id"))
        if parent:
            return parent
    return state.first_parent


def _reaches(rows: dict, start: str, target: str) -> bool:
    """True if walking parents from `start` reaches `target` (bounded)."""
    node = start
    for _ in range(MAX_FAMILY_DEPTH):
        if node == target:
            return True
        node = rows[node].parent_run_id if node in rows else None
        if node is None:
            return False
    return True  # too deep: treat as a cycle


def _resolve_families(rows: dict[str, RunStatus], states: dict[str, _RunState], by_desktop: dict | None = None) -> None:
    """Parent and link: the latest run.info's envelope link, else its parent desktop id resolved through every run.info's
    desktop id, else the run's first envelope link (a subagent's session). Root: walk parents to the top (cycle-safe).
    `by_desktop`: _desktop_map(states) when the caller already has it (B6b)."""
    by_desktop = _desktop_map(states) if by_desktop is None else by_desktop
    for run_id, row in rows.items():
        info = states[run_id].info[2]
        if info is None:
            continue
        parent, link = info["parent_run_id"], info["link"]
        if parent is None and info["data"].get("parent_desktop_id"):
            parent = by_desktop.get(info["data"]["parent_desktop_id"])
            link = info["data"].get("parent_link") if parent else None
        if parent and parent != run_id and not _reaches(rows, parent, run_id):  # never close a cycle (forged data)
            row.parent_run_id, row.link = parent, link
    for run_id, row in rows.items():
        node, seen = run_id, {run_id}
        for _ in range(MAX_FAMILY_DEPTH):
            parent = rows[node].parent_run_id if node in rows else None
            if parent is None or parent in seen or parent not in rows:
                break
            seen.add(parent)
            node = parent
        top_parent = rows[node].parent_run_id
        # the top of the walk is the root; if the top still names a parent we have no events for (pruned, not seen yet),
        # fall back to the root its own events claimed
        row.root_run_id = node if top_parent is None or top_parent in seen else (states[node].first_root or node)
    for run_id, row in rows.items():  # 5.2 D8x: after every edge is resolved, so the order runs were seen in never matters
        row.grader_path = grader_path(rows, run_id)


def grader_path(rows: Mapping[str, RunStatus], run_id: str) -> tuple:
    """5.2 D8x (R-O-3): for a subagent whose chain of link-"subagent" parents reaches a run with link "loop" (a loop's
    grader or proposer session): (its parent, ..., that session, that session's parent). Else (): not a subagent, a
    chain through any other link, a parent with no row yet (a child seen before its parent: it folds once the parent is
    known, since the path is rebuilt from the resolved edges at every snapshot), a cycle, or deeper than MAX_FAMILY_DEPTH.
    Whether the last run is a loop is the caller's to judge (named_project's `is_loop`: each side's own meta)."""
    row = rows.get(run_id)
    if row is None or row.link != "subagent":
        return ()
    path, node = [], row
    for _ in range(MAX_FAMILY_DEPTH):
        parent = node.parent_run_id
        if not isinstance(parent, str) or parent == run_id or parent in path or parent not in rows:
            return ()
        path.append(parent)
        node = rows[parent]
        if node.link == "loop":
            loop = node.parent_run_id
            return (*path, loop) if isinstance(loop, str) and loop != run_id and loop not in path else ()
        if node.link != "subagent":
            return ()
    return ()


# --- Stage 4 hand checks: the safety net for a run that shows working long after anything happened ----------------------
# A run whose latest OBSERVATION says it is busy (working, starting, stopping) can keep saying so when the observation
# that ends it never comes (the user's case: a subagent resumed by SendMessage whose second finish was dropped as a
# duplicate). Activity never ends an observed status (only a newer observation does), so without this the board would
# show it as working forever. A busy run with NO activity of any kind, its own or any descendant's (an orchestrator waiting
# on a subagent that works is not silent), for longer than SILENT_BUSY_S is shown as `unknown` and stale: off the live
# board and its counts, like A3b's stale idle; the store is unchanged and any activity brings it back at once.
# Why 2 h: well above every legitimate silence. A tool call sends PreToolUse / PostToolUse (and a transcript writes its
# records) at its start and end, and Claude Code's longest foreground tool call is 10 minutes; stuck.py already calls a run
# quiet for 10 minutes, or 30 minutes (NO_ACTIVITY_OPEN_TOOL_S) with a tool call open, "may be stuck". So a stuck run is
# listed as stuck for at least 1.5 h before the net takes it off the board (and off the stuck list, which skips stale
# runs): a run silent for 2 h is not stuck in a way the user can still act on from the list; it is a lost end.
# Not netted: a run whose latest observation comes from the desktop's session registry (claude.registry). The registry
# lists live sessions only, so a busy status there is a session that exists and hangs: it stays on the stuck list.
SILENT_BUSY_S = 2 * 3600.0
BUSY_STATUSES = frozenset({"starting", "working", "stopping"})


def finish_rows(rows: dict[str, RunStatus], states: dict[str, _RunState], now: datetime, families=None,
                by_desktop: dict | None = None) -> None:
    """In place, the steps every set of derived rows takes after _derive, in this order (the snapshot, run details'
    family rows and a pipeline step's extra rows all call it, so they agree): families resolved, 5.2 BG's session
    exit, then the busy safety net."""
    _resolve_families(rows, states, by_desktop)
    _bg_session_exit(rows, states, now)
    silence_busy(rows, states, now, families)


def silence_busy(rows: dict[str, RunStatus], states: dict[str, _RunState], now: datetime, families=None) -> None:
    """In place: each busy row whose family has had no activity for longer than SILENT_BUSY_S becomes unknown and stale.
    `states` is every run the tracker holds (not only the rows), so a full and a relevant-only snapshot agree. `families`:
    a callable returning family_activity(states) (the tracker's cached one); None computes it here."""
    cutoff = _ts(now.timestamp() - SILENT_BUSY_S)
    quiet = [row for row in rows.values() if row.status in BUSY_STATUSES and row.last_active < cutoff]
    if not quiet:
        return  # the usual case: no walk at all
    latest = families() if families is not None else family_activity(states)
    for row in quiet:
        state = states.get(row.run_id)
        if latest.get(row.run_id, "") >= cutoff or (state is not None and state.obs
                                                     and state.obs[-1][4] in state.registry_obs):
            continue  # active, or the desktop's registry itself says busy: a live session that hangs stays "may be stuck"
        row.status, row.waiting_for, row.stale = "unknown", None, True
        row.since = row.last_active or row.since


def family_activity(states: dict[str, _RunState]) -> dict[str, str]:
    """Per run: the newest activity, observation or run.info of the run itself or any descendant (bounded walks up each
    run's ancestors, cycle-safe). It does not depend on the time, so the tracker caches it until the next event: a board
    with a silenced row no longer walks every run on every snapshot (second review)."""
    by_desktop = _desktop_map(states)
    latest: dict[str, str] = {}
    for run_id, s in states.items():
        mine = max(s.last_activity, s.obs[-1][0] if s.obs else "", s.info[0])
        node, seen = run_id, set()
        for _ in range(MAX_FAMILY_DEPTH + 1):
            if node is None or node in seen:
                break
            seen.add(node)
            if latest.get(node, "") < mine:
                latest[node] = mine
            node = _parent_candidate(states[node], by_desktop) if node in states else None
    return latest


# --- HR (stage 5.1, fix round M1): what brings a hidden run back --------------------------------------------------------------
# A hidden run comes back on NEWER MEANINGFUL activity only, never on the registry repeating itself: the Claude app rewrites
# a busy session's file with a fresh statusUpdatedAt while nothing changes, and a stuck run would otherwise come back on
# every poll. Meaningful, by source timestamp:
#   * any activity the tracker counts (transcript, hook, tool, turn, script: last_activity);
#   * an observation from anything but the registry (a hook's status is activity in itself);
#   * a registry observation that CHANGES (status, waiting_for) from the observation before it. The registry's own ends
#     (a dead process, a removed file) are skipped, so a "reopened" run whose status is the one in force before the end
#     is no change (and a hidden run that leaves the board keeps its mark); another source's end counts while it is in
#     force (a real outcome), and is skipped once a later observation undid it;
#   * a run.info only when the source stamped it (lastActivityAt or createdAt; the index otherwise stamps it "now").
# silence_busy and family_activity keep their own (raw) rule: this map serves the hide marks only.
_ANY_WAITING = object()  # the trimmed history keeps a status but not its waiting_for: compare the status alone


def meaningful_activity(state: _RunState) -> str:
    """HR: the newest meaningful activity of one run ("" when none)."""
    newest = state.last_activity
    info = state.info[2]
    if info is not None and (info["data"].get("last_activity_ts") or info["data"].get("created_ts")):
        newest = max(newest, state.info[0])
    last = len(state.obs) - 1
    prev = (state.trimmed[1], _ANY_WAITING) if state.trimmed[0] else None
    if state.trimmed[0]:
        newest = max(newest, state.trimmed[2])  # (the status in force when the history was trimmed began then)
    for i, (ts, _seq, status, waiting, event_id) in enumerate(state.obs):
        if status == "ended" and (i < last or event_id in state.registry_obs):
            continue  # the registry's end, or an end a later observation undid: the status before it is still in force
        changed = prev is None or status != prev[0] or (prev[1] is not _ANY_WAITING and waiting != prev[1])
        if changed or event_id not in state.registry_obs:
            newest = max(newest, ts)
        prev = (status, waiting)
    return newest


def meaningful_family_activity(states: dict[str, _RunState]) -> dict[str, str]:
    """HR: per run, the newest meaningful activity of the run itself or any descendant (the walk family_activity makes)."""
    by_desktop = _desktop_map(states)
    latest: dict[str, str] = {}
    for run_id, s in states.items():
        mine = meaningful_activity(s)
        node, seen = run_id, set()
        for _ in range(MAX_FAMILY_DEPTH + 1):
            if node is None or node in seen:
                break
            seen.add(node)
            if latest.get(node, "") < mine:
                latest[node] = mine
            node = _parent_candidate(states[node], by_desktop) if node in states else None  # (family_activity's walk)
    return latest


def current_status(events, now: datetime | None = None) -> dict[str, RunStatus]:
    """Pure: the status of every run from events in seq order."""
    return StatusTracker().feed(events).snapshot(now)


def loop_family(rows: "dict[str, RunStatus]") -> set:
    """C5b (item 11): the Claude sessions a loop started (filed under the loop's run with link "loop", from the
    MC_LOOP_RUN marker) and everything under them (their subagents). Their waits, ends and turns are the loop's own work:
    never Your turn, a "needs you" item, a stuck row or an alert (the loop's run itself is not in the set)."""
    found = {run_id for run_id, row in rows.items() if row.link == "loop"}
    grew = True
    while grew:  # descendants: each pass adds a level (bounded by the rows)
        more = {run_id for run_id, row in rows.items() if run_id not in found and row.parent_run_id in found}
        found |= more
        grew = bool(more)
    return found


def without_loop_family(rows: "dict[str, RunStatus]") -> dict:
    family = loop_family(rows)
    return {run_id: row for run_id, row in rows.items() if run_id not in family}


def needs_attention(rows: dict[str, RunStatus], now: datetime | None = None,
                    failed_window_s: float = FAILED_WINDOW_S) -> list[dict]:
    """Runs waiting for approval or input, and runs that failed recently, OLDEST first. Each item carries the grouping key
    (the family root, so A4 can group alerts) and the run's transition history. No alert logic here."""
    now = now or datetime.now(timezone.utc)
    items = []
    for row in rows.values():
        if row.status in ATTENTION_STATUSES:
            reason = row.status
        elif row.outcome == "fail" and now.timestamp() - _parse_ts(row.since) <= failed_window_s:
            reason = "failed"
            if row.failure_seen:
                continue  # 5.3 E2b item 5: the user pressed Seen on this failure (apply_marks); a new failure is back
        else:
            continue
        items.append({"run_id": row.run_id, "group_key": row.root_run_id, "reason": reason, "waiting_for": row.waiting_for,
                      "since": row.since, "seconds": row.seconds_in_status(now), "desktop_id": row.desktop_id,
                      "transitions": list(row.transitions[-16:])})
    items.sort(key=lambda i: (i["since"], i["run_id"]))
    return items


def done_row(row: RunStatus) -> bool:
    """5.2 SY: an idle, not stale row whose turn ended with the "done" label (TURN_LABELS): finished, off the board.
    5.3 E2b item 7: or one the user marked finished (RunStatus.marked_finished: the same place, the Finished fold)."""
    if row.marked_finished and row.status == "idle" and not row.stale:
        return True  # 5.3 E2b item 7: Mark finished (apply_marks)
    return row.turn_label == "done" and row.status == "idle" and not row.stale


# --- 5.3 E2b: the user's two row marks, applied to the rows every reader judges ---------------------------------------------
# Kept next to HR's hide marks (agents_settings, core/agents/hidden_runs.py) and the label rule: each reader (api.live,
# api.attention, the collector's health count and the status answer's judgement) calls apply_marks on its rows once,
# before anything is judged, so the board, the attention list, the alerts and the status answer agree.
#   * Mark finished (item 7): a mark (run id, marked at) puts an idle run in the Finished fold, as a "done" label does,
#     until a new turn starts (finished_mark_holds). The collector refuses it on a run that is not idle (working,
#     waiting, ended, unknown or stale): finishable.
#   * Seen on a failure (item 5): the B4 seen marks (run id -> the time marked) also clear a failed row whose failure
#     (its `since`, the time the attention item and the Seen action name) is at or before the mark: off Needs you, its
#     count and its alert, back at the next failure (a later end, so a later `since`).
WORKING_LIKE_STATUSES = frozenset({"starting", "working", "stopping"})  # = your_turn.WORKING_LIKE (a test checks)


def finishable(row: RunStatus) -> bool:
    """5.3 E2b item 7: a row Mark finished may name: idle and not stale (a working, waiting, ended or quiet run is
    refused)."""
    return row.status == "idle" and not row.stale


def finished_mark_holds(row: RunStatus, marked_at: str) -> bool:
    """5.3 E2b item 7: a Mark finished made at `marked_at` is still in force: the row is finishable and no turn started
    (a prompt, a wake-up, a turn.started) and no working-like status was observed after the mark."""
    if not finishable(row) or not isinstance(marked_at, str):
        return False
    if row.turn_begun > marked_at:
        return False  # a new turn started: back to Running now
    return not any(ts > marked_at and status in WORKING_LIKE_STATUSES for ts, status, _w in row.transitions)


def failure_at(row: RunStatus) -> str:
    """5.3 E2b item 5 (review finding 1): when the run's current failure happened: its last `ended` transition (the
    observed status, or the trimmed history it continues), else the row's own `since`. The same time alerts.entries keys
    a failure alert on; unlike `since` it does not move when a resumed run changes status."""
    last_end = None
    carried = row.entered_before
    for n, (ts, status, _waiting) in enumerate(row.transitions):
        if status == "ended":
            last_end = carried[1] if n == 0 and carried and carried[0] == "ended" else ts
    return last_end or row.since


def apply_marks(rows: dict, finished=(), seen: Mapping | None = None) -> dict:
    """5.3 E2b items 5 and 7: `rows` with each row's marked_finished and failure_seen set from the user's marks (new
    RunStatus objects for the rows a mark changes; the rest are the same objects). `finished`: ((run id, marked at),
    ...) (agents_settings.finished_runs); `seen`: run id -> the time marked seen (AgentsSettings.seen_map())."""
    finished = dict(m[:2] for m in finished if isinstance(m, (tuple, list)) and len(m) >= 2)
    seen = seen or {}
    if not finished and not seen:
        return rows
    out = dict(rows)
    for run_id in set(finished) | set(seen):
        row = rows.get(run_id)
        if row is None:
            continue
        mark = finished.get(run_id)
        done = mark is not None and finished_mark_holds(row, mark)
        marked = seen.get(run_id)
        failed = row.outcome == "fail" and isinstance(marked, str) and marked >= failure_at(row)
        if done != row.marked_finished or failed != row.failure_seen:
            out[run_id] = replace(row, marked_finished=done, failure_seen=failed)
    return out


def work_families(rows: Mapping[str, RunStatus]) -> set:
    """5.3 E2b item 2: the runs waiting on background work: each run with its own open work (own_work, whatever its
    status) and the parent of a subagent with it, up the subagent links only (at most MAX_FAMILY_DEPTH): a side
    session's or a builder's work never covers its starter, so a starter that really hangs is still "may be stuck"
    (review finding 2)."""
    out: set = set()
    for run_id, row in rows.items():
        if row.own_work is None:
            continue
        out.add(run_id)
        node = row
        for _ in range(MAX_FAMILY_DEPTH):
            parent = node.parent_run_id
            if node.link != "subagent" or not parent or parent == node.run_id or parent in out:
                break
            out.add(parent)
            node = rows.get(parent)
            if node is None:
                break
    return out


def _shown_live(rows: dict[str, RunStatus]) -> dict[str, RunStatus]:
    """A3b: the live runs the board shows: every live run that is not stale, plus each stale live ANCESTOR of one (so a
    stale parent of a working child keeps the tree readable; it is marked stale). 5.2 SY: a done row (done_row) is left
    out the same way, and kept only as the ancestor of a run that is shown (not counted: board_counts)."""
    shown = {run_id: row for run_id, row in rows.items() if row.status in LIVE_STATUSES and not row.stale}
    shown = {run_id: row for run_id, row in shown.items() if not done_row(row)}  # 5.2 SY: off the board
    for row in list(shown.values()):
        parent, depth = row.parent_run_id, 0
        while parent is not None and depth < MAX_FAMILY_DEPTH and parent in rows:
            above = rows[parent]
            if above.status in LIVE_STATUSES and above.stale:
                shown[parent] = above
            elif done_row(above):
                shown[parent] = above  # 5.2 SY: a done ancestor of a shown run, kept the same way
            parent, depth = above.parent_run_id, depth + 1
    return shown


def finished_runs(rows: dict[str, RunStatus]) -> list[RunStatus]:
    """5.2 SY: the done rows the board leaves out (see _shown_live), the newest turn end first (its `since`)."""
    shown = _shown_live(rows)
    done = [row for run_id, row in rows.items() if done_row(row) and run_id not in shown]
    return sorted(done, key=lambda r: (r.since, r.run_id), reverse=True)


def older_idle(rows: dict[str, RunStatus]) -> list[RunStatus]:
    """A3b: the stale live runs the board leaves out (see _shown_live), most recently active first."""
    shown = _shown_live(rows)
    older = [row for run_id, row in rows.items() if row.status in LIVE_STATUSES and row.stale and run_id not in shown]
    return sorted(older, key=lambda r: (r.last_active, r.run_id), reverse=True)


def live_board(rows: dict[str, RunStatus]) -> list[dict]:
    """Live runs grouped by family root; each run's live children (subagents, side sessions, forks) folded under it. A live
    run whose parent is not live hangs under its nearest live ancestor, else at the top of its group. A3b: stale runs are
    left out (older_idle() lists them), except a stale ancestor of a run that is shown, which is kept and marked stale."""
    live = _shown_live(rows)
    nodes = {run_id: {"run_id": run_id, "status": row.status, "waiting_for": row.waiting_for, "since": row.since,
                      "link": row.link, "model": row.model, "desktop_id": row.desktop_id, "stale": row.stale,
                      "background": background_of(row), "children": []}
             for run_id, row in live.items()}
    groups: dict[str, list] = {}
    for run_id in sorted(live, key=lambda r: (live[r].since, r)):
        holder, parent, depth = None, live[run_id].parent_run_id, 0
        while parent is not None and depth < MAX_FAMILY_DEPTH:
            if parent in nodes and parent != run_id:
                holder = nodes[parent]
                break
            parent = rows[parent].parent_run_id if parent in rows else None
            depth += 1
        if holder is not None:
            holder["children"].append(nodes[run_id])
        else:
            groups.setdefault(live[run_id].root_run_id, []).append(nodes[run_id])
    ordered = sorted(groups.items(), key=lambda g: (min(n["since"] for n in g[1]), g[0]))
    return [{"root_run_id": root, "runs": runs} for root, runs in ordered]


# --- wi-n: the Agents page's rules, shared by the API (api.live, api.attention) and the collector's /ingest/status -----------
# Moved here from api.py unchanged (api keeps its names), so the status route's counts and list are the page's own numbers
# from the same code, never a restatement. Pure: rows, ids and the settings' values in, plain values out.
STATUS_PILLS = {"starting": "working", "working": "working", "stopping": "working", "waiting_input": "waiting",
                "waiting_approval": "waiting", "idle": "idle"}


def pill_of(status: str, outcome: str | None = None) -> str:
    """s4-fix2: the pill of a status. An ended run's is "ended" ("failed" when it failed), never a live one: the fallback
    to "idle" made the Run details header say Idle beside a status line that said Ended. The live list and Older hold live
    statuses only, so they never meet the ended case."""
    if status == "ended":
        return "failed" if outcome == "fail" else "ended"
    return STATUS_PILLS.get(status, "idle")


def background_of(row: RunStatus) -> str | None:
    """5.2 BG: the ONE rule both answers serve (the page's live board and the status route's rows): an idle run's open
    background work, "tests" | "other", else None (never on a stale, working or waiting run)."""
    if row.status != "idle" or row.stale or row.background not in BG_LABELS:
        return None
    return row.background


def board_counts(board: list, rows: Mapping[str, RunStatus]) -> dict:
    """The live answer's Running now header (its `counts` without older_idle): each board run that is not stale (A3b: a
    stale parent kept for its live child is shown, not counted), by its pill. `board`: live_board(rows). (5.2 BG: the
    counts keep their shape and meaning; the page counts its idle rows with background work from the rows.)"""
    counts = {"working": 0, "waiting": 0, "idle": 0}

    def count(nodes):
        for n in nodes:
            if not n["stale"]:
                pill = pill_of(n["status"], rows[n["run_id"]].outcome)
                if not done_row(rows[n["run_id"]]):  # 5.2 SY: a done ancestor is shown, not counted
                    counts[pill] = counts.get(pill, 0) + 1
            count(n["children"])

    for g in board:
        count(g["runs"])
    return counts


def attention_rows(rows: Mapping[str, RunStatus], client_script) -> dict:
    """b9b S1 (api._attention_rows): the rows attention, the stuck list and Your turn are judged on. A client's script runs
    (`client_script(run_id)` true: made through /ingest/report) are left out whole, and (C5b item 11) a loop's own sessions
    and their subagents."""
    return {r: row for r, row in without_loop_family(rows).items() if not client_script(r)}


def cap_attention(found: list, reason_of, ts_of, limit: int) -> list:
    """b9b S1 (api._cap_attention): at most `limit`, oldest first: every waiting item before any failure, and the NEWEST of
    each (a flood of failures never hides an approval, nor an old item the one that just came)."""
    waiting = [x for x in found if reason_of(x) != "failed"]
    failed = [x for x in found if reason_of(x) == "failed"]
    kept = waiting[-limit:] + failed[-max(0, limit - len(waiting)):] \
        if len(waiting) < limit else waiting[-limit:]
    return sorted(kept, key=ts_of)


def launcher_made(source: object) -> bool:
    """The envelope of an event the collector's own launcher wrote (never an ingest client's)."""
    return isinstance(source, Mapping) and source.get("kind") == "launcher" and source.get("auth") == "internal"


LOOP_CARD_RANK = {"pending": 0, "superseded": 1, "approved": 1, "rejected": 1}


def feed_loop_card(cards: dict, run_id: str, data: Mapping, source) -> None:
    """C5b (api.c5b_feed_card): keep each loop's newest card state in `cards` (loop run id -> (card, rank, status)): the
    highest card number, and for one card its closing over its pending."""
    if not launcher_made(source):  # review L2: the launcher-made envelope (kind and internal auth)
        return
    card, status = data.get("card"), data.get("status")
    if type(card) is not int or status not in LOOP_CARD_RANK:
        return
    key = (card, LOOP_CARD_RANK[status])
    if run_id not in cards or key >= cards[run_id][:2]:
        cards[run_id] = (*key, status)


def cards_waiting(cards: Mapping) -> int:
    """C5b: how many loops have a promotion card waiting for the user (their newest card is still pending)."""
    return sum(1 for _card, _rank, status in cards.values() if status == "pending")


# --- wi-o: a loop's grader rows take the loop's name (docs/briefs/wi-o-loop-grader-label.md) -----------------------------------
# A loop's `claude -p` calls (its eval's grader, its proposer) are filed under the loop's run with link "loop" (C9: by process
# ancestry). Their own project is the eval work folder's, a new unnamed hash for every loop, so a rename never stuck. The
# one rule, called by the page (api._names) and the status list (status_route.row_label) with their own facts: such a run
# is named by its loop's project, unless the user renamed its own. Only the project the name is made from changes: each
# side then words and masks it exactly as it does the loop's own row (privacy off, semi and full alike).
def clean_label_of(settings, project_hash) -> str | None:
    """The user's label for a project hash, only if it passes the label rule (a planted settings value is never served).
    The one copy of that check (second review R-O-7): api._project_text, api._clean_label_of, status_route.project_text
    and user_renamed call it."""
    from . import agents_settings
    name = settings.label_for(project_hash) if settings is not None else None
    return name if name is not None and agents_settings.clean_label(name) == name else None


def user_renamed(label, settings) -> bool:
    """The user gave this salted project hash a name in the agents settings (one that passes the label rule)."""
    from . import agents_settings
    return agents_settings.valid_project_hash(label) and clean_label_of(settings, label) is not None


def named_project(run_id: str, link, parent, project_of, is_loop, renamed, path: tuple = ()) -> str | None:
    """The project label a run is named by: `project_of(run_id)`; for a run with link "loop" whose parent is a loop run
    (`is_loop(parent)`), the loop's `project_of(parent)` instead, unless `renamed(own)` (the user named its own project).
    `link` and `parent`: the run's row's (the tracker's resolved family edge, the same on both sides).
    5.2 D8x (R-O-3): a subagent of such a session, at any depth (`path`: its row's grader_path), is named as that session
    is: the nearest user rename on the way up wins (its own first, then its parent's, ... the session's), else the
    loop's project. A subagent whose path does not end at a loop run is named by its own project, as before."""
    own = project_of(run_id)
    if link == "subagent" and path:
        return _grader_sub_named(own, path, project_of, is_loop, renamed)
    if link != "loop" or not isinstance(parent, str) or parent == run_id or renamed(own) or not is_loop(parent):
        return own
    return project_of(parent)


def _grader_sub_named(own, path: tuple, project_of, is_loop, renamed) -> str | None:
    """D8x: named_project for a subagent with a grader path (parent, ..., the loop's session, the loop run)."""
    loop = path[-1]
    if len(path) < 2 or renamed(own) or not is_loop(loop):
        return own
    for node in path[:-1]:  # nearest first: a rename of a subagent or of the session itself passes down
        name = project_of(node)
        if renamed(name):
            return name
    return project_of(loop)
