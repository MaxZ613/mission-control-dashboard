"""Stage 5.2 LH: the status list shows every row the Agents page shows (docs/briefs/s5-2-list-helpers.md).

The shape seen live on 2026-11-28: a planner session waiting for the user, with three worktree subagents that each ended
their turn waiting on their own background test run ("Idle · tests running", with an estimate: the repo has finished
test runs). The page drew them; `tools/agents_status.py --list --json` printed the other rows only.

The cause (found with the real tool, kinds and fixed fields only): the collector SERVED the three rows, with
`background: "tests"` and an `eta`; the tool dropped them. The channel writes every answer with sorted keys
(channel._reply: json.dumps(sort_keys=True)), and the tool's estimate check compared the key ORDER (tuple(raw) ==
ETA_KEYS), so every served estimate failed it and its whole row was dropped (the row cleaner never patches a row). Every
idle "tests" row with an estimate was hidden this way since 5.2 ETA; a row without an estimate (too few finished runs)
was kept, which is why the earlier tests, which build dicts in order and never cross the wire, passed.

Also pinned here (the brief's other candidates, unchanged): a run whose facts are not read yet (the read budget spent,
or a long run not yet searched for an enterprise mark) stays out of the list, as before, and is still counted; the cap
and the order still hold, and every row the cap keeps reaches the tool.
Synthetic events only; no real store, transcript or settings is read.
"""

import json
from datetime import datetime, timedelta, timezone

import agents_a5_fixtures as a5
import pytest
import wi_n_fixtures as wn

from core.agents import api, eta, hook_ingest
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.store import to_ts
from tools import agents_status as tool
from tools import demo_agents as da

T = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
PLANNER = da.run_id("claude-code", 7100)
HELPERS = tuple(da.run_id("claude-code", 7100, f"agent-wt{i}") for i in range(3))


def ago(seconds):
    return to_ts(T - timedelta(seconds=seconds))


def bg(etype, key, seconds_ago, run, parent=None, scope="suite"):
    data = {"item": key, "label": "tests"}
    if etype == "bg.started":
        data["scope"] = scope
    return da._event(etype, kind="claude-code", key=key, ts=ago(seconds_ago), run=run, data=data,
                     source="claude.transcript", parent=parent, link="subagent" if parent else None)


def history(n: int = 7000, durations=(600, 660, 720, 780)) -> list:
    """A finished session in the same repo whose background test runs took `durations` (s): the estimate's history."""
    run = da.run_id("claude-code", n)
    events = [da.started(run, ago(30 * 3600), project=wn.ATLAS)]
    for i, seconds in enumerate(durations):
        start = 20 * 3600 - i * 1000
        key = f"h:{n:08x}{i:08x}"
        events += [bg("bg.started", key, start, run), bg("bg.ended", key, start - seconds, run)]
    return events + [da.ended(run, ago(10 * 3600))]


def helper(run: str, i: int, *, tools: int = 40, started: float = 1500.0) -> list:
    """A worktree subagent of the planner: worked (a long history: more than one META_PAGE of events), started a
    background test run, then ended its turn waiting on it (its transcript's finish)."""
    ev = [da.started(run, ago(started), parent=PLANNER, link="subagent", extra={"agent_type": "general-purpose"})]
    for k in range(tools):
        tid = f"toolu_lh{i:02d}k{k:04d}"
        ev += [da.b4_tool_started(run, ago(started - 10 - k), tid, parent=PLANNER),
               da.b4_tool_ended(run, ago(started - 11 - k), tid, True, parent=PLANNER)]
    open_for = 1200 - 20 * i  # (each its own time in status, so the order is fixed)
    return ev + [da.usage(run, ago(open_for + 20), 1, parent=PLANNER),
                 bg("bg.started", f"h:7e7e7e7e{i:08x}", open_for, run, PLANNER),
                 da.ended(run, ago(open_for - 10), parent=PLANNER)]


def shape(helpers=HELPERS) -> list:
    """The planner waits for the user; its helpers are idle with their tests running."""
    ev = [da.started(PLANNER, ago(7200), project=wn.ATLAS), da.status(PLANNER, ago(3000), "working"),
          da.prompted(PLANNER, ago(2990)), da.status(PLANNER, ago(60), "waiting_input", "input needed")]
    for i, run in enumerate(helpers):
        ev += helper(run, i)
    return ev + history()


