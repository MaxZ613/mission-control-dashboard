"""Stage 5.2 FE: an idle session's helpers, and the background work of a row that is not idle (docs/briefs/s5-2-family-eta.md).

Two shared functions, read by the Agents page (api.live's rows and tree) and the status route's list (status_route), so
the board, the page and the list agree (one function each; tests check the callers):

  * open_work(row, tracker, now): a live run's open background work, (label, tests_since): "tests" | "other" and, for
    "tests", the start of its first-started open test run; (None, None) when none is open. On an idle row it is the
    board's own fields (pj.background_of, row.bg_tests_since). A row that is waiting for the user or working has no
    background on the projection's row (its _derive keeps it for idle rows only), so it is judged here again from the
    tracker's state by the SAME closers in the same order (projections._derive's bg_open/bg_tests_since call, then
    _bg_session_exit's session-exit check). A test checks that, on idle rows, this re-judgement gives the projection's own
    answer. Ended, failed and stale rows: none (as today).
  * family_of(run_id, rows, kids, tracker, now): the family summary of a session that is idle (status idle, not stale,
    not waiting, not ended; a run whose own link is not "subagent": a top-level session or a side session) and has
    subagents under it (any depth through subagent links, at most pj.MAX_FAMILY_DEPTH levels and MAX_FAMILY_RUNS runs)
    that are working or have open background work. A stale or ended helper does not count (BC's close rule has already
    closed a finished helper's items in the projection). None otherwise.

    {"helpers": n busy helpers, "helpers_working": n of them working, "tests_open": n runs (the helpers and the session
     itself) with a test run open, "next_due": ts | None, "next_range": [ts low, ts high] | None, "over": bool}

    The times come from each open test run's own estimate (eta.run_eta, the per-helper ETA, unchanged): its expected end
    is `started + usual_s`, its range `started + range_s` (no range: the usual time for both ends). `next_due` is the
    soonest expected end, `next_range` the soonest low end and the soonest high end, among the timed runs that are not
    yet past their high end (null when none has a range); `over` is true when every open test run has an estimate and
    every one is past its high end (then the words say "overdue", not a time). Untimed runs (too little history) count
    in tests_open only.

Numbers, fixed words and times only: nothing here names a run, a project or a command, at any privacy level.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime

from . import eta
from . import projections as pj

FAMILY_KEYS = ("helpers", "helpers_working", "tests_open", "next_due", "next_range", "over")  # served, in this order
MAX_FAMILY_RUNS = 256  # helpers looked at per session at most (the family cap; a pipeline's step children are 200)
WORK_STATUSES = frozenset({"starting", "working", "stopping", "waiting_input", "waiting_approval"})  # judged again here
HELPER_LINK = "subagent"


def _rejudged(row: pj.RunStatus, tracker: pj.StatusTracker, now: datetime) -> tuple:
    """(label, tests_since) of the run's open background items by projections._derive's own closers (the same arguments,
    in the same order), then _bg_session_exit's check for a subagent whose session ended. Read for a row whose status
    is not idle (the projection kept no background there); a test checks it on idle rows against the projection."""
    state = tracker._runs.get(row.run_id)
    if state is None or not state.bg:
        return None, None
    if not row.last_active or now.timestamp() - pj._parse_ts(row.last_active) > pj.STALE_IDLE_S:
        return None, None  # quiet: a stale run's items are closed
    subagent = state.first_link == HELPER_LINK
    stopped = tracker._agent_ends.get(row.run_id, "")
    closer = {"ended": stopped, "subagent": False} if stopped else \
        {"ended": state.ended_outcome[0], "subagent": subagent}
    grace = () if stopped else tracker._grace_of(row.run_id, state)
    done = tuple(tracker._agent_finished.get(row.run_id, ()))  # 5.2 FN (merge): its "finished" notices close at once
    label = pj.bg_open(state.bg, now, due=state.bg_due, grace=grace, turns=state.turn_starts, done=done, **closer)
    if label is None:
        return None, None
    if subagent and row.root_run_id != row.run_id:  # _bg_session_exit: the session's exit takes its shells with it
        root = tracker._runs.get(row.root_run_id)
        if root is not None and root.ended_outcome[0] and pj.bg_open(
                state.bg, now, ended=root.ended_outcome[0], due=state.bg_due, grace=grace,
                turns=state.turn_starts) is None:
            return None, None
    if label != "tests":
        return label, None
    since = pj.bg_tests_since(state.bg, now, ended=stopped, subagent=False, done=done) if stopped else \
        pj.bg_tests_since(state.bg, now, ended=state.ended_outcome[0], subagent=subagent, grace=grace, done=done)
    return label, since


def open_work(row: pj.RunStatus | None, tracker: pj.StatusTracker | None, now: datetime) -> tuple:
    """(label, tests_since) of a live run's open background work, or (None, None): see the module docstring."""
    if row is None or row.stale:
        return None, None
    if row.status == "idle":
        found = pj.background_of(row)
        return found, row.bg_tests_since if found == "tests" else None
    if row.status not in WORK_STATUSES or tracker is None:
        return None, None
    return _rejudged(row, tracker, now)


