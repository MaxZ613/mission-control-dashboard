"""Stage 4 B4: the "your turn" projection. Which sessions finished a turn that the user has not answered yet.

Pure: it reads the status rows the attention list and the alerts are derived from (projections.StatusTracker, whose B4
facts are RunStatus.turn), plus the user's "seen" marks (agents_settings), and keeps no state of its own. Everything is a
function of source timestamps, never of when this code runs, so a restart, a reconnect or a rebuild derives the same list.

A top-level run is "your turn" when its latest turn ENDED (a transcript turn.ended, or an observed idle right after a
working-like status: the hook's Stop, the registry going idle, Antigravity's DB going idle) and the user has not
prompted since:
  * with the hooks (B4's UserPromptSubmit), a prompt is turn.prompted. Only the user's own prompt (source `user`, or no
    source) clears the turn; a machine-driven one (`sdk`, `system`, the wake-ups, `other`) does not clear it: the run
    stays listed until that machine turn starts working (then it is off the list: a working session is not "finished",
    review R2), and when that machine turn ends the newer end is the one listed;
  * without them (an install from before B4, a CLI with hooks off, Antigravity), or when no prompt event followed the end
    (a prompt claim held by the 5 s rule, a hook that failed), the run's next activity after the end clears it (the
    transcript fallback B0 measured).
Left out: script-driven runs (B4 defaults, user 2026-11-18: a run with an `sdk` prompt and no prompt from the user at all,
whatever other machine prompts it had, is a script waiting on itself, not the user being needed; a run whose machine
prompts are only other sources, e.g. a wake-up the user's own /loop set, is still listed, and so is a desktop session),
headless runs (wi-n item 3: an sdk-* entrypoint, no desktop id and no live prompt: a `claude -p` such as a loop's grader),
subagents (never on their own), stale runs (no activity for longer than A3b's STALE_IDLE_S), ended runs, runs
waiting for approval or input (those are on the attention list already), runs whose latest end is marked seen (a mark
names the end it was made at, so the run comes back at its NEXT turn end), runs the user opened at or after that end
(5.2: the desktop app's lastFocusedAt, RunStatus.last_focused, counts as a seen mark at that time; the app records only a
switch into the chat, so a turn that ends while the user is already on it stays listed until they switch away and back,
press Seen or reply), and (CS, stage 5.1) side sessions whose parent
session is live, unless the user turned on "Show side sessions in Your turn" (quiet_side_session; 5.2 SY keeps that rule
as the whole child-session rule: a side session whose starter has ended, gone stale or was not woken is still listed,
since nobody else relays its result), and (5.2 SY) a run whose turn label is "done". Unverified hook claims never reach the
tracker (A5), so a forged prompt can only clear what a real one would, and the registry or the transcript corrects it.
A label is a claim any agent holding the ingest token can post for any session id, so (5.2 FX2, D9 S-M1) "done" and
"continuing" apply only when the session's own transcript shows its label call (projections.LABEL_NEEDS_OWN_CALL): a
forged one leaves the finished turn listed, with its alert.

Antigravity runs are labelled approximate: their turn end is the DB's idle status after a running step, and their
"prompt" is the next step (the adapter keeps no user-input times; see docs/briefs/s4-b4-report.md, Deviations).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime

from . import projections as pj

APPROXIMATE_KINDS = frozenset({"antigravity"})  # stored agent kinds whose turn end is an approximation
WORKING_LIKE = frozenset({"starting", "working", "stopping"})  # an observation of these after an end: a new turn began
EXCLUDED_STATUSES = frozenset({"ended", *pj.ATTENTION_STATUSES})
MAX_ITEMS = 500  # like the attention list's bound
FOCUS_SKEW_S = 60.0  # 5.2: a focus time more than this past now is ignored (the tracker keeps the newest one for good)
# 5.3 E2b item 1 (the user, 2026-12-04: chimes overnight while nothing waited on them): a helper finishing is not the
# user's turn while the session it reports to still works. Two holds, both in your_turn() (so the list, its alerts and
# the status answer's Your turn all follow):
#   * the parent side: a turn that ended with the "continuing" label (the session said it carries on by itself) whose
#     background work (a background agent, command, wake-up or monitor, its own or a subagent's) closed after the turn
#     end is held back for HELPER_WAKE_S after that close: the completion wakes the session (a task notification starts
#     its next turn), and that new turn, not the old end, decides. Also held: a turn whose wake (a machine prompt after
#     the end) was read before its work (that prompt ends the label, so the label alone would drop the hold). A session that is not woken by then is listed (its
#     alert keys on the same turn end, so nothing is raised twice). Any other label, or none, is listed at the close as
#     in 5.2 BW (no delay where the session did not say it would carry on);
#   * the helper side: a side session that wakes its parent is held while that parent is busy (parent_busy), not only
#     when the parent was live at its turn end, unless the user turned on "Show side sessions in Your turn". One started
#     without waking its parent is listed as before (CS fix round M1: its report only reaches the parent later).
HELPER_WAKE_S = 120.0


@dataclass(frozen=True)
class YourTurn:
    run_id: str
    ended_at: str  # the source ts of the turn end that is listed (stable: the alert id and the seen mark use it)
    approximate: bool
    # 5.2 BW: when the background work that held this turn back closed (the newest close among the items of the run
    # and of its subagents that were still open after the turn end), else None; and that item's label ("tests" wins a
    # tie). Times and a fixed label only. The alert and the seen mark keep keying on ended_at
    work_ended_at: str | None = None
    work_label: str | None = None


def script_driven(row: pj.RunStatus, facts: pj.TurnFacts) -> bool:
    """B4 defaults: every prompt the run had came from a script (an `sdk` one, and none from the user). A run with no
    prompt events at all (no hooks, the fallback) is not script-driven, and neither is a desktop session (it has a
    desktop id): the Claude app is an SDK host (B0) and the user types there, so its prompts must never hide it."""
    return bool(facts.script_prompt) and not facts.user_prompt and not row.desktop_id


def headless(row: pj.RunStatus, facts: pj.TurnFacts) -> bool:
    """wi-n item 3 (planner, 2026-11-24): a non-interactive `claude -p` or SDK run, such as a loop's grader call whose hooks
    arrive as claims that are not live (C9) and so never reach the tracker. All three hold: its own transcript or registry
    named an sdk-* entrypoint (b9b S4: no ingest can claim one), it has no desktop id (defence in depth: the Claude app
    is an SDK host and the user types there), and no live UserPromptSubmit reached it (no prompt at all, from the user
    or a machine). Your turn only: it still needs you when it waits or fails, and it can still be stuck. A user's own
    interactive SDK app without hooks is left out too (accepted)."""
    return facts.sdk_entry and not row.desktop_id and not (facts.user_prompt or facts.machine_prompt)


def open_end(row: pj.RunStatus) -> str | None:
    """The source ts of the run's latest turn end if the user has not answered it, else None."""
    facts = row.turn
    if facts is None or not facts.turn_end or script_driven(row, facts) or headless(row, facts):
        return None
    end = facts.turn_end
    if facts.user_prompt > end:
        return None  # the user prompted after it
    last = row.transitions[-1] if row.transitions else None
    if facts.machine_prompt > end:  # a machine continued: the user's turn is not cleared, but (review R2) while that
        working = facts.work > facts.machine_prompt or (  # machine turn runs the session is not "finished"; its
            last is not None and last[0] > facts.machine_prompt and last[1] in WORKING_LIKE)  # own end lists it again
        return None if working else end
    if facts.work > end:
        return None  # no prompt event, but the run worked again: the fallback (a turn.ended is no work: fix round L1, the
        # other source's end of the same turn, seconds after the one that is kept)
    if last is not None and last[0] > end and last[1] in WORKING_LIKE:
        return None  # the registry (or a hook) saw it working again
    return end


