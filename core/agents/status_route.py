"""Stage 5.1 C3: an agent checks on the board and on its launches (docs/briefs/s5-c3-agents-status.md, plan section 4).

    POST /ingest/status   principal INGEST (the same IngestPrincipal instance as /ingest/launch-request), pool "status"
    body   {"request_ids": [<request id>, ...], "list": true}   (both optional: at most MAX_IDS ids, each the uuid
           request_launch.py prints; "list" is exactly true or absent)
    answer {"ok", "store", "partial", "launcher", "counts": {...},
            "requests": [{"request_id", "state", "launch_status", "launches": [...]}]}
           with "list": the same, plus "agents": [{"label", "kind", "status", "minutes", "reason", "ref", "parent",
           "background", "eta", "work_ended_at", "work_label"}, ...] (5.2 BW: on a your_turn row, when the background
           work that held its turn back closed, a ts, and its label "tests" | "other", the page's own pair; both null
           when nothing held it back and on every other row; 5.2 BG: "background" is "tests" | "other" on an idle row with background work
           open, the page's own rule, pj.background_of; null on every other row; 5.2 ETA: + "eta", the estimate of an idle
           "tests" row, {"started": ts, "usual_s": s, "range_s": [low, high] | null, "runs": n} from eta.run_eta,
           the page's own function; null on every other row, and while the repo has too few finished test runs;
           5.2 FE: "background" and "eta" on ANY row whose run has open background work, waiting, working, your_turn
           and stuck rows too, by the page's own function family.open_work (an ended or failed run, a stale one: null);
           + "family", an idle session's helpers, {"helpers", "helpers_working", "tests_open", "next_due",
           "next_range", "over"} from family.family_of, the page's own function; null on every other row and on
           needs_you rows but a loop's decision;
           5.2 TP: the "eta" object gains "progress", the live counts of the run {"done", "total", "failed"} (whole
           numbers, done and failed at most total, total above 0) or null (eta.run_eta: no live progress file);
           5.2 CM: + "token" on each row, a short opaque keyed hash of the row's run (or request), status, reason and the
           moment that status began (core/agents/desk.row_token: never the run id); and beside "agents", "oldest" (the
           ref the desk's `--target oldest` resolves to, or null) and "capabilities" (the desk commands taken))

Who holds the ingest token: any same-user agent (an agent with limited tools included). So the answer is NUMBERS AND FIXED
LABELS ONLY, whatever the privacy level: no names, titles, paths, prompts, repos, models or session and run ids. The ONE
exception is wi-l's opt-in list: under "list", each agent row's `label` is the user's own project label (or "#" + 6 hex of
the salted project hash when the project has none), plus the subagent's type word, served to ANY ingest-token holder
WHATEVER THE PRIVACY LEVEL (the collector can't know the level: the app sends it per request). Nothing else changes: never a
title or auto title (even with the titles opt-in on), a path, folder name, repo, model, session or run id in a row; without
"list" the answer has no "agents" key (wi-n changed it only by the additive counts keys and the page's corrected numbers).
  * agents (wi-l; wi-n: the page's own rows): made by the writer at the same refresh as the counts, from the same
    judgement (collector_counts leaves them in the counts' dict, at most MAX_CANDIDATES, never per request). One row per
    run the Agents page shows (page_statuses): Running now's runs (a stale parent kept for its live child included, a
    loop's own sessions included as the loop's children) and the attention items (a failure off the board included);
    HR's hidden runs left out, as on the page. Status, by one rule: needs_you (an attention item; a loop whose promotion
    card waits, reason "decision") before stuck before your_turn before the board's pill (working, or idle; a loop's own
    session waiting inside the loop is "working": the page never lists it as needing you). The enterprise install
    (claude-code-3p, or a run whose parent chain reaches a run.info marked instance "enterprise", as api.view_kind judges
    it) is NEVER listed, though the counts include it, as the page's do; like the app, a Code-tab enterprise session
    shows as "claude" until its index entry is read. Row facts the tracker doesn't keep (kind, project, agent type, loop,
    client and enterprise marks) come from the run's first META_PAGE events in the collector's own store, read once per
    run (bounded per refresh) and kept only while the run is on the rows; a run not read yet has no row. Rows: needs_you
    (approvals and input, then launch requests and loop decisions, then failures), then your_turn, then stuck, then
    working, then idle; longest in status first; at most MAX_AGENT_ROWS (a cut keeps the NEWEST needs_you and your_turn
    rows, as the page's caps do, then shows them longest first). Each row has `ref` (its index in the list) and `parent`
    (the ref of its parent's row, the page tree's family edge, else null: the parent is not listed or the cap cut it; it
    may point FORWARD, since the rows keep their status order and no parent is pulled up). An open launch request is a needs_you row (kind "launch", reason "request", its template id as the label: a
    saved job's id is the user's job name). `reason` is null unless the status is needs_you ("stuck" is in its enum but
    unused: a stuck run's status says it). "agents" is null when the writer has no list (before its first refresh, or
    the list failed), so "nothing" and "not known" differ.
  * counts (wi-n: the page's own numbers, from the page's own functions): collector_counts() runs on the writer thread at
    each health-snapshot refresh (the tracker is the writer's) and leaves a small dict the handler reads. judge() takes
    the same relevant rows as api.live and api.attention, from the collector's own tracker (turns=False: its 80 MB
    budget), and judges them with the functions the page calls (hidden_runs, pj.live_board, pj.board_counts,
    pj.attention_rows, pj.cap_attention, your_turn.needs_you_lists). What the turns=False tracker lacks, StatusFacts
    keeps beside it, bounded: each loop's newest promotion card, and the B4 turn state of the HOT rows only (not stale,
    not ended; a waiting row's are kept through the wait), caught up from the store per run in seq order (at most
    TURN_EVENTS events per refresh) and then fed from the collector's own feed. `needs_you.total` is the badge (attention.count + the open launch requests: the
    attention items, the stuck runs, the loops' waiting cards as `decision`, the requests); `working`, `waiting`, `idle`
    are Running now's header (live.counts); `your_turn` is the Your turn list's length (never in the total, as on the
    badge). Counts are the same at every privacy level, so the level in force (which the collector can't know) doesn't
    matter.
  * requests: a request id is a capability the agent was handed by request_launch.py, not a claim. For each presented id:
    its state and the launches it became (its own launch, then the launches continuing it: next steps, fix rounds,
    resumes). An id the collector doesn't know is "unknown", the same answer whether it never existed or was wiped.

Where the request facts come from: the launcher's public snapshot() (its launches and its open requests) and the store's
own launcher events, each looked up by its fixed event id (review R2: never a window over a run that hook claims can
flood): launch.requested / launch.request_ended of the request, and launch.ended of its launch when the launcher no longer
lists it (second review M1). Only source "launcher", auth "internal", no claim, matching ids.

Bounds: a token bucket of its own (small, after the shared ingest bucket), a pool of one (channel.POOL_CAPS["status"]),
MAX_BODY, at most MAX_IDS ids and MAX_LAUNCHES launches per id, at most MAX_AGENT_ROWS agent rows (the answer stays under
MAX_ANSWER_BYTES: a test builds the worst case, rows included). Errors are the
launch-request route's fixed words; nothing from the body is echoed except the validated request ids.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
import weakref
from datetime import datetime, timezone
from typing import NamedTuple

from . import agents_settings, channel, schema

log = logging.getLogger("core.agents.status_route")

ROUTE = "/ingest/status"
MAX_BODY = 1024  # 8 ids of 36 characters fit in under 400 bytes
POOL = "status"
MAX_IDS = 8
MAX_LAUNCHES = 8  # per request: its own launch, then the newest continuations (the oldest are cut first)
MAX_ANSWER_BYTES = 56 * 1024  # 8 ids x 8 launches at their longest fit (a test builds the worst case). 5.2 FE: was
# 32 KiB, which 30 rows each with a full estimate (5.2 ETA + TL: eight recent runs) and a family summary pass (about
# 50 KiB at their longest); still under the tool's 64 KiB read (tools/agents_status.py MAX_ANSWER)
RATE_BURST = 10  # like script_report's buckets, small: an agent polling every 10 s never meets it
RATE_PER_S = 0.5
MAX_COUNT = 10 ** 6
REQUEST_TTL_S = 24 * 3600.0  # launcher.REQUEST_TTL_S (a test checks they match)
LAUNCHER_SOURCE = "launcher"  # launcher.SOURCE_KIND (a test checks they match)
STATES = ("open", "launched", "dismissed", "expired", "closed", "unknown")
# launch.request_ended reasons -> the state served. "closed": ended without a launch for another reason (refused at the
# approval, requests turned off, over the cap of open requests): no launch will ever come from it
END_STATES = {"approved": "launched", "dismissed": "dismissed", "expired": "expired", "refused_at_approval": "closed",
              "requests_off": "closed", "over_cap": "closed"}
# a launched request's own launch: "listed" (the launcher's snapshot has it), "ended" (only the store's launch.ended does),
# "unlisted" (no record either way: the launcher pruned it or is unavailable; a waiter keeps waiting); None: no launch
LAUNCH_RECORD = ("listed", "ended", "unlisted")
NEED_KINDS = ("approval", "input", "failed", "launch_request", "stuck", "decision")  # wi-n: + decision (additive)
LAUNCH_STATUSES = ("starting", "running", "stopping", "ended")
WORKING_STATUSES = frozenset({"starting", "working", "stopping"})  # api.STATUS_PILLS' "working" pill
FINDING_KEYS = ("high", "medium", "low")
# --- wi-l: the opt-in agent list ---
BODY_KEYS = frozenset({"request_ids", "list"})
MAX_AGENT_ROWS = 30
MAX_CANDIDATES = 4 * MAX_AGENT_ROWS  # kept per refresh (the per-answer step only adds the open requests and cuts to 30)
MAX_MINUTES = 7 * 24 * 60  # a week: longer is "a long time" on a panel
ROW_KINDS = ("claude", "gemini", "antigravity", "launch", "loop", "other")  # "gemini": no stored kind maps to it yet;
# wi-n: "other" (codex, other: the page shows them)
ROW_STATUSES = ("needs_you", "working", "idle", "stuck", "your_turn")  # wi-n: + your_turn
ROW_REASONS = ("approval", "input", "failure", "stuck", "request", "decision")
ROW_BACKGROUNDS = ("tests", "other")  # 5.2 BG: an idle row's `background` (null on every other row)
MAX_ETA_S = 7 * 24 * 3600  # 5.2 ETA: the longest duration a row's `eta` serves (a week, as MAX_MINUTES)
STATUS_RANK = {"needs_you": 0, "your_turn": 1, "stuck": 2, "working": 3, "idle": 4}
# 5.3 E2b item 8 (additive): a row status "done", the page's Finished fold (pj.finished_runs: a "done" label, or the
# user's Mark finished), ranked last, and counts.done; old readers drop a row whose status they don't know and read the
# counts they know (a test shows tools/agents_status.py from before parsing the answer)
ROW_STATUSES = ROW_STATUSES + ("done",)
STATUS_RANK = {**STATUS_RANK, "done": 5}
REASON_RANK = {"approval": 0, "input": 0, "request": 1, "decision": 1, "failure": 2}  # within needs_you (review R1)
MAX_ATTENTION_ITEMS = 500  # api.MAX_ATTENTION_ITEMS (a test checks they match)
# --- wi-n: the collector's status facts beside its tracker (StatusFacts) ---
TURN_PAGE = 500  # events per store read when a hot run's turn state is caught up
TURN_EVENTS = 8000  # events read per refresh at most (each read costs at least 1: a short run is one cheap read)
MAX_TURN_RUNS = 512  # hot runs with turn state at most (each a pj._TurnState: its lists are bounded at 32 entries)
MAX_LOOP_CARDS = 1000  # loops whose newest card is kept (the oldest go first)
CLIENT_SCRIPT_SOURCE = "script.client"  # api.CLIENT_SCRIPT_SOURCE (a test checks they match)
ATTENTION_REASONS = {"waiting_approval": "approval", "waiting_input": "input", "failed": "failure"}
KIND_WORD = {"claude-code": "claude", "antigravity": "antigravity"}  # script: "loop" or "launch"; any other kind: no row
NO_PROJECT = "no project"
META_PAGE = 64  # the first events of a run (run.started, run.launched, loop.started and the index's run.info come first)
META_READS = 256  # store reads per refresh at most (one indexed statement each)
META_INFO_PAGES = 4  # R-L-2: at most this many more pages searched once per long Claude Code run for a later mark
META_RESCAN_S = 60.0  # a run read without a project (or an agent kind) is read again after this, while it is on the rows
MAX_INHERIT = 8  # api.MAX_INHERIT (a test checks they match)
MAX_HOPS = 16  # api.view_kind's parent walk
CUSTOM_AGENT_TYPE = "custom"  # api.CUSTOM_AGENT_TYPE


class RateBucket:
    """RATE_BURST answers at once, then RATE_PER_S (hook_ingest.TokenBucket's rule, its own instance and numbers).
    Second review L2: ONE bucket for every holder of the ingest token. Any agent can spend it and make the others' status
    calls answer 429 for a while: the accepted shared-token denial-of-service class (like the shared ingest bucket and
    nonce cache). It limits only status calls, never the hooks or launch requests; the tool backs off on 429."""

    def __init__(self, burst: float = RATE_BURST, rate: float = RATE_PER_S, clock=time.monotonic):
        self.burst, self.rate, self.clock = float(burst), float(rate), clock
        self._tokens, self._at = float(burst), clock()
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            now = self.clock()
            self._tokens = min(self.burst, self._tokens + max(0.0, now - self._at) * self.rate)
            self._at = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False


# --- the body ---------------------------------------------------------------------------------------------------------------
def parse_ids(body) -> list[str] | None:
    """The presented request ids (validated, duplicates dropped, in order), or None for a body that is not understood."""
    if not isinstance(body, dict) or set(body) - {"request_ids"}:
        return None
    ids = body.get("request_ids", [])
    if not isinstance(ids, list) or len(ids) > MAX_IDS:
        return None
    out: list[str] = []
    for value in ids:
        if not isinstance(value, str) or not schema.UUID_RX.fullmatch(value):
            return None
        if value not in out:
            out.append(value)
    return out


def parse_body(body) -> tuple[list[str], bool] | None:
    """wi-l: (the request ids, whether the agent list was asked for), or None. `list` is exactly true or absent (false,
    1, "true" or null is a bad request); every other key is still refused, and the ids follow parse_ids' rules."""
    if not isinstance(body, dict) or set(body) - BODY_KEYS:
        return None
    if "list" in body and body["list"] is not True:
        return None
    ids = parse_ids({k: v for k, v in body.items() if k != "list"})
    return None if ids is None else (ids, "list" in body)


# --- the counts (the writer thread, from the collector's own tracker) ---------------------------------------------------------
def _n(value) -> int:
    return max(0, min(int(value), MAX_COUNT)) if type(value) is int else 0


# --- wi-n: what the collector keeps beside its tracker for the page's rules (bounded) ---------------------------------------
class _Turn:
    """One hot run's B4 turn state, folded from the run's events in seq order (the page's own fold, pj.feed_turn). `done`:
    caught up with the store (until then the run has no turn facts, never partial ones); after that, new events come from
    the collector's own feed (the writer stores, then feeds: a run's events are each folded once).
    Turn-facts parity: the store also rewrites rows in place, at the same seq. A reassignment moves an event to another
    run (its old run kept it, its new run never read it: seq below `after`), so the collector reports it (rewritten()):
    `dirty`: events moved since this state began reading; `redo`: the run's state being read again from seq 0 after
    that, while this one is still served (never a gap, never partial facts); it replaces this one once caught up. A5's
    "replaced" changes only a tool event's data and source, which after_append() folds in from the stored copy; a fill
    (run.started, usage) changes nothing feed_turn reads, so neither re-reads anything."""
    __slots__ = ("b4", "after", "done", "redo", "dirty")

    def __init__(self):
        from .projections import _TurnState
        self.b4, self.after, self.done = _TurnState(), 0, False
        self.redo, self.dirty = None, False


class StatusFacts:
    """wi-n: the facts the page reads and the collector's turns=False tracker (its RAM budget) does not keep. Both bounded:
      * cards: loop run id -> its newest promotion card (pj.feed_loop_card, the page's rule), at most MAX_LOOP_CARDS loops
        (the oldest go first). Fed from every stored event, so a rebuild (which makes a new StatusFacts) feeds it again;
      * turns: run id -> _Turn for the HOT rows only (not stale, not ended: the rows the stuck rules and Your
        turn can read), at most MAX_TURN_RUNS; a run that leaves the hot rows is dropped (read again if it comes back).
    Tied to one tracker (`tracker`, a weakref): a new tracker (a rebuild or a wipe: events may have moved between runs)
    starts the turns again."""

    def __init__(self):
        self.cards: dict = {}
        self.turns: dict[str, _Turn] = {}
        self.tracker = None

    def moved(self) -> None:
        """Turn-facts parity: events moved between runs. Every kept run is read again (a re-read under way may have read
        the rows before the move: one more follows it)."""
        for turn in self.turns.values():
            turn.dirty = True
            if turn.redo is not None:
                turn.redo.dirty = True

    def replaced(self, stored) -> None:
        """Turn-facts parity: the store's copy of a tool event it replaced in place (A5: the file's copy over the hook's,
        same run, ts and type, its own data: a denial the hook called a failure, the tool's name). Folded again with the
        page's rule (pj.feed_turn takes the newest copy of a tool_use_id) when the run's served state still holds that
        id, so a copy already trimmed out of the bounded lists is never added back."""
        from . import projections as pj
        source = stored.get("source") if isinstance(stored, dict) else None
        data = stored.get("data") if isinstance(stored, dict) else None
        if not isinstance(source, dict) or source.get("claim", "live") != "live" or not isinstance(data, dict):
            return
        turn = self.turns.get(stored.get("run_id"))
        if turn is None or not turn.done:
            return  # (not served yet: its catch-up reads the stored copy)
        use = data.get("tool_use_id")
        held = use in turn.b4.tools if stored.get("type") == "tool.started" else \
            any(r[1] == use for r in turn.b4.results)
        if held:
            pj.feed_turn(turn.b4, stored)

    def watch(self, events):
        """Feed the cards from `events` as they pass (the rebuild's one pass over the store)."""
        for event in events:
            self.observe(event)
            yield event

    def observe(self, event) -> None:
        """One stored event the tracker was fed: a loop card, or a hot run's turn event. What the tracker skips first (a
        hook claim that is not live, IGNORED_TYPES) is skipped here too."""
        from . import projections as pj
        source = event.get("source") if isinstance(event, dict) else None
        if not isinstance(source, dict) or source.get("claim", "live") != "live":
            return
        etype, data = event.get("type"), event.get("data")
        if etype == "loop.card":
            if isinstance(event.get("run_id"), str) and isinstance(data, dict):
                if event["run_id"] in self.cards:  # (review L5: the newest-updated loop goes last, so the cap drops
                    self.cards[event["run_id"]] = self.cards.pop(event["run_id"])  # the longest-quiet first)
                pj.feed_loop_card(self.cards, event["run_id"], data, source)
                while len(self.cards) > MAX_LOOP_CARDS:
                    self.cards.pop(next(iter(self.cards)))
            return
        if etype in pj.IGNORED_TYPES:
            return
        turn = self.turns.get(event.get("run_id"))
        if turn is not None and turn.done:
            pj.feed_turn(turn.b4, event)


def facts_of(collector) -> StatusFacts:
    facts = getattr(collector, "status_facts", None)
    if not isinstance(facts, StatusFacts):
        facts = collector.status_facts = StatusFacts()
    tracker = getattr(collector, "tracker", None)
    if facts.tracker is None or facts.tracker() is not tracker:
        facts.turns.clear()
        facts.tracker = weakref.ref(tracker) if tracker is not None else None
    return facts


def observe(collector, events) -> None:
    """Called by the collector right after it fed `events` (exactly what the store took) to its tracker. Never raises."""
    try:
        facts = facts_of(collector)
        for event in events:
            facts.observe(event)
    except Exception as error:  # noqa: BLE001 - storing must never fail for the status facts
        log.warning("status facts error %s", type(error).__name__)


TOOL_TYPES = ("tool.started", "tool.ended")
HOOK_AUTH = "hook-token:claude"  # hook_ingest.AUTH (a test checks they match): the only copy A5 replaces


def after_append(collector, events: list, fed: list, result) -> None:
    """Called by the collector after each append, beside observe(): `events` the batch, `fed` what it fed (as_stored),
    `result` the store's AppendResult. A reassignment re-reads the kept runs' turn state (StatusFacts.moved); when the
    store rewrote rows in place (`filled` counts fills and A5 replacements: one cheap check, most batches have none), each
    file copy of a tool event that was not fed is looked up by its id, and its stored copy is folded in for a served run
    (StatusFacts.replaced). Never raises."""
    try:
        facts = facts_of(collector)
        if getattr(result, "reassigned", 0):
            facts.moved()
        if not getattr(result, "filled", 0) or not facts.turns:
            return
        store = collector.store
        fed_ids = {id(e) for e in fed}
        for event in events:
            if id(event) in fed_ids or event.get("type") not in TOOL_TYPES \
                    or (event.get("source") or {}).get("auth") == HOOK_AUTH:
                continue
            turn = facts.turns.get(event.get("run_id"))
            if turn is None or not turn.done:
                continue
            stored = store.event_by_id(event["event_id"])
            if isinstance(stored, dict) and stored.get("run_id") == event.get("run_id"):
                facts.replaced(stored)
    except Exception as error:  # noqa: BLE001 - storing must never fail for the status facts
        log.warning("status facts error %s", type(error).__name__)


def hot(row) -> bool:
    """A row the stuck rules or Your turn can read turn facts of: not stale, not ended. A waiting row's facts are not
    read now, but are kept (review M1: a session waits at almost every approval; dropping them would read its whole
    history again each time it works on)."""
    return not row.stale and row.status != "ended"


def _scripted(state) -> bool:
    """Review R-N-8: a script run's (and a client's script run's) turn facts are never read: no script run is stuck (b9b
    S2) and a script reports no turns, so the catch-up leaves them out."""
    return state is not None and (getattr(state, "kind", None) == schema.AGENT_KIND_SCRIPT
                                  or bool(getattr(state, "client_script", False)))


def _catch_up(store, run_id: str, turn: _Turn, budget: list) -> bool:
    """Fold the run's stored events after `turn.after` into `turn`, in seq order, while budget[0] lasts (each read costs
    at least 1); `turn.done` once a short page shows the store's end. False on an error (review R-N-4: one bad read or
    row costs that run's facts, not the counts; the caller drops them, read again from the start next refresh)."""
    from . import projections as pj
    try:
        while not turn.done and budget[0] > 0 and store is not None:
            limit = min(TURN_PAGE, budget[0])
            page = store.events(turn.after, limit, run_id=run_id)
            budget[0] -= max(1, len(page))
            for seq, event in page:
                source = event.get("source") if isinstance(event.get("source"), dict) else {}
                if source.get("claim", "live") == "live" and event.get("type") not in pj.IGNORED_TYPES:
                    pj.feed_turn(turn.b4, event)
                turn.after = seq
            turn.done = len(page) < limit
    except Exception as error:  # noqa: BLE001
        log.warning("status turn catch-up error %s", type(error).__name__)
        return False
    return True


def with_turns(collector, rows: dict) -> dict:
    """The rows with the page's turn facts on the hot ones (pj.turn_facts over the run's whole history, folded as the
    page folds it), the rest with none. Catching a run up reads the store, at most TURN_EVENTS events (in pages of TURN_PAGE) per
    refresh (working runs first, then the newest); a run not caught up yet has no facts (never partial ones).
    Turn-facts parity: after a reassignment (StatusFacts.moved) every kept run is read again from seq 0 with what the
    budget leaves after the first catch-ups, its old facts served until the new ones are caught up."""
    import dataclasses
    from . import projections as pj
    facts = facts_of(collector)
    store = getattr(collector, "store", None)
    states = getattr(getattr(collector, "tracker", None), "_runs", None) or {}
    wanted = sorted((r for r, row in rows.items() if hot(row) and not _scripted(states.get(r))),
                    key=lambda r: (rows[r].status not in WORKING_STATUSES, -pj._parse_ts(rows[r].last_active)
                                   if rows[r].last_active else 0.0, r))[:MAX_TURN_RUNS]
    facts.turns = {r: facts.turns[r] if r in facts.turns else _Turn() for r in wanted}
    budget = [TURN_EVENTS]
    for run_id in wanted:  # first the runs with no facts yet
        turn = facts.turns[run_id]
        if not turn.done and not _catch_up(store, run_id, turn, budget):
            facts.turns.pop(run_id, None)
    for run_id in wanted:  # then, with what is left, the runs read again after a rewrite (their old facts served meanwhile)
        turn = facts.turns.get(run_id)
        if turn is None or not turn.done:
            continue
        if turn.dirty and turn.redo is None:
            turn.redo = _Turn()  # (a fresh state, not marked: it begins reading after the rewrite)
        if turn.redo is not None:
            if not _catch_up(store, run_id, turn.redo, budget):
                facts.turns.pop(run_id, None)
            elif turn.redo.done:
                facts.turns[run_id] = turn.redo  # (its own dirty mark, a rewrite during the re-read, carries on)
    out = {}
    for run_id, row in rows.items():
        turn = facts.turns.get(run_id)
        out[run_id] = dataclasses.replace(row, turn=pj.turn_facts(turn.b4, row.transitions)
                                          if turn is not None and turn.done else None)
    return out


class Board(NamedTuple):
    """One judgement of the rows with the Agents page's own rules (wi-n), shared by the counts and the agent list."""
    visible: dict  # the relevant rows without HR's hidden runs (api.live's and api.attention's rows)
    counted: dict  # pj.attention_rows(visible): without a loop's own sessions and a client's script runs
    board: list  # pj.live_board(visible): the page's Running now
    attention: list  # the attention items (pj.cap_attention of pj.needs_attention(counted)), oldest first
    stuck: list  # your_turn.needs_you_lists: the stuck runs (never a script run)
    turns: list  # and Your turn (never a stuck run)
    cards: dict  # loop run id -> its newest card (StatusFacts.cards)


def judge(rows: dict, marks, activity: dict, now: datetime, *, client=lambda _r: False, kinds=None, seen=None,
          side_sessions: bool = False, cards=None, finished=(), quiet_state=None) -> Board:
    """api.live's and api.attention's judgement of the same rows, from the same functions: the user's Mark finished and
    Seen marks applied (5.3 E2b: pj.apply_marks), HR's hidden runs off, then the board, the attention items, the stuck runs
    and Your turn, and (5.3 E2b item 6) the snoozed rows in force taken off the attention items, the stuck runs and Your
    turn by the attention answer's own split (quiet.split). `client(run_id)`: a client's script run; `kinds`: run id ->
    stored agent kind; `seen`, `side_sessions`, `finished` (the Mark finished marks), `quiet_state` (the snoozes): the
    user's settings."""
    from . import alerts
    from . import hidden_runs
    from . import projections as pj
    from . import quiet
    from . import your_turn
    rows = pj.apply_marks(rows, finished, seen)
    visible = hidden_runs.visible(rows, hidden_runs.hidden_ids(rows, marks, activity))
    counted = pj.attention_rows(visible, client)
    attention = pj.cap_attention(pj.needs_attention(counted, now), lambda i: i["reason"],
                                 lambda i: (i["since"], i["run_id"]), MAX_ATTENTION_ITEMS)
    stuck_found, turns = your_turn.needs_you_lists(counted, now, kinds or {}, seen or {}, side_sessions)
    if quiet_state is not None and quiet_state.snoozes:  # 5.3 E2b item 6: the same entries api.quiet_split reads
        entries = [*((i["run_id"], i["since"], "needs") for i in attention),
                   *((s.run_id, s.since, "needs") for s in stuck_found), *((t.run_id, t.ended_at, "turn") for t in turns),
                   *((a.run_id, a.raised_at, None) for a in alerts.open_alerts(counted, now))]
        held = quiet.split(quiet_state, entries, now)[0]
        attention = [i for i in attention if i["run_id"] not in held]
        stuck_found = [s for s in stuck_found if s.run_id not in held]
        turns = [t for t in turns if t.run_id not in held]
    return Board(visible, counted, pj.live_board(visible), attention, stuck_found, turns, dict(cards or {}))


def tracker_counts(rows: dict, marks, activity: dict, now: datetime, board: Board | None = None) -> dict:
    """The page's numbers from one judgement: the attention items by reason, the stuck runs' ids (the route drops the
    launcher's script runs too), the loops with a card waiting (`decision`), Your turn, and Running now by pill."""
    from . import projections as pj
    board = board or judge(rows, marks, activity, now)
    reasons = [item["reason"] for item in board.attention]
    pills = pj.board_counts(board.board, board.visible)
    return {"approval": _n(reasons.count("waiting_approval")), "input": _n(reasons.count("waiting_input")),
            "failed": _n(reasons.count("failed")), "stuck_ids": frozenset(s.run_id for s in board.stuck),
            "decision": _n(pj.cards_waiting(board.cards)), "your_turn": _n(len(board.turns)),
            "working": _n(pills.get("working")), "waiting": _n(pills.get("waiting")), "idle": _n(pills.get("idle")),
            "done": _n(len(pj.finished_runs(board.visible)))}  # 5.3 E2b item 8: the Finished fold's count


def _meta_first(rows: dict, now: datetime) -> list:
    """The runs whose kind and client mark the judgement reads (a run that may wait, fail, be stuck or be listed: not
    stale, or waiting, or failed within the attention window; a stale ancestor kept on the board is read when it is
    listed). R-L-5: the read budget goes to the runs that may need the user first, then the working ones, then the rest."""
    from . import projections as pj

    def wanted(row) -> bool:
        if row.status == "ended":
            return row.outcome == "fail" and now.timestamp() - pj._parse_ts(row.since) <= pj.FAILED_WINDOW_S
        return not row.stale or row.status in pj.ATTENTION_STATUSES

    return sorted((r for r, row in rows.items() if wanted(row)),
                  key=lambda r: (0 if rows[r].status in pj.ATTENTION_STATUSES or rows[r].status == "ended"
                                 else 1 if rows[r].status in WORKING_STATUSES else 2, r))


def collector_counts(collector, rows: dict, now: datetime | None = None) -> dict | None:
    """Called by Collector._refresh_snapshot on the WRITER thread (the tracker is the writer's), on the rows it has just
    taken. Never raises: a failure leaves None (the route then answers partial, with zeros). wi-l: the agent list's
    candidates go in the same dict under "agents" (None when they could not be made: the counts are still served)."""
    get = done = None
    try:
        now = now or datetime.now(timezone.utc)
        settings = collector.settings
        get, done = _metas(collector, rows, time.monotonic())
        for run_id in _meta_first(rows, now):  # (the list's facts, read in R-L-5's order; the judgement needs none)
            try:
                get(run_id)
            except Exception as error:  # noqa: BLE001 - review R-N-4: a bad read costs the list, never the counts
                log.warning("status meta read error %s", type(error).__name__)
        # the page's kinds and client marks, from the tracker (never the read budget: a run not read yet still counts)
        states = collector.tracker._runs
        kinds = {r: states[r].kind for r in rows if r in states and states[r].kind is not None}
        board = judge(with_turns(collector, rows), settings.hidden_runs, collector.tracker._meaningful_activity(), now,
                      client=lambda r: r in states and states[r].client_script, kinds=kinds,
                      seen=settings.seen_map(), side_sessions=settings.side_sessions is True,
                      cards=facts_of(collector).cards,
                      finished=settings.finished_runs, quiet_state=settings.quiet)  # 5.3 E2b items 5-7
        counts = tracker_counts(rows, None, None, now, board)
    except Exception as error:  # noqa: BLE001 - the health snapshot must never fail for the status counts
        log.warning("status counts error %s", type(error).__name__)
        if done is not None:
            done()
        return None
    try:
        counts["agents"] = collector_agents(collector, rows, board, now, get)
    except Exception as error:  # noqa: BLE001 - nor the counts for the list
        log.warning("status list error %s", type(error).__name__)
        counts["agents"] = None
    finally:
        done()
    return counts


# --- wi-l: the agent list's candidates (the writer thread, at the counts' refresh) ---------------------------------------------
class RunMeta:
    """What a row needs that the tracker doesn't keep, from the run's first events in the store. Small and bounded."""
    __slots__ = ("kind", "project", "launch_project", "agent_type", "loop", "enterprise", "client", "parent", "read_at",
                 "more", "searched")

    def __init__(self, read_at: float):
        self.kind = self.project = self.launch_project = self.agent_type = self.parent = None
        self.loop = self.enterprise = self.client = self.searched = False
        self.more = 0  # the seq after which the run has more events than its first page (0: none)
        self.read_at = read_at


class MetaCache:
    """Run id -> RunMeta for the runs on the current rows only (pruned each refresh). Tied to one tracker: a rebuild (a
    new tracker, the A1 rule: events may have moved between runs) starts it empty."""

    def __init__(self, tracker):
        self.tracker = weakref.ref(tracker)
        self.items: dict[str, RunMeta] = {}


def agent_type_word(data) -> str | None:
    """api.agent_type_word, restated (no api import in the collector: a test checks they agree)."""
    sub = data.get("subagent_type")
    if isinstance(sub, str) and sub in schema.SUBAGENT_TYPES and sub != schema.OTHER:
        return sub
    kind = data.get("agent_type")
    if isinstance(kind, str) and kind in schema.BUILTIN_AGENT_TYPES:
        return kind
    return CUSTOM_AGENT_TYPE if isinstance(kind, str) and kind else None


def project_text(label, settings) -> str | None:
    """api._project_text, restated: a user label as written; a salted hash as the user's name for it, else "#" + its
    first 6 hex; anything else is no label (a test checks they agree)."""
    if not isinstance(label, str) or not schema.HASH_RX.fullmatch(label):
        return None
    if label.startswith("l:"):
        return label[2:]
    from . import projections as pj
    name = pj.clean_label_of(settings, label)  # (the label rule's one copy, R-O-7)
    if name is not None:
        return name
    return "#" + label[2:8]


def read_meta(store, run_id: str, at: float, old: RunMeta | None = None) -> RunMeta:
    """The run's facts from its first META_PAGE events (the collector's own store, the writer's connection). Hook claims
    the collector could not cross-check are skipped, as the tracker skips them. The enterprise mark is sticky."""
    from . import projections as pj
    meta = RunMeta(at)
    meta.enterprise = bool(old and old.enterprise)
    client = False
    page = store.events(0, META_PAGE, run_id=run_id)
    for _seq, event in page:
        source = event.get("source") if isinstance(event.get("source"), dict) else {}
        if source.get("claim", "live") != "live":
            continue
        if source.get("kind") == CLIENT_SCRIPT_SOURCE:  # (set by the collector's own route: a client can't forge it)
            client = True
        agent = event.get("agent") if isinstance(event.get("agent"), dict) else {}
        etype = event.get("type")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if meta.kind is None and isinstance(agent.get("kind"), str):
            meta.kind = agent["kind"]
        parent = event.get("parent_run_id")
        if meta.parent is None and etype != "run.info" and isinstance(parent, str) and parent != run_id:
            meta.parent = parent
        if etype == "run.started":
            if meta.project is None and data.get("project_label"):
                meta.project = data["project_label"]
            if meta.agent_type in (None, CUSTOM_AGENT_TYPE):
                meta.agent_type = agent_type_word(data) or meta.agent_type
        elif etype == "run.launched" and agents_settings.valid_project_hash(data.get("project")):
            meta.launch_project = data["project"]
        elif etype == "loop.started" and pj.launcher_made(source):
            meta.loop = True  # (wi-o review: the loop wiring's own envelope only)
        elif etype == "run.info" and data.get("instance") == "enterprise":
            meta.enterprise = True
    meta.client = client and meta.kind == schema.AGENT_KIND_SCRIPT  # api's client_script rule (second review R-L-4)
    meta.more = page[-1][0] if len(page) >= META_PAGE else 0  # the seq to page on from, when the run has more events
    meta.searched = bool(old and old.searched)
    return meta


def has_later_mark(store, run_id: str, after_seq: int, pages: int) -> tuple[bool, int]:
    """Second review R-L-2: (an enterprise run.info past the first page, the store reads it took). The store offers no
    type filter (store.py is not this step's), so this pages on through the run's own events, at most `pages` pages of
    META_PAGE, stopping at the mark or the run's end. Hook claims are skipped, as everywhere."""
    reads = 0
    while reads < pages and after_seq:
        page = store.events(after_seq, META_PAGE, run_id=run_id)
        reads += 1
        for _seq, event in page:
            source = event.get("source") if isinstance(event.get("source"), dict) else {}
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            if source.get("claim", "live") == "live" and event.get("type") == "run.info" \
                    and data.get("instance") == "enterprise":
                return True, reads
        after_seq = page[-1][0] if len(page) >= META_PAGE else 0
    return False, reads


def _metas(collector, rows: dict, at: float):
    """A lookup run id -> RunMeta (or None when unread), reading a run's facts on first sight, and again after
    META_RESCAN_S while it has no project or kind, at most META_READS reads per refresh. The tracker's latest run.info
    also marks a run enterprise (sticky). Entries for runs off the rows are dropped after the refresh (`done`)."""
    cache = getattr(collector, "status_meta", None)
    if not isinstance(cache, MetaCache) or cache.tracker() is not collector.tracker:
        cache = collector.status_meta = MetaCache(collector.tracker)
    store = getattr(collector, "store", None)
    states = collector.tracker._runs
    budget = [META_READS]
    touched: dict[str, RunMeta] = {}

    def get(run_id):
        if run_id in touched:
            return touched[run_id]
        meta = cache.items.get(run_id)
        due = meta is None or ((meta.project is None or meta.kind is None) and at - meta.read_at >= META_RESCAN_S)
        if due and store is not None and budget[0] > 0:
            budget[0] -= 1
            meta = read_meta(store, run_id, at, meta)
        if meta is not None:
            state = states.get(run_id)
            info = state.info[2] if state is not None else None
            if isinstance(info, dict) and isinstance(info.get("data"), dict) \
                    and info["data"].get("instance") == "enterprise":
                meta.enterprise = True
            # second review R-L-2: an unmarked Claude Code run with more than one page is searched once for a later
            # mark (an index entry past its first page, when the cache was lost and a newer entry lacks the mark);
            # until then it counts as unread (never listed by mistake). Only when the budget has room for the search.
            if needs_search(meta) and store is not None and budget[0] >= META_INFO_PAGES:
                found, reads = has_later_mark(store, run_id, meta.more, META_INFO_PAGES)
                budget[0] -= reads
                meta.enterprise, meta.searched = meta.enterprise or found, True
        touched[run_id] = meta
        return meta

    def done():
        cache.items = {k: v for k, v in touched.items() if v is not None}

    return get, done


def needs_search(meta: RunMeta) -> bool:
    """A Claude Code run (the kind an enterprise Code-tab session is stored as), not marked, with events past its first
    page, never searched for a later mark."""
    return meta.kind == "claude-code" and not meta.enterprise and bool(meta.more) and not meta.searched


def _parent(run_id: str, rows: dict, meta: RunMeta | None) -> str | None:
    row = rows.get(run_id)
    return (meta.parent if meta is not None else None) or (row.parent_run_id if row is not None else None)


def _enterprise(run_id: str, rows: dict, get) -> bool:
    """True when the run or any run up its parent chains (the envelope's and the resolved family's) is the enterprise
    install's, or when a run on that chain is still unread (left out until it is read: never listed by mistake)."""
    todo, seen = [run_id], set()
    while todo and len(seen) < 2 * MAX_HOPS:
        node = todo.pop()
        if node in seen:
            continue
        seen.add(node)
        meta = get(node)
        if meta is None:
            return True
        if meta.enterprise or meta.kind == schema.AGENT_KIND_3P:
            return True
        if needs_search(meta):  # (R-L-2: not searched yet: left out until it is)
            return True
        row = rows.get(node)
        todo += [p for p in (meta.parent, row.parent_run_id if row is not None else None) if isinstance(p, str)]
    return False


def _project(run_id: str, rows: dict, get) -> str | None:
    """api._project_of: the launch repo's project of the run or its nearest launched parent first, else the run's own
    project label, else its nearest parent's (MAX_INHERIT up)."""
    for attr in ("launch_project", "project"):
        node = run_id
        for _ in range(MAX_INHERIT):
            meta = get(node)
            if meta is None:
                break
            if getattr(meta, attr):
                return getattr(meta, attr)
            node = _parent(node, rows, meta)
            if node is None:
                break
    return None


def loop_run(meta: RunMeta | None) -> bool:
    """wi-o: a loop's own run (a script run that started a loop: row_kind's "loop"), as api._loop_run judges it."""
    return meta is not None and meta.kind == schema.AGENT_KIND_SCRIPT and meta.loop


def row_label(run_id: str, rows: dict, get, settings) -> str:
    """The row's label: the user's project label, or "#" + 6 hex, or NO_PROJECT; then a subagent's type word in
    brackets, as the Agents page names a subagent with no title. Never a title, whatever the titles opt-in says.
    wi-o: a loop's link-"loop" session is named by its loop's project (pj.named_project, the page's rule), unless the
    user renamed its own."""
    from . import projections as pj
    from . import redact
    row = rows.get(run_id)
    named = pj.named_project(run_id, row.link if row is not None else None, row.parent_run_id if row is not None else None,
                             lambda r: _project(r, rows, get), lambda r: loop_run(get(r)),
                             lambda label: pj.user_renamed(label, settings),
                             row.grader_path if row is not None else ())  # 5.2 D8x: a grader's subagent
    text = project_text(named, settings)
    text = text.strip() if text is not None else None  # (a stored "l:" label may carry edge spaces; the tool refuses them)
    if not text or redact.contains_secret(text):  # the toast's second line of defence (api.alert_view)
        text = NO_PROJECT
    meta = get(run_id)
    word = meta.agent_type if meta is not None and row is not None and row.link == "subagent" else None
    return f"{text} ({word})" if word else text


def row_kind(meta: RunMeta | None) -> str | None:
    """A Claude Code run "claude", an Antigravity run "antigravity", a script run "loop" (it started a loop) or "launch"
    (the launcher's checks and jobs, a client's script), any other kind the page shows (codex, other) "other" (wi-n);
    the enterprise install's kind, or a run not read yet, none."""
    if meta is None or not isinstance(meta.kind, str) or meta.kind == schema.AGENT_KIND_3P:
        return None
    if meta.kind == schema.AGENT_KIND_SCRIPT:
        return "loop" if meta.loop else "launch"
    return KIND_WORD.get(meta.kind, "other")


class Candidate(NamedTuple):
    """One agent row as the writer made it (its run id is the sort's last key, never served; `parent_id`: its parent's
    run id, the family edge the page's tree draws, for the served row's `parent` ref, never served either)."""
    run_id: str
    label: str
    kind: str
    status: str
    reason: str | None
    seconds: float
    parent_id: str | None = None
    background: str | None = None  # 5.2 BG: an idle row's open background work (pj.background_of), else None
    eta: dict | None = None  # 5.2 ETA: an idle tests row's estimate (eta.run_eta, the page's function), else None
    work: tuple = (None, None)  # 5.2 BW: a your_turn row's (work_ended_at, work_label), the page's YourTurn item's
    family: dict | None = None  # 5.2 FE: an idle session's helpers (family.family_of, the page's function), else None
    began: str | None = None  # 5.2 CM: when the row's status began (page_statuses), hashed into its token, never served
    edge: str | None = None  # 5.2 RP: the parent on either family edge (_parent: meta.parent or parent_run_id), never served
    project: str | None = None  # 5.2 RP: the run's project hash (_project), for the desk's reply rule, never served


def _order(status: str, reason: str | None, seconds: float, tie: str) -> tuple:
    """needs_you, your_turn, stuck, working, idle; within needs_you, the waits (approval, input) before the launch requests
    and the loops' decisions before the failures, as api._cap_attention keeps every wait before any failure (review R1: a
    flood of failures never pushes an approval out); longest in status first; then the (never served) id, so the order
    is stable."""
    return STATUS_RANK[status], REASON_RANK.get(reason, 0), -seconds, tie


def _keep(status: str, reason: str | None, seconds: float, tie: str) -> tuple:
    """Which rows survive a cut (second review R-L-1): the same groups as _order, but inside needs_you and your_turn the
    NEWEST first, as the page's caps keep the newest (an old wait never hides one that just came). Elsewhere the longest
    in status, as shown."""
    return STATUS_RANK[status], REASON_RANK.get(reason, 0), \
        seconds if status in ("needs_you", "your_turn") else -seconds, tie


def _cut(items, limit: int, facts) -> list:
    """At most `limit` items: the ones _keep keeps, then shown in _order (longest in status first)."""
    kept = sorted(items, key=lambda x: _keep(*facts(x)))[:limit]
    return sorted(kept, key=lambda x: _order(*facts(x)))


def page_statuses(board: Board, now: datetime) -> dict:
    """wi-n: run id -> (status, reason, seconds) for every run the Agents page shows (its board, stale ancestors kept for
    a live child included; the attention items, the failures off the board included), by ONE rule: needs you (an
    attention item; a loop whose promotion card waits: "decision") before stuck before your turn before the board's pill
    (a waiting pill off the attention list is a loop's own session waiting inside the loop: "working", the loop's work;
    a stale ancestor is "idle"). `seconds`: in that status (the item's wait, the stuck finding's, since the turn end, the
    row's status). 5.2 CM: + `began`, the source time that status began (the row's since, the turn end, the stuck
    finding's since, the wait's since; a loop's decision keeps its row's), which the desk's row token hashes."""
    from . import projections as pj
    out: dict = {}

    def walk(nodes):
        for n in nodes:
            row = board.visible[n["run_id"]]
            pill = "idle" if n["stale"] else pj.pill_of(row.status, row.outcome)
            out[n["run_id"]] = ("idle" if pill == "idle" else "working", None, row.seconds_in_status(now), row.since)
            walk(n["children"])

    for group in board.board:
        walk(group["runs"])
    for row in pj.finished_runs(board.visible):  # 5.3 E2b item 8: the Finished fold (never on the board above)
        out[row.run_id] = ("done", None, row.seconds_in_status(now), row.since)
    for item in board.turns:
        out[item.run_id] = ("your_turn", None, max(0.0, now.timestamp() - pj._parse_ts(item.ended_at)), item.ended_at)
    for item in board.stuck:
        out[item.run_id] = ("stuck", None, max(0.0, now.timestamp() - pj._parse_ts(item.since)), item.since)
    for run_id, (_card, _rank, status) in board.cards.items():
        if status == "pending" and run_id in out:
            out[run_id] = ("needs_you", "decision", out[run_id][2], out[run_id][3])
    for item in board.attention:
        out[item["run_id"]] = ("needs_you", ATTENTION_REASONS.get(item["reason"], "failure"), float(item["seconds"]),
                               item.get("since"))
    return out


def row_work(row, tracker, now: datetime) -> tuple:
    """5.2 BG + FE: a served row's open background work, (label, tests_since), by the page's own function
    (family.open_work: an idle row's pj.background_of, which gives nothing for a stale row such as an ancestor kept for
    its live child; and, 5.2 FE, a working or waiting row's too), so the page and this list agree. Whatever the row's
    served status (idle, working, needs_you, stuck, your_turn); an ended or failed run has none."""
    from . import family
    label, since = family.open_work(row, tracker, now)
    return (label, since) if label in ROW_BACKGROUNDS else (None, None)


def row_background(status: str, row, tracker=None, now: datetime | None = None) -> str | None:
    """5.2 BG: a served row's `background` (row_work's label; any served status may carry it since 5.2 FE, so `status`
    is only kept for the callers)."""
    return row_work(row, tracker, now or datetime.now(timezone.utc))[0]


def row_eta(background: str | None, row, tracker, now: datetime | None = None, work=None) -> dict | None:
    """5.2 ETA: a served row's `eta`: on a row served as "tests" only, by the page's own function (family.row_eta, which
    is eta.run_eta over the collector's own tracker: the same events, so the same history), so the page and this list
    agree."""
    from . import family
    if background != "tests" or row is None or tracker is None:
        return None
    return family.row_eta(row, tracker, now or datetime.now(timezone.utc), work)


def collector_agents(collector, rows: dict, board: Board, now: datetime, get=None) -> tuple:
    """The candidates, best first, at most MAX_CANDIDATES: one per run the page shows (page_statuses), with a known kind,
    not the enterprise install's. `get`: the counts' meta lookup (the same reads, at the same refresh)."""
    own = get is None
    if own:
        get, done = _metas(collector, rows, time.monotonic())
    from . import family
    out = []
    works = {t.run_id: (t.work_ended_at, t.work_label) for t in board.turns}  # 5.2 BW: the page's own items
    kids = family.children_of(board.visible)  # 5.2 FE: the family edges, once per refresh (the page's own walk)
    tracker = collector.tracker
    try:
        for run_id, (status, reason, seconds, began) in page_statuses(board, now).items():
            meta = get(run_id)
            kind = row_kind(meta)
            if kind is None or _enterprise(run_id, rows, get):
                continue
            row = board.visible.get(run_id)
            work = row_work(row, tracker, now)
            out.append(Candidate(run_id, row_label(run_id, rows, get, collector.settings), kind, status, reason,
                                 seconds, row.parent_run_id if row is not None else None,
                                 work[0], row_eta(work[0], row, tracker, now, work),
                                 works.get(run_id, (None, None)) if status == "your_turn" else (None, None),
                                 None if status == "needs_you" and reason != "decision" else family.family_of(
                                     run_id, board.visible, kids, tracker, now),  # (a loop's card: its run is idle)
                                 began if isinstance(began, str) else None,  # 5.2 CM: for the desk's row token
                                 _parent(run_id, rows, meta),  # 5.2 RP: both family edges (the page's own rule)
                                 _project(run_id, rows, get)))  # 5.2 RP: a loop repo's session gets no reply
    finally:
        if own:
            done()
    return tuple(_cut(out, MAX_CANDIDATES, lambda c: (c.status, c.reason, c.seconds, c.run_id)))


def _minutes(seconds) -> int:
    return max(0, min(int(seconds // 60), MAX_MINUTES)) if type(seconds) in (int, float) else 0


def ranked_rows(parts: dict | None, open_asks: list) -> list[tuple[str, dict]] | None:
    """(run id or request id, served row) in the served order (wi-n: the ids are for tests, never served). Each open launch
    request is a needs_you row; then the order and the cap; then each row's `ref` (its index) and `parent` (the ref of
    its parent's row, else null: the parent is not listed, or the cap cut it; it may point FORWARD, since the rows keep
    their status order and no parent is pulled up)."""
    found = parts.get("agents") if isinstance(parts, dict) else None
    if not isinstance(found, tuple) or not all(isinstance(c, Candidate) for c in found):
        return None
    ranked = [((c.status, c.reason, c.seconds, c.run_id), c.parent_id,
               {"label": c.label, "kind": c.kind, "status": c.status, "minutes": _minutes(c.seconds), "reason": c.reason},
               c.background if c.background in ROW_BACKGROUNDS else None) + (served_eta(c), served_work(c),
                                                                             served_family(c))
              for c in found]  # (5.2 ETA: + the served estimate; 5.2 BW: + the served work end; 5.2 FE: + the family)
    for ask in open_asks:
        template = ask.get("template_id")
        age = ask.get("age_s") if type(ask.get("age_s")) in (int, float) else 0.0
        ranked.append((("needs_you", "request", age, str(ask.get("request_id"))), None, {
            "label": template if isinstance(template, str) and schema.TEMPLATE_ID_RX.fullmatch(template) else "other",
            "kind": "launch", "status": "needs_you", "minutes": _minutes(age), "reason": "request"}))
    kept = _cut(ranked, MAX_AGENT_ROWS, lambda item: item[0])
    ref = {item[0][3]: i for i, item in enumerate(kept)}
    out = []
    for i, (key, parent_id, row, *served) in enumerate(kept):  # (an open request has no background)
        background = served[0] if served else None
        parent = ref.get(parent_id) if parent_id != key[3] else None
        out.append((key[3], {**row, "ref": i, "parent": parent, "background": background,
                             "eta": served[1] if len(served) > 1 else None,
                             **(served[2] if len(served) > 2 else {"work_ended_at": None, "work_label": None}),
                             "family": served[3] if len(served) > 3 else None}))
    return out


def served_work(c: Candidate) -> dict:
    """5.2 BW: a candidate's {work_ended_at, work_label} as served: on a your_turn row only, the page's own pair
    (your_turn.served_work, the page's own check, so a planted value is null on both sides), else both null."""
    from . import your_turn
    found = c.work if c.status == "your_turn" and isinstance(c.work, tuple) and len(c.work) == 2 else (None, None)
    return your_turn.served_work(*found)


def served_eta(c: Candidate) -> dict | None:
    """5.2 ETA: a candidate's `eta` as served: on a "tests" row only (5.2 FE: whatever its status), exactly eta.ETA_KEYS,
    a ts string and bounded whole seconds (a planted value is served as null, never patched)."""
    from . import eta
    found = c.eta  # (5.2 LH: the order check below is safe only because eta.run_eta builds it in order, in process;
    # the served answer crosses the channel with sorted keys, so its readers check the key SET, never the order)
    if c.background != "tests" or not isinstance(found, dict) or tuple(found) != eta.ETA_KEYS:
        return None
    started, usual, spread, runs, scope, recent, progress = (found[k] for k in eta.ETA_KEYS)
    whole = lambda v: type(v) is int and 0 <= v <= MAX_ETA_S  # noqa: E731
    if usual is None:  # planner fix (5.2 TP): a history-less estimate, served only for its live counts
        progress = served_progress(progress)
        if not isinstance(started, str) or not schema.TS_RX.fullmatch(started) or spread is not None or runs != 0 \
                or type(runs) is not int or scope not in (*eta.SCOPES, None) or recent != [] or progress is None:
            return None
        return {"started": started, "usual_s": None, "range_s": None, "runs": 0, "scope": scope, "recent": [],
                "progress": progress}
    if not isinstance(started, str) or not schema.TS_RX.fullmatch(started) or not whole(usual) \
            or type(runs) is not int or not eta.MIN_RUNS <= runs <= eta.LAST_RUNS:
        return None
    if spread is not None and not (isinstance(spread, list) and len(spread) == 2 and all(whole(v) for v in spread)
                                   and spread[0] <= usual <= spread[1]):
        return None
    # 5.2 TL: the scope (a fixed word) and the runs it rests on ([end ts, whole seconds], one per run counted)
    if scope not in eta.SCOPES or not isinstance(recent, list) or len(recent) != runs or not all(
            isinstance(r, list) and len(r) == 2 and isinstance(r[0], str) and schema.TS_RX.fullmatch(r[0])
            and whole(r[1]) for r in recent):
        return None
    progress = served_progress(progress)  # 5.2 TP: a malformed one is no progress (the estimate itself still serves)
    return {"started": started, "usual_s": usual, "range_s": None if spread is None else list(spread), "runs": runs,
            "scope": scope, "recent": [[r[0], r[1]] for r in recent], "progress": progress}


def served_progress(found) -> dict | None:
    """5.2 TP: an estimate's `progress` as served: exactly eta.PROGRESS_KEYS, whole numbers, total above 0 and at most
    eta.MAX_TESTS, done and failed at most total, run_s whole seconds within MAX_ETA_S, and `paced` a bool,
    true only past eta.paced's floor (false is also a stalled run's); anything else is null (numbers only, never
    patched)."""
    from . import eta
    if not isinstance(found, dict) or tuple(found) != eta.PROGRESS_KEYS:
        return None
    done, total, failed, run_s, pace = (found[k] for k in eta.PROGRESS_KEYS)
    count = lambda v: type(v) is int and 0 <= v <= eta.MAX_TESTS  # noqa: E731
    if not (count(done) and count(total) and count(failed)) or total == 0 or done > total or failed > total:
        return None
    if type(run_s) is not int or not 0 <= run_s <= MAX_ETA_S or type(pace) is not bool \
            or (pace and not eta.paced(done, total, run_s)):
        return None
    return {"done": done, "total": total, "failed": failed, "run_s": run_s, "paced": pace}


def served_family(c: Candidate) -> dict | None:
    """5.2 FE: a candidate's `family` as served: on a row that is not needs_you (a loop's pending decision is: its run
    is idle, and the page shows the line on its idle pill), exactly family.FAMILY_KEYS, bounded
    counts (1 to family.MAX_FAMILY_RUNS busy helpers; the working ones within it; the open test runs at most one more,
    the session's own), ts strings, the range's low end not after its high end and only beside a due time, a bool that
    is true only with test runs open and no due time (a planted value is served as null, never patched)."""
    from . import family
    found = c.family
    if (c.status == "needs_you" and c.reason != "decision") or not isinstance(found, dict) \
            or tuple(found) != family.FAMILY_KEYS:
        return None
    helpers, working, tests, due, spread, over = (found[k] for k in family.FAMILY_KEYS)
    count = lambda v, hi: type(v) is int and 0 <= v <= hi  # noqa: E731
    ts = lambda v: isinstance(v, str) and schema.TS_RX.fullmatch(v) is not None  # noqa: E731
    if not count(helpers, family.MAX_FAMILY_RUNS) or helpers < 1 or not count(working, helpers) \
            or not count(tests, helpers + 1) or type(over) is not bool:
        return None
    if due is not None and not ts(due):
        return None
    if spread is not None and not (isinstance(spread, list) and len(spread) == 2 and all(ts(v) for v in spread)
                                   and spread[0] <= spread[1] and due is not None):
        return None
    if over and (due is not None or tests == 0):
        return None
    return {"helpers": helpers, "helpers_working": working, "tests_open": tests, "next_due": due,
            "next_range": None if spread is None else list(spread), "over": over}


def agent_rows(parts: dict | None, open_asks: list) -> list[dict] | None:
    """The served rows (per answer, cheap: at most MAX_CANDIDATES plus the open requests). None (review R4: "could not be
    made", not "nothing") when the writer left no candidates (before its first refresh, or the list failed)."""
    ranked = ranked_rows(parts, open_asks)
    return None if ranked is None else [row for _id, row in ranked]


def _counts(needs: dict, pills: dict, your_turn: int, done: int = 0) -> dict:
    needs = {k: _n(needs.get(k)) for k in NEED_KINDS}
    return {"needs_you": {"total": _n(sum(needs.values())), **needs}, "working": _n(pills.get("working")),
            "stuck": needs["stuck"], "waiting": _n(pills.get("waiting")), "idle": _n(pills.get("idle")),
            "your_turn": _n(your_turn), "done": _n(done)}  # 5.3 E2b item 8: + done (additive)


def board_counts(parts: dict | None, open_requests: int, script_runs=frozenset()) -> dict:
    """The served counts, the Agents page's own numbers (wi-n): `needs_you.total` is the badge (attention.count + open
    launch requests: the attention items incl. failed, plus stuck, plus the loops' waiting cards (`decision`), plus the
    requests; HR's hidden runs left out); `working`, `waiting`, `idle` are Running now's header (live.counts); `your_turn`
    is the Your turn list's length (never in the total, as on the badge). The launcher's script runs (`script_runs`: their
    run ids, from its snapshot) are never stuck (defence in depth: the kinds already leave them out)."""
    parts = parts if isinstance(parts, dict) else {}
    needs = {k: parts.get(k) for k in ("approval", "input", "failed", "decision")}
    stuck_ids = parts.get("stuck_ids")
    needs["stuck"] = len(stuck_ids - frozenset(script_runs)) if isinstance(stuck_ids, frozenset) else 0
    needs["launch_request"] = _n(open_requests)
    return _counts(needs, parts, parts.get("your_turn"), parts.get("done"))


def app_counts(attention: dict, live: dict, open_requests: int) -> dict:
    """agents_status --app: the same counts from the app's own answers (api.attention: items by reason, stuck, Your turn
    and the waiting cards, hidden runs already left out; api.live: Running now; the launcher's open requests). The total
    is the badge exactly: attention.count (items + stuck + cards) + the open requests; Your turn is never in it."""
    attention = attention if isinstance(attention, dict) else {}
    live = live if isinstance(live, dict) else {}
    items = attention.get("items") if isinstance(attention.get("items"), list) else []
    reasons = [i.get("reason") for i in items if isinstance(i, dict)]
    stuck_n = len(attention.get("stuck")) if isinstance(attention.get("stuck"), list) else 0
    cards = attention.get("cards_waiting") if type(attention.get("cards_waiting")) is int else 0
    turns = len(attention.get("your_turn")) if isinstance(attention.get("your_turn"), list) else 0
    needs = {"approval": reasons.count("waiting_approval"), "input": reasons.count("waiting_input"),
             "failed": reasons.count("failed"), "launch_request": open_requests, "stuck": stuck_n, "decision": cards}
    count = attention.get("count") if type(attention.get("count")) is int else len(items) + stuck_n + _n(cards)
    out = _counts(needs, live.get("counts") if isinstance(live.get("counts"), dict) else {}, turns,
                  live.get("finished_total") if type(live.get("finished_total")) is int else 0)  # 5.3 E2b item 8
    out["needs_you"]["total"] = _n(_n(count) + _n(open_requests))
    return out


# --- one launch, numbers and fixed labels only --------------------------------------------------------------------------------
def _enum(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def _count(value, hi: int = 10 ** 6) -> int | None:
    return value if type(value) is int and 0 <= value <= hi else None


def _short(launch_id) -> str | None:
    if not isinstance(launch_id, str) or not schema.UUID_RX.fullmatch(launch_id):
        return None
    return launch_id.replace("-", "")[:8]


def _checks(commands) -> dict | None:
    if not isinstance(commands, list):
        return None
    checks = [c for c in commands[:16] if isinstance(c, dict) and c.get("check") is True]
    if not checks:
        return None
    passed = sum(1 for c in checks if c.get("exit_code") == 0 and c.get("timed_out") is not True
                 and c.get("skipped") is not True)
    return {"passed": passed, "total": len(checks)}


def launch_view(raw: dict, relation: str) -> dict | None:
    """A launch as this route serves it (and agents_status --app prints it): every field re-checked; an unreadable id
    drops the launch. No repo, model, path, branch, run or session id, ever."""
    short = _short(raw.get("launch_id"))
    if short is None:
        return None
    template = raw.get("template_id")
    findings = raw.get("findings")
    findings = {k: _count(findings.get(k), 999) or 0 for k in FINDING_KEYS} \
        if isinstance(findings, dict) and all(_count(findings.get(k), 999) is not None for k in FINDING_KEYS) else None
    elapsed = raw.get("elapsed_s")
    elapsed = round(float(elapsed), 1) if type(elapsed) in (int, float) and 0 <= elapsed <= 10 ** 7 else None
    kind = _enum(raw.get("kind"), schema.LAUNCH_KIND) or "agent"
    return {
        "launch": short, "relation": relation,
        "template_id": template if isinstance(template, str) and schema.TEMPLATE_ID_RX.fullmatch(template) else "other",
        "kind": kind,
        "step": raw.get("step") if isinstance(raw.get("step"), str) and schema.TEMPLATE_ID_RX.fullmatch(raw["step"])
        else None,
        "status": _enum(raw.get("status"), LAUNCH_STATUSES) or "unknown",  # (review R9: never "ended" by default)
        "outcome": _enum(raw.get("outcome"), schema.OUTCOME),
        "elapsed_s": elapsed,
        "fix_round": _count(raw.get("fix_round"), 100) or 0,
        "verdict": _enum(raw.get("verdict"), schema.VERDICT),
        "findings": findings,
        "fix_status": _enum(raw.get("fix_status"), schema.FIX_STATUS),
        "fixed": _count(raw.get("fixed"), 999),
        "skipped": _count(raw.get("skipped"), 999),
        "checks_passed": raw.get("checks_passed") if type(raw.get("checks_passed")) is bool else None,
        "checks": _checks(raw.get("commands")) if kind == "script" else None,
    }


def line_of(launches: list, root: str) -> list[dict]:
    """The request's own launch, then every launch continuing it (its parent_launch or resumed_from_launch is in the line),
    oldest first, at most MAX_LAUNCHES (the newest continuations are kept). `launches`: the launcher's snapshot items."""
    by_id = {x["launch_id"]: x for x in launches if isinstance(x, dict) and isinstance(x.get("launch_id"), str)}
    if root not in by_id:
        return []
    line, members = [by_id[root]], {root}
    changed = True
    while changed:  # the snapshot is at most launcher.MAX_SERVED items: a fixpoint is cheap
        changed = False
        for item in sorted(by_id.values(), key=lambda x: str(x.get("started_at") or "")):
            if item["launch_id"] in members:
                continue
            if item.get("parent_launch") in members or item.get("resumed_from_launch") in members:
                members.add(item["launch_id"])
                line.append(item)
                changed = True
    rest = sorted(line[1:], key=lambda x: str(x.get("started_at") or ""))
    out = [launch_view(line[0], "requested")] + [launch_view(x, "continues") for x in rest[-(MAX_LAUNCHES - 1):]]
    return [x for x in out if x is not None]


# --- the store's launcher events, by their fixed ids --------------------------------------------------------------------------
def _ts_epoch(value) -> float | None:
    from .projections import _parse_ts
    try:
        return _parse_ts(value) if isinstance(value, str) else None
    except (TypeError, ValueError):
        return None


def _launcher_event(reader, kind: str, etype: str, native: str, key: str, value: str) -> dict | None:
    """The launcher's own event of that id, or None: source launcher, auth internal, no claim, data[key] == value."""
    event = reader.event_by_id(schema.make_event_id(kind, etype, native))
    source = event.get("source") if isinstance(event, dict) else None
    data = event.get("data") if isinstance(event, dict) else None
    if not isinstance(source, dict) or not isinstance(data, dict) or source.get("kind") != LAUNCHER_SOURCE \
            or source.get("auth") != "internal" or "claim" in source or data.get(key) != value \
            or event.get("type") != etype:
        return None
    return event


def request_history(reader, request_id: str) -> tuple[dict | None, dict | None]:
    """({ts} of launch.requested or None, the end's data or None), each looked up by its event id (review R2)."""
    if reader is None:
        return None, None
    from .launcher import AGENT_KIND  # second review L3: the kind the launcher writes them with
    asked = _launcher_event(reader, AGENT_KIND, "launch.requested", f"request:{request_id}", "request_id", request_id)
    ended = _launcher_event(reader, AGENT_KIND, "launch.request_ended", f"request:{request_id}:ended", "request_id",
                            request_id)
    return ({"ts": asked.get("ts")} if asked else None), (ended["data"] if ended else None)


def launch_end(reader, launch_id: str) -> dict | None:
    """Second review M1: the launch's own launch.ended (an agent launch's kind, or a script launch's), or None."""
    if reader is None:
        return None
    from .launcher import AGENT_KIND
    for kind in (AGENT_KIND, schema.AGENT_KIND_SCRIPT):
        event = _launcher_event(reader, kind, "launch.ended", f"launch:{launch_id}:ended", "launch_id", launch_id)
        if event is not None:
            return event["data"]
    return None


# --- the service ----------------------------------------------------------------------------------------------------------------
class StatusService:
    """Builds the answer from the collector's counts (left by the writer), the launcher's snapshot and the store."""

    def __init__(self, *, store_path, launcher, counts=lambda: None, wall=time.time, reader_factory=None, salt=None,
                 quiet_state=None):
        self.store_path = store_path
        self.launcher, self.counts = launcher, counts
        self.wall = wall
        self.reader_factory = reader_factory or self._default_reader
        # 5.2 CM: the row tokens' salt (the collector's desk state's, so the desk's command route hashes the same rows
        # the same way) and the snoozes in force (`oldest` skips them); both read per answer
        own_salt = None if salt is not None else secrets.token_bytes(32)
        self.salt = salt or (lambda: own_salt)
        self.quiet_state = quiet_state or (lambda: None)

    def _default_reader(self):
        from .store import StoreReader
        return StoreReader.open(self.store_path) if self.store_path is not None else None

    def answer(self, ids: list[str], listing: bool = False) -> dict:
        launcher = self.launcher()
        snap = launcher.snapshot() if launcher is not None else {}
        snap = snap if isinstance(snap, dict) else {}
        open_asks = [a for a in snap.get("requests") or [] if isinstance(a, dict)]
        launches = [x for x in snap.get("launches") or [] if isinstance(x, dict)]
        scripts = frozenset(x.get("run_id") for x in launches if x.get("kind") == "script")
        parts = self.counts()
        reader = self.reader_factory() if ids else None
        try:
            out = {"ok": True, "store": "ok" if self.store_path is not None else "absent", "partial": parts is None,
                   "launcher": launcher is not None, "counts": board_counts(parts, len(open_asks), scripts),
                   "requests": [self._request(request_id, {a.get("request_id") for a in open_asks}, launches, reader)
                                for request_id in ids]}
        finally:
            if reader is not None:
                reader.close()
        if listing:  # wi-l: only when asked (without "list" the answer has no "agents" key)
            out.update(self._listed(parts, open_asks))
        return out

    def _listed(self, parts, open_asks: list) -> dict:
        """The list's keys: "agents" (each row with its desk `token`, 5.2 CM), "oldest" (the ref `--target oldest`
        resolves to, or null) and "capabilities" (the desk commands this collector takes). Only with "list"."""
        from . import desk, quiet
        ranked = ranked_rows(parts, open_asks)
        targets = desk.targets_of(ranked, parts, open_asks, self.salt())
        state = self.quiet_state()
        found = desk.oldest(targets, state if isinstance(state, quiet.QuietState) else quiet.EMPTY,
                            datetime.fromtimestamp(self.wall(), timezone.utc))
        return {"agents": None if targets is None else desk.served_rows(targets),
                "oldest": found.ref if found is not None else None, "capabilities": list(desk.CAPABILITIES)}

    def _request(self, request_id: str, open_ids: set, launches: list, reader) -> dict:
        requested, ended = request_history(reader, request_id)
        launch_id = None
        if request_id in open_ids:
            state = "open"
        elif ended is not None:
            state = END_STATES.get(ended.get("reason"), "closed")
            launch_id = ended.get("launch_id") if state == "launched" else None
        elif requested is not None:  # the end is on its way to the store (the writer stores launcher events between batches)
            made = _ts_epoch(requested.get("ts"))
            state = "expired" if made is not None and self.wall() - made >= REQUEST_TTL_S else "open"
        else:
            state = "unknown"
        line, record = [], None
        if isinstance(launch_id, str):
            line = line_of(launches, launch_id)
            if line:
                record = "listed"
            else:
                end = launch_end(reader, launch_id)
                record = "unlisted" if end is None else "ended"
                if end is not None:
                    line = [x for x in [launch_view({"launch_id": launch_id, "status": "ended",
                                                     "outcome": end.get("outcome")}, "requested")] if x is not None]
        return {"request_id": request_id, "state": state, "launch_status": record, "launches": line}


# --- the route --------------------------------------------------------------------------------------------------------------
def _desk_salt(collector) -> bytes:
    from . import desk  # (late: desk imports this module)
    return desk.salt_of(collector)


def status_route(collector, principal, hook, *, bucket: RateBucket | None = None,
                 service: StatusService | None = None) -> channel.Route:
    """POST /ingest/status on the shared IngestPrincipal (one nonce cache, one shared bucket), its own bucket and pool."""
    bucket = bucket or RateBucket()
    store = getattr(collector, "store", None)
    service = service or StatusService(store_path=getattr(store, "path", None),
                                       launcher=lambda: getattr(collector, "launcher", None),
                                       counts=lambda: getattr(collector, "status_counts", None),
                                       salt=lambda: _desk_salt(collector),  # 5.2 CM: the command route's salt
                                       quiet_state=lambda: getattr(getattr(collector, "settings", None), "quiet", None))
    collector.status_service = service

    def handler(request):
        body = request.json
        request.json = request.body = None  # the body goes no further than parse_ids
        if getattr(request, "rate_limited", False):
            hook.reject("rate_limited")
            return 429, {"error": "rate limited"}
        if collector.stop.is_set():
            return 503, {"error": "shutting down"}
        parsed = parse_body(body)
        if parsed is None:
            return 400, {"error": "bad request"}
        ids, listing = parsed
        if not bucket.take():
            hook.reject("rate_limited")
            return 429, {"error": "rate limited"}
        try:
            return 200, (service.answer(ids, listing=True) if listing else service.answer(ids))
        except Exception as error:  # noqa: BLE001 - a fixed answer, never a value or a trace
            log.warning("status error %s", type(error).__name__)
            return 503, {"error": "busy"}

    return channel.Route("POST", ROUTE, principal, handler, max_body=MAX_BODY, pool=POOL)