@pytest.fixture
def ch(tmp_path):
    made = a5.Harness(tmp_path)
    made.collector.settings = wn.settings()
    yield made
    made.close()


def fill(ch, events, now=T):
    ch.collector._store_batch(hook_ingest._Batch(events))
    rows = ch.collector.tracker.snapshot(now, relevant_only=True)
    ch.collector.status_counts = sr.collector_counts(ch.collector, rows, now)  # (the writer's refresh, at `now`)
    return ch.collector.status_counts


def view_of(ch):
    return api.AgentsView(ch.store.path, clock=lambda: T, local_tz=timezone.utc,
                          load_agents_settings=lambda: ch.collector.settings,
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)


def page_nodes(live) -> dict:
    out = {}

    def walk(nodes):
        for n in nodes:
            out[n["run_id"]] = n
            walk(n["children"])

    for g in live["groups"]:
        walk(g["runs"])
    return out


def tool_rows(ch) -> tuple[int, dict]:
    lines = []
    env = {"MC_INGEST_TOKEN_FILE": str(ch.secret_dir / hook_ingest.TOKEN_FILE)}
    code = tool.main(["--port", str(ch.port), "--list", "--json"], env, out=lines.append)
    return code, json.loads(lines[0])


# --- the reproduced case ---------------------------------------------------------------------------------------------------
def test_the_helpers_are_on_the_rows_with_tests_and_an_estimate_as_the_page_shows_them(ch):
    """wi-n's rule, on the reproduced shape: each helper is a list row with the page's status, background and eta."""
    parts = fill(ch, shape())
    page = page_nodes(api.live(view_of(ch), "full", T))
    assert all((page[r]["pill"], page[r]["background"]) == ("idle", "tests") and page[r]["eta"] for r in HELPERS)
    ranked = dict(sr.ranked_rows(parts, []))
    for run in HELPERS:
        assert (ranked[run]["status"], ranked[run]["background"], ranked[run]["eta"]) == \
            ("idle", "tests", page[run]["eta"])
        assert ranked[run]["parent"] == ranked[PLANNER]["ref"]
    assert ranked[PLANNER]["status"] == "needs_you" and ranked[PLANNER]["reason"] == "input"
    assert set(ranked) == set(page)  # every run the page shows, and nothing else


def test_the_tool_prints_every_helper_row_the_real_channel_serves(ch):
    """The cause: the answer crosses the channel with sorted keys; every served row must survive the tool's cleaning."""
    fill(ch, shape())
    code, doc = tool_rows(ch)
    assert code == 0
    rows = doc["agents"]
    idle = [r for r in rows if r["status"] == "idle"]
    assert len(rows) == 1 + len(HELPERS) and len(idle) == len(HELPERS) == doc["counts"]["idle"]
    assert all(r["background"] == "tests" and r["eta"] is not None for r in idle)
    assert [r["ref"] for r in rows] == list(range(len(rows)))  # none dropped: the refs have no gaps
    assert all(r["parent"] == 0 for r in idle) and rows[0]["status"] == "needs_you"
    assert all(set(r["eta"]) == set(eta.ETA_KEYS) for r in idle)
    page = page_nodes(api.live(view_of(ch), "full", T))
    assert sorted(json.dumps(r["eta"], sort_keys=True) for r in idle) == \
        sorted(json.dumps(page[run]["eta"], sort_keys=True) for run in HELPERS)  # the page's own values, end to end
    assert [r["minutes"] for r in idle] == sorted((r["minutes"] for r in idle), reverse=True)  # longest first


def test_the_wire_sorts_the_keys_and_the_tool_keeps_the_estimate_in_any_order():
    good = {"started": ago(60), "usual_s": 600, "range_s": [450, 900], "runs": 3, "scope": "suite",
            "recent": [[ago(5000), 590], [ago(4000), 600], [ago(3000), 610]], "progress": None}  # (5.2 TP: + progress)
    wire = json.loads(json.dumps({"eta": good}, separators=(",", ":"), sort_keys=True))["eta"]  # channel._reply's form
    assert list(wire) != list(eta.ETA_KEYS)  # (the case the order check failed)
    for found in (wire, dict(reversed(list(good.items()))), good):
        assert tool.clean_eta(found) == good and list(tool.clean_eta(found)) == list(eta.ETA_KEYS)
    older = {k: good[k] for k in ("started", "usual_s", "range_s", "runs")}  # a collector from before TL, sorted too
    older_wire = json.loads(json.dumps(older, sort_keys=True))
    assert tool.clean_eta(older_wire) == {**older, "scope": None, "recent": None, "progress": None}
    for bad in ({**wire, "extra": 1}, {k: v for k, v in wire.items() if k != "recent"},
                {k: v for k, v in wire.items() if k != "scope"}, {**wire, "runs": 9},
                {**{k: v for k, v in wire.items() if k != "recent"}, "extra": 1}):  # (the same count, a wrong key)
        assert tool.clean_eta(bad) is None, bad
    row = {"label": "Atlas (general-purpose)", "kind": "claude", "status": "idle", "minutes": 6, "reason": None,
           "ref": 0, "parent": None, "background": "tests", "eta": good, "work_ended_at": None, "work_label": None, "family": None}
    sent = json.loads(json.dumps(row, sort_keys=True))
    assert tool.clean_agent(sent, 0) == row