SIDE_SESSION_LINK = "side-session"  # RunStatus.link of a session another session started (the tree's side_session edge)


def parent_live(row: pj.RunStatus, rows: Mapping[str, pj.RunStatus], at: str) -> bool:
    """CS: the run's parent was live at source time `at` (the side session's turn end): it is in the snapshot, it had not
    ended by then (an ended parent's `since` is its end) and it was not stale by then (idle past STALE_IDLE_S, A3b's
    row.stale, which began STALE_IDLE_S after its last activity). Someone was listening for the side session's report.
    Judged at the turn end, not now (review R1): a parent that ends or goes quiet AFTER the report was delivered must not
    bring back, and toast, every side session that already reported to it. An unknown parent (unresolved, pruned, not in
    the rows) never listened. A parent waiting for the user is never stale, so it stays live while it waits (it is on
    the attention list itself). Fix round L3: the parent's row is its CURRENT state, so a parent that had ended or gone
    stale before the report and then resumed (often woken by that very report) is live again and counts as listening:
    intended, since the report did reach a running session."""
    parent = rows.get(row.parent_run_id) if row.parent_run_id and row.parent_run_id != row.run_id else None
    if parent is None:
        return False
    if parent.status == "ended" and parent.since <= at:
        return False  # it had ended before the side session finished
    if parent.stale and (not parent.last_active
                         or pj._parse_ts(at) - pj._parse_ts(parent.last_active) > pj.STALE_IDLE_S):
        return False  # it had gone quiet (stale) before the side session finished
    return True