def row_eta(row: pj.RunStatus | None, tracker: pj.StatusTracker | None, now: datetime, work=None) -> dict | None:
    """The estimate of a row whose open background work is a test run (open_work), by the per-helper function
    (eta.run_eta, unchanged): an idle row as it is; any other live row as the idle row it would be with that work."""
    if row is None or tracker is None:
        return None
    label, since = work if work is not None else open_work(row, tracker, now)
    if label != "tests" or not isinstance(since, str):
        return None
    if row.status == "idle":
        return eta.run_eta(row, tracker)
    return eta.run_eta(dataclasses.replace(row, status="idle", stale=False, background="tests", bg_tests_since=since),
                       tracker)


def children_of(rows: dict) -> dict:
    """parent run id -> its child run ids (sorted: the walk is order-free), from the rows' resolved parent edges."""
    out: dict = {}
    for run_id, row in rows.items():
        if row.parent_run_id is not None and row.parent_run_id != run_id:
            out.setdefault(row.parent_run_id, []).append(run_id)
    for kids in out.values():
        kids.sort()
    return out


def _helpers(run_id: str, rows: dict, kids: dict) -> list:
    """The session's subagents (through subagent links only: a side session or a fork is its own session), breadth
    first, at most pj.MAX_FAMILY_DEPTH levels and MAX_FAMILY_RUNS runs, each once (a cycle is cut)."""
    seen, out, level = {run_id}, [], [run_id]
    for _ in range(pj.MAX_FAMILY_DEPTH):
        nxt = []
        for parent in level:
            for child in kids.get(parent, ()):
                row = rows.get(child)
                if child in seen or row is None or row.link != HELPER_LINK:
                    continue
                seen.add(child)
                out.append(row)
                nxt.append(child)
                if len(out) >= MAX_FAMILY_RUNS:
                    return out
        if not nxt:
            break
        level = nxt
    return out


def _timed(found: dict | None) -> tuple | None:
    """(expected end, low end, high end, has a range) in epoch seconds of one estimate, or None."""
    if not isinstance(found, dict) or not isinstance(found.get("started"), str):
        return None
    start = pj._parse_ts(found["started"])
    usual = found["usual_s"]
    if usual is None:  # (5.2 TP planner fix) a history-less estimate: counts only, no time to plan by
        return None
    spread = found.get("range_s")
    low, high = (spread[0], spread[1]) if spread is not None else (usual, usual)
    return start + usual, start + low, start + high, spread is not None


def family_of(run_id: str, rows: dict, kids: dict, tracker: pj.StatusTracker | None, now: datetime) -> dict | None:
    """The family summary of an idle session, or None (see the module docstring)."""
    row = rows.get(run_id)
    if row is None or tracker is None or row.status != "idle" or row.stale or row.link == HELPER_LINK:
        return None
    busy = working = 0
    estimates, tests_open = [], 0
    for helper in _helpers(run_id, rows, kids):
        if helper.stale or helper.status not in pj.LIVE_STATUSES:
            continue  # stale or ended: not a helper at work (BC has closed a finished helper's items)
        work = open_work(helper, tracker, now)
        is_working = pj.pill_of(helper.status, helper.outcome) == "working"
        if not is_working and work[0] is None:
            continue
        busy += 1
        working += is_working
        if work[0] == "tests":
            tests_open += 1
            estimates.append(row_eta(helper, tracker, now, work))
    if busy == 0:
        return None
    own = open_work(row, tracker, now)
    if own[0] == "tests":  # the session's own test run counts too
        tests_open += 1
        estimates.append(row_eta(row, tracker, now, own))
    timed = [t for t in (_timed(e) for e in estimates) if t is not None]
    at = now.timestamp()
    live = [t for t in timed if at < t[2]]
    over = tests_open > 0 and len(timed) == tests_open and not live
    ranged = any(t[3] for t in live)
    return {"helpers": busy, "helpers_working": working, "tests_open": tests_open,
            "next_due": pj._ts(min(t[0] for t in live)) if live else None,
            "next_range": [pj._ts(min(t[1] for t in live)), pj._ts(min(t[2] for t in live))] if ranged else None,
            "over": over}