# --- a run whose facts can't be read ------------------------------------------------------------------------------------------
def test_a_helper_whose_facts_are_not_read_stays_out_and_is_still_counted(ch, monkeypatch):
    """The brief's other candidate, as before: a run not read yet (the read budget spent) has no row; the counts, which
    never wait on the reads, still include it."""
    monkeypatch.setattr(sr, "META_READS", 2)  # the planner and one helper (sorted by id: the budget's order)
    parts = fill(ch, shape())
    ranked = dict(sr.ranked_rows(parts, []))
    listed = [r for r in HELPERS if r in ranked]
    assert len(listed) < len(HELPERS) and parts["idle"] == len(HELPERS)  # counted, not listed
    monkeypatch.setattr(sr, "META_READS", 256)  # the next refresh reads the rest
    rows = ch.collector.tracker.snapshot(T, relevant_only=True)
    ranked = dict(sr.ranked_rows(sr.collector_counts(ch.collector, rows, T), []))
    assert all(r in ranked for r in HELPERS)


def test_a_long_helper_not_searched_for_a_later_mark_yet_stays_out_and_is_still_counted(ch, monkeypatch):
    """R-L-2's rule, unchanged: a Claude Code run with more than one META_PAGE of events is left out until it is
    searched once for an enterprise mark (never listed by mistake); the search needs META_INFO_PAGES of the budget."""
    parts = fill(ch, shape())
    metas = ch.collector.status_meta.items
    assert all(metas[r].more and metas[r].searched for r in HELPERS)  # (the real helpers' shape: long histories)
    ch.collector.status_meta = None
    monkeypatch.setattr(sr, "META_READS", 1 + 1 + sr.META_INFO_PAGES - 1)  # each first read fits, no search does
    parts = fill(ch, [])
    ranked = dict(sr.ranked_rows(parts, []))
    assert not any(r in ranked for r in HELPERS) and parts["idle"] == len(HELPERS)


# --- the cap and the order ---------------------------------------------------------------------------------------------------
def test_the_cap_and_the_order_hold_with_many_helpers_and_every_served_row_reaches_the_tool(ch):
    many = tuple(da.run_id("claude-code", 7100, f"agent-many{i:02d}") for i in range(sr.MAX_AGENT_ROWS + 5))
    ev = [da.started(PLANNER, ago(7200), project=wn.ATLAS), da.status(PLANNER, ago(3000), "working"),
          da.prompted(PLANNER, ago(2990)), da.status(PLANNER, ago(60), "waiting_input", "input needed")]
    for i, run in enumerate(many):
        ev += helper(run, i, tools=2)
    parts = fill(ch, ev + history())
    ranked = sr.ranked_rows(parts, [])
    assert len(ranked) == sr.MAX_AGENT_ROWS and ranked[0][0] == PLANNER  # needs you first, never cut
    idle = [row for _r, row in ranked[1:]]
    assert all(r["status"] == "idle" and r["background"] == "tests" for r in idle)
    # the cut keeps the longest in status among the idle rows (the order rule), shown longest first
    kept = {r for r, _row in ranked[1:]}
    assert kept == set(many[:sr.MAX_AGENT_ROWS - 1])  # (helper i is open 1200 - 20 i s: the first ones are longest)
    code, doc = tool_rows(ch)
    assert code == 0 and len(doc["agents"]) == sr.MAX_AGENT_ROWS  # none dropped on the way
    assert [r["minutes"] for r in doc["agents"][1:]] == sorted((r["minutes"] for r in doc["agents"][1:]), reverse=True)
    assert parts["idle"] == len(many)  # the counts are not capped