def parent_busy(row: pj.RunStatus, rows: Mapping[str, pj.RunStatus], families: set | None = None) -> bool:
    """5.3 E2b item 1: the run's parent is busy NOW: working-like, in a tool call, or with background work of its own (or a
    subagent's) open; not stale, not ended, not waiting for the user (a waiting parent needs the user itself).
    `families`: background_families(rows), when the caller has it already (computed once per judgement)."""
    parent = rows.get(row.parent_run_id) if row.parent_run_id and row.parent_run_id != row.run_id else None
    if parent is None or parent.stale:
        return False
    if parent.status in WORKING_LIKE or parent.open_call is not None:
        return True
    return parent.status == "idle" and (pj.background_of(parent) is not None or parent.own_work is not None
                                        or parent.run_id in (background_families(rows) if families is None
                                                             else families))


def quiet_side_session(row: pj.RunStatus, rows: Mapping[str, pj.RunStatus], now: datetime, at: str,
                       families: set | None = None) -> bool:
    """CS (user, 2026-11-22: "they don't really ever need me, any issue they just raise to the main chat"): a side
    session (the run tree's side_session edge: RunStatus.link "side-session") whose parent was live when it ended its turn
    (`at`) reported back to that parent, so that finished turn is not the user's. Only while the session wakes its parent
    (fix round M1: spawnedFrom.wakeParent true or unknown); with wakeParent false the report only reaches an idle parent at
    its next turn, so the run is listed. Never quiet: a run that needs the user
    now (waiting for approval or input, a recent failure: the attention rule), whatever its link (defence in depth:
    your_turn() excludes those statuses first), and a side session whose parent had ended or gone stale by then (nobody
    was listening). "May be stuck" is another list (stuck.py), never filtered by this."""
    if row.link != SIDE_SESSION_LINK:
        return False
    if row.wake_parent is False:
        return False  # fix round M1: started without waking its parent, its report waits for the parent's next turn
    if row.status not in pj.ATTENTION_STATUSES and row.outcome != "fail" and parent_busy(row, rows, families):
        return True  # 5.3 E2b item 1: held while the session it reports to still works (listed once it is free)
    if row.status in pj.ATTENTION_STATUSES or (
            row.outcome == "fail" and now.timestamp() - pj._parse_ts(row.since) <= pj.FAILED_WINDOW_S):
        return False  # only the user can approve or answer, and a failure is listed on its own
    return parent_live(row, rows, at)


