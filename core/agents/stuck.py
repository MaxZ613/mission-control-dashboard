"""Stage 4 B4: stuck runs. Metadata only, pure, each rule one named constant.

It reads the same status rows as the attention list (projections.StatusTracker; the B4 facts are RunStatus.turn) and keeps
no state. A run "may be stuck" while it is WORKING and one of these holds:
  * no_activity: no tool, turn, usage or status activity for longer than NO_ACTIVITY_S, counting its subagents and other
    descendants (an orchestrator waiting on a subagent that works is not stuck); NO_ACTIVITY_OPEN_TOOL_S instead while
    one of its tool calls has started and not ended (a long build or test is normal work);
  * tool_failures: its last TOOL_FAILURES_IN_A_ROW tool results (or more) are failures of the same tool (a built-in name or
    the salted hash an MCP tool is stored as), and no turn end or user prompt came after them;
  * api_retries: API_RETRIES or more API retries (A1's api_error records with an attempt number, not the final failure)
    within API_RETRY_WINDOW_S of each other, with no progress (a response, a tool, a turn event) after the first of them.
5.3 E2b item 2: never no_activity while the run, or any run under it, has background work open (projections.work_families:
a background test run or command, a background agent, a wake-up or a monitor): a run waiting on its own work (a test
queue, a long run) is waiting, not stuck. Its tool_failures and api_retries findings still apply.
A stuck run clears by itself once new activity breaks its rule: a result of another tool or a success, a response after
the retries, or any activity at all. A subagent is never listed on its own: its tool_failures and api_retries are listed
on its top-level run, while that run works and the subagent was active within NO_ACTIVITY_S (fix round M1). The rules are checked in RULES order and the first that holds is the one served.

Ids stay stable (core/agents/alerts.py): each item's `since` is the source ts the rule anchors on (the quiet run's last
activity, the streak's first failure, the first retry after the last progress), never the time of the check. The
cost-rate rule for launched runs comes with B7.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from . import projections as pj

NO_ACTIVITY_S = 10 * 60.0
NO_ACTIVITY_OPEN_TOOL_S = 30 * 60.0  # review R3: while one of its tool calls is still running (a build, a long test)
TOOL_FAILURES_IN_A_ROW = 5  # B4 defaults (user, 2026-11-18): 3 fired on ordinary debugging (review R4)
API_RETRIES = 5
API_RETRY_WINDOW_S = 5 * 60.0
RULES = ("api_retries", "tool_failures", "no_activity")
MAX_ITEMS = 500
MAX_DEPTH = pj.MAX_FAMILY_DEPTH


@dataclass(frozen=True)
class Stuck:
    run_id: str  # the top-level run it is listed on
    rule: str  # one of RULES
    since: str  # the source ts the rule anchors on
    count: int  # failures in a row, retries, or (no_activity) whole seconds without activity at `now`
    tool: str | None = None  # tool_failures: the tool, as stored (a built-in name or a salted hash)


def tool_streak(facts: pj.TurnFacts) -> tuple[int, str | None, str]:
    """(failures in a row at the end, their tool, the first failure's ts); (0, None, "") when the newest result is no
    failure. A result whose tool is unknown (its start was never seen) ends the streak. A streak that runs through every
    kept result goes on into the dropped ones (fix round L6: its first ts, the alert id's anchor, never moves)."""
    count, tool, first = 0, None, ""
    for ts, name, failed in reversed(facts.results):
        if not failed or name is None or (tool is not None and name != tool):
            return count, tool, first
        count, tool, first = count + 1, name, ts
    if count and facts.fail_lead and facts.fail_lead[1] == tool:
        return count + facts.fail_lead[2], tool, facts.fail_lead[0]
    return count, tool, first


def retry_burst(facts: pj.TurnFacts) -> tuple[int, str]:
    """(API retries since the last progress, the first of them) when API_RETRIES of them fall within API_RETRY_WINDOW_S;
    (0, "") otherwise."""
    retries = [ts for ts in facts.retries if ts > facts.progress]
    times = [pj._parse_ts(ts) for ts in retries]
    dense = any(times[i + API_RETRIES - 1] - times[i] <= API_RETRY_WINDOW_S for i in range(len(times) - API_RETRIES + 1))
    if not dense:
        return 0, ""
    first = min(retries[0], facts.retry_start) if facts.retry_start else retries[0]  # (L6: kept when trimmed)
    return len(retries) + facts.retry_dropped, first


def _own_rule(row: pj.RunStatus) -> Stuck | None:
    """The run's own tool_failures or api_retries finding (no_activity needs the family: see stuck_runs)."""
    facts = row.turn
    if facts is None or row.status != "working":
        return None
    count, first = retry_burst(facts)
    if count:
        return Stuck(row.run_id, "api_retries", first, count)
    count, tool, first = tool_streak(facts)
    last = facts.results[-1][0] if count else ""
    if count >= TOOL_FAILURES_IN_A_ROW and facts.turn_end <= last and facts.user_prompt <= last:
        return Stuck(row.run_id, "tool_failures", first, count, tool)
    return None


def _top(rows: Mapping[str, pj.RunStatus], run_id: str) -> str | None:
    """The run a subagent is listed on: up its parents while the link says subagent (bounded; None if a parent is
    unknown)."""
    node = run_id
    for _ in range(MAX_DEPTH):
        row = rows.get(node)
        if row is None:
            return None
        if row.link != "subagent" or row.parent_run_id is None:
            return node
        node = row.parent_run_id
    return None


def _family_last(rows: Mapping[str, pj.RunStatus]) -> dict[str, str]:
    """run id -> the newest activity of the run and every descendant it has in `rows`."""
    last = {run_id: row.last_active for run_id, row in rows.items()}
    for run_id, row in rows.items():
        node, seen = row.parent_run_id, {run_id}
        for _ in range(MAX_DEPTH):
            if node is None or node in seen or node not in rows:
                break
            seen.add(node)
            if row.last_active > last[node]:
                last[node] = row.last_active
            node = rows[node].parent_run_id
    return last


def _quiet(last: str, now: datetime) -> float:
    return now.timestamp() - pj._parse_ts(last) if last else 0.0


def stuck_runs(rows: Mapping[str, pj.RunStatus], now: datetime) -> list[Stuck]:
    """The top-level runs that may be stuck, longest stuck (oldest `since`) first."""
    found: dict[str, Stuck] = {}

    def offer(item: Stuck) -> None:
        held = found.get(item.run_id)
        if held is None or (RULES.index(item.rule), item.since) < (RULES.index(held.rule), held.since):
            found[item.run_id] = item

    for run_id, row in rows.items():
        own = _own_rule(row)
        if own is None:
            continue
        top = _top(rows, run_id)
        # fix round M1: a subagent's finding is the top-level run's only while that run WORKS (idle, waiting or ended:
        # the session is the user's again, not stuck), and only while the subagent itself was active lately
        if top is None or rows[top].stale or rows[top].status != "working":
            continue
        if top != run_id and _quiet(row.last_active, now) > NO_ACTIVITY_S:
            continue
        offer(Stuck(top, own.rule, own.since, own.count, own.tool))
    family = _family_last(rows)
    waiting = pj.work_families(rows)  # 5.3 E2b item 2
    for run_id, row in rows.items():
        if row.link == "subagent" or row.status != "working" or row.stale:
            continue
        if run_id in waiting:
            continue  # 5.3 E2b item 2: quiet while its own (or a helper's) background work runs: waiting, not stuck
        last = family[run_id]
        quiet = _quiet(last, now)
        limit = NO_ACTIVITY_OPEN_TOOL_S if row.turn is not None and row.turn.open_tool else NO_ACTIVITY_S
        if quiet > limit:
            offer(Stuck(run_id, "no_activity", last, int(quiet)))
    out = sorted(found.values(), key=lambda s: (s.since, s.run_id))
    return out[:MAX_ITEMS]