def your_turn(rows: Mapping[str, pj.RunStatus], now: datetime, kinds: Mapping[str, str] | None = None,
              seen: Mapping[str, str] | None = None, side_sessions: bool = False) -> list[YourTurn]:
    """The runs whose turn it is for the user, newest end first. `kinds`: run id -> stored agent kind (for the
    approximate label); `seen`: run id -> the turn end the user marked seen; `side_sessions` (CS, the Settings switch
    "Show side sessions in Your turn", off by default): False leaves out a side session whose parent is live."""
    kinds, seen = kinds or {}, seen or {}
    out: list[YourTurn] = []
    busy = background_families(rows)
    closes = family_closes(rows)
    for run_id, row in rows.items():
        if row.link == "subagent" or row.stale or row.status in EXCLUDED_STATUSES:
            continue
        if row.turn_label == "done":
            continue  # 5.2 SY: "done" (its result went to its planner): never Your turn, no alert (the Finished fold)
        if row.marked_finished:
            continue  # 5.3 E2b item 7: the user marked it finished (the Finished fold, like a "done" label)
        if row.turn_label == pj.HELD_LABEL:
            continue  # 5.2 FX2: a quieting label whose own label call is not read yet (LABEL_CALL_WAIT_S at most)
        if row.open_call is not None:
            continue  # 5.2 BW: in a tool call (the open-call rule): working, not finished
        if row.turn_label != "your_turn" and (pj.background_of(row) is not None or run_id in busy):
            continue  # 5.2 BG: its (or a subagent's) background work still runs: busy, not finished (listed once
            # that work ends). 5.2 TL: a "your_turn" label lists it even with background work open; a "continuing"
            # one holds it back only while that work (or a wake-up) is open, so with nothing open, or once it ends,
            # today's rules list it (TL fix round 3: a stale or forged "continuing" never hides a finished turn)
        if row.status != "idle" and row.turn_label != "your_turn" and row.own_work is not None:
            continue  # 5.3 E2b item 1: its own background work is open while its status is not idle yet (a transcript
            # turn end read before the Stop hook's idle); an idle row is judged by the shared hold above (background_of)
        end = open_end(row)
        if end is None or now.timestamp() - pj._parse_ts(end) > pj.STALE_IDLE_S:
            continue
        if not side_sessions and quiet_side_session(row, rows, now, end, busy):
            continue  # CS: it reported to its parent session, which was live when it ended this turn
        woke = row.turn is not None and row.turn.machine_prompt > end  # the wake itself was read (a machine prompt)
        held = (row.turn_label == "continuing" or woke) and helper_wake(closes.get(run_id, ()), end, now)
        if held:
            continue  # 5.3 E2b item 1: a helper's work just closed; the completion wakes the session (HELPER_WAKE_S)
        marked = seen.get(run_id)
        if isinstance(marked, str) and marked >= end:
            continue  # seen at this end (or a later one): back only when a newer turn ends
        focused = row.last_focused
        if isinstance(focused, str) and end <= focused and pj._parse_ts(focused) <= now.timestamp() + FOCUS_SKEW_S:
            continue  # 5.2: the user opened the chat at or after this end: seen, back only when a newer turn ends (a
            # focus still in the future, a clock that jumped or a planted value, hides nothing: review finding 1)
        out.append(YourTurn(run_id, end, kinds.get(run_id) in APPROXIMATE_KINDS))
        at, label = work_ended(closes.get(run_id, ()), end)  # 5.2 BW: when the work that held it back ended
        out[-1] = replace(out[-1], work_ended_at=at, work_label=label)
    out.sort(key=lambda t: (t.ended_at, t.run_id), reverse=True)
    return out[:MAX_ITEMS]


def background_families(rows: Mapping[str, pj.RunStatus]) -> set:
    """5.2 BG (planner, user-approved): the runs whose turn waits on a subagent's background work: every ancestor
    (up the parent chain, at most MAX_FAMILY_DEPTH) of a subagent with background work open (pj.background_of, the
    shared rule)."""
    busy: set = set()
    for run_id, row in rows.items():
        if row.link != "subagent" or pj.background_of(row) is None:
            continue
        node = row
        for _ in range(pj.MAX_FAMILY_DEPTH):
            parent = node.parent_run_id
            if not parent or parent == node.run_id or parent in busy:
                break
            busy.add(parent)
            node = rows.get(parent)
            if node is None:
                break
    return busy


def family_closes(rows: Mapping[str, pj.RunStatus]) -> dict:
    """5.2 BW: run id -> the closed background items (RunStatus.bg_closed) of the run and of every subagent under it
    (a subagent's items count for each ancestor up its subagent links, as background_families holds them; at most
    MAX_FAMILY_DEPTH up)."""
    out: dict = {}
    for run_id, row in rows.items():
        if not row.bg_closed:
            continue
        out.setdefault(run_id, []).extend(row.bg_closed)
        node, seen = row, {run_id}
        for _ in range(pj.MAX_FAMILY_DEPTH):
            if node.link != "subagent":
                break
            parent = node.parent_run_id
            if not parent or parent in seen:
                break
            seen.add(parent)
            out.setdefault(parent, []).extend(row.bg_closed)
            node = rows.get(parent)
            if node is None:
                break
    return out


def work_ended(closed, end: str) -> tuple:
    """5.2 BW: (work_ended_at, work_label) for a turn that ended at `end`: the newest close after `end` among
    `closed` ((start, closed at, label), ...) and its label ("tests" on a tie), or (None, None) when no item was still
    open after the end."""
    after = [(at, label == "tests") for start, at, label in closed if at > end and start <= at]
    if not after:
        return None, None
    at, tests = max(after)
    return at, "tests" if tests else "other"


def helper_wake(closed, end: str, now: datetime) -> bool:
    """5.3 E2b item 1: background work that held the turn ended at `end` back closed less than HELPER_WAKE_S ago (by
    work_ended's rule: the newest close after the end), so the session is about to be woken by that completion."""
    at, _label = work_ended(closed, end)
    # (a close more than FOCUS_SKEW_S in the future, a skewed or planted time, holds nothing: never a row hidden for good)
    return at is not None and -FOCUS_SKEW_S <= now.timestamp() - pj._parse_ts(at) < HELPER_WAKE_S


def served_work(at, label) -> dict:
    """5.2 BW: {work_ended_at, work_label} as both answers serve them (the page's Your turn item, the status route's
    your_turn row): a ts and "tests" | "other", or both null (nothing held the turn back; a planted value is served as
    null, never patched)."""
    from . import schema
    ok = isinstance(at, str) and schema.TS_RX.fullmatch(at) is not None and label in pj.BG_LABELS
    return {"work_ended_at": at if ok else None, "work_label": label if ok else None}  # both or neither


SCRIPT_KIND = "script"  # schema.AGENT_KIND_SCRIPT (a test checks they match)


def needs_you_lists(rows: Mapping[str, pj.RunStatus], now: datetime, kinds: Mapping[str, str],
                    seen: Mapping[str, str], side_sessions: bool) -> tuple[list, list[YourTurn]]:
    """wi-n (factored out of api.b4_attention, unchanged, so the status route judges with the page's own rule): (the
    stuck runs, Your turn) on the attention rows. A run is in one list only: stuck before finished. `kinds`: run id ->
    stored agent kind; `seen`: the user's seen marks; `side_sessions`: the CS Settings switch."""
    from . import stuck as stuck_mod
    # b9b S2 (planner code review): script runs are never "stuck": they report no tool or turn activity (a stage-end
    # checks command runs past 10 min quietly), and they have their own limits (each command's timeout, wall_s)
    stuck_found = stuck_mod.stuck_runs({r: row for r, row in rows.items() if kinds.get(r) != SCRIPT_KIND}, now)
    stuck_ids = {s.run_id for s in stuck_found}
    # CS: the Settings switch "Show side sessions in Your turn" (off: a side session with a live parent is left out of the
    # list and so of its "finished" toasts; the count never held "your turn" rows, B4 defaults)
    turns_found = [t for t in your_turn(rows, now, kinds, seen, side_sessions)
                   if t.run_id not in stuck_ids]
    return stuck_found, turns_found
