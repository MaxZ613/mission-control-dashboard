"""Stage 5.2 FE: an idle session shows when its helpers' next result is due, and a row that is not idle shows its own
background work (docs/briefs/s5-2-family-eta.md).

Synthetic events only (tools/demo_agents.py shapes); no real transcript, store or settings is read. The clock is
injected everywhere. Covers: the family summary's counts, soonest due time and range, overdue, the rows that get none
(working, waiting, ended, stale, a subagent), helpers that do not count (stale, closed, ended, a side session's), a
nested helper, the bounds (the family cap, the depth, a cycle); the re-judged background of a waiting or working row
(and that, on idle rows, it is the projection's own answer); the page, the board's tree and the status list agreeing,
each from the shared function; the served shape and the tool's cleaning, words and table; the answer bound.
"""

import dataclasses
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import wi_n_fixtures as wn

from core.agents import api, collector, eta, family, hook_ingest, schema
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import agents_status as tool
from tools import demo_agents as da

T = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
RUN = da.run_id("claude-code", 7100)  # the session
SUB_A = da.run_id("claude-code", 7100, "agent-fe-a")
SUB_B = da.run_id("claude-code", 7100, "agent-fe-b")
SUB_C = da.run_id("claude-code", 7100, "agent-fe-c")
NESTED = da.run_id("claude-code", 7100, "agent-fe-n")
SIDE = da.run_id("claude-code", 7101)
SIDE_SUB = da.run_id("claude-code", 7101, "agent-fe-s")
ATLAS = wn.ATLAS


def ago(seconds):
    return to_ts(T - timedelta(seconds=seconds))


def later(seconds):
    return to_ts(T + timedelta(seconds=seconds))


def key(run: str, i: int = 0) -> str:
    return "h:" + uuid.uuid5(uuid.NAMESPACE_URL, f"{run}/{i}").hex[:16]


def bg(etype, run, seconds_ago, label="tests", i=0, parent=None, **data):
    body = {"item": key(run, i)} if label is None else {"item": key(run, i), "label": label}
    if etype == "bg.started" and label == "tests":
        body["scope"] = "suite"
    body.update(data)
    return da._event(etype, kind="claude-code", key=f"{etype}-{run}-{i}", ts=ago(seconds_ago), run=run, data=body,
                     source="claude.transcript", parent=parent, link="subagent" if parent else None)


def history(durations, n=5000):
    """A finished session in ATLAS whose test runs took `durations` (s): the repo's history (each run its own end)."""
    run = da.run_id("claude-code", n)
    events = [da.started(run, ago(20 * 3600 + 600), project=ATLAS)]
    for i, seconds in enumerate(durations):
        start = 20 * 3600 - i * 3000
        events += [bg("bg.started", run, start, i=i), bg("bg.ended", run, start - seconds, i=i)]
    return events + [da.ended(run, ago(10 * 3600))]


SPREAD = (600, 1200, 1802)  # usual 1200 s, range [900, 1501] (eta.estimate)


def session(run=RUN, *, link=None, parent=None):
    """An idle session in ATLAS (its turn ended a minute ago)."""
    return [da.started(run, ago(3600), project=ATLAS, parent=parent, link=link), da.status(run, ago(900), "working"),
            da.prompted(run, ago(880)), da.usage(run, ago(90), 1), da.turn_ended(run, ago(60)),
            da.status(run, ago(58), "idle")]


def helper(sub, parent=RUN, *, tests_ago=None, i=0):
    """An idle subagent (its turn ended 100 s ago), with a test run opened `tests_ago` s ago when given."""
    events = [da.started(sub, ago(1200), parent=parent, link="subagent"),
              da.usage(sub, ago(150), 2, parent=parent), da.turn_ended(sub, ago(100))]
    if tests_ago is not None:
        events.append(bg("bg.started", sub, tests_ago, i=i, parent=parent))
    return events


def worker(sub, parent=RUN):
    """A working subagent (transcript activity 10 s ago)."""
    return [da.started(sub, ago(1200), parent=parent, link="subagent"), da.usage(sub, ago(10), 3, parent=parent)]


# a helper that did nothing of its own after it opened a test run 4000 s ago (BC's grace can close it)
QUIET = [da.started(SUB_A, ago(5000), parent=RUN, link="subagent"), da.usage(SUB_A, ago(4100), 2, parent=RUN),
         da.turn_ended(SUB_A, ago(4050)), bg("bg.started", SUB_A, 4000, parent=RUN)]


def three(a=300, b=100):
    """The brief's case: an idle session with three subagents, two with open test runs (`a`, `b` s ago), one working."""
    return session() + helper(SUB_A, tests_ago=a) + helper(SUB_B, tests_ago=b) + worker(SUB_C) + history(SPREAD)


def judged(events, now=T, run=RUN, edit=None):
    t = pj.StatusTracker().feed(events)
    rows = t.snapshot(now, relevant_only=True)
    if edit:
        rows = edit(rows)
    return family.family_of(run, rows, family.children_of(rows), t, now)


def at(seconds):
    return to_ts(T + timedelta(seconds=seconds))


# --- the summary -----------------------------------------------------------------------------------------------------------
def test_three_helpers_give_the_counts_the_soonest_due_time_and_the_soonest_range():
    # A: started 300 s ago, due at +900 (1200 usual), range +600..+1201; B: 100 s ago, due +1100, range +800..+1401
    assert judged(three()) == {"helpers": 3, "helpers_working": 1, "tests_open": 2, "next_due": at(900),
                               "next_range": [at(600), at(1201)], "over": False}
    # the soonest low end and the soonest high end are taken apart (here both from A); swapped starts swap nothing
    assert judged(three(a=100, b=300))["next_due"] == at(900)


def test_every_open_run_past_its_high_end_is_over_and_one_still_inside_is_not():
    assert judged(three(a=2000, b=1600)) == {"helpers": 3, "helpers_working": 1, "tests_open": 2, "next_due": None,
                                             "next_range": None, "over": True}
    # A is past its high end (2000 > 1501), B is not: the next result is B's
    assert judged(three(a=2000, b=100)) == {"helpers": 3, "helpers_working": 1, "tests_open": 2, "next_due": at(1100),
                                            "next_range": [at(800), at(1401)], "over": False}
    # the exact edge: a run at its high end is over (as the pill's ring: elapsed >= expected)
    assert judged(three(a=1501, b=1501))["over"] is True
    assert judged(three(a=1500, b=1501))["over"] is False


def test_untimed_runs_count_as_open_but_set_no_time_and_never_over():
    events = [e for e in three(a=5000, b=5000) if e not in history(SPREAD)]  # no history: no estimate at all
    assert judged(events) == {"helpers": 3, "helpers_working": 1, "tests_open": 2, "next_due": None,
                              "next_range": None, "over": False}
    # one timed and over, one untimed: not "overdue" (the untimed one may finish any moment)
    mixed = session() + helper(SUB_A, tests_ago=2000) + worker(SUB_C) + history(SPREAD) + [
        da.started(SUB_B, ago(1200), parent=RUN, link="subagent"), da.turn_ended(SUB_B, ago(100)),
        bg("bg.started", SUB_B, 100, label="tests", parent=RUN, scope=None)]  # (no scope: no estimate)
    found = judged(mixed)
    assert (found["tests_open"], found["next_due"], found["over"]) == (2, None, False)


def test_without_a_range_the_due_time_stands_alone():
    events = session() + helper(SUB_A, tests_ago=300) + history((600, 660, 720))
    assert judged(events) == {"helpers": 1, "helpers_working": 0, "tests_open": 1, "next_due": at(360),
                              "next_range": None, "over": False}
    # a range from one run is served beside another's due time without one: the unranged run's ends are its due time
    both = events + helper(SUB_B, tests_ago=0) + history(SPREAD, n=5001)
    assert judged(both)["next_range"] is not None


def test_the_session_s_own_test_run_counts_but_never_makes_a_family_alone():
    own = session() + [bg("bg.started", RUN, 200)] + history(SPREAD)
    assert judged(own) is None  # no helper at work: the session's own pill already says it
    found = judged(own + worker(SUB_C))
    assert (found["helpers"], found["tests_open"], found["next_due"]) == (1, 1, at(1000))


def test_helpers_with_other_background_work_count_as_busy_without_a_test_run():
    events = session() + helper(SUB_A) + [bg("bg.started", SUB_A, 50, label="other", parent=RUN)]
    assert judged(events) == {"helpers": 1, "helpers_working": 0, "tests_open": 0, "next_due": None,
                              "next_range": None, "over": False}


def test_a_session_working_waiting_ended_or_stale_or_a_subagent_gets_no_summary():
    assert judged(three() + [da.status(RUN, ago(5), "working")]) is None
    assert judged(three() + [da.status(RUN, ago(5), "waiting_input", "input needed")]) is None
    assert judged(three() + [da.status(RUN, ago(5), "waiting_approval", "permission prompt")]) is None
    assert judged(three() + [da.ended(RUN, ago(5))]) is None
    stale = lambda rows: {**rows, RUN: dataclasses.replace(rows[RUN], stale=True)}  # noqa: E731
    assert judged(three(), edit=stale) is None
    # a subagent with busy subagents of its own: its session sums them, it gets none itself
    nested = three() + helper(NESTED, parent=SUB_A, tests_ago=50)
    assert judged(nested, run=SUB_A) is None
    assert judged(nested, run="no-such-run") is None


def test_a_session_with_no_busy_helper_gets_none():
    assert judged(session() + helper(SUB_A) + helper(SUB_B)) is None  # idle, no work open
    assert judged(session()) is None


def test_a_stale_closed_or_ended_helper_does_not_count():
    closed = three() + [bg("bg.ended", SUB_A, 20, parent=RUN)]
    assert judged(closed)["helpers"] == 2 and judged(closed)["tests_open"] == 1
    stopped = three() + [bg("bg.ended", RUN, 20, label="agent", i=9, agent_run=SUB_A, how="stop")]  # its parent stopped it
    assert (judged(stopped)["helpers"], judged(stopped)["tests_open"]) == (2, 1)
    ended = three() + [da.ended(SUB_C, ago(5), parent=RUN)]
    assert (judged(ended)["helpers"], judged(ended)["helpers_working"]) == (2, 0)
    stale = lambda rows: {**rows, SUB_B: dataclasses.replace(rows[SUB_B], stale=True)}  # noqa: E731
    assert judged(three(), edit=stale)["tests_open"] == 1
    # BC's close rule: a helper's completion notice, then an hour of nothing of its own, closes its open test run
    quiet_helper = QUIET
    notice = [bg("bg.ended", RUN, 3700, label="agent", i=9, agent_run=SUB_A, how="notice")]
    assert judged(session() + quiet_helper + worker(SUB_C))["tests_open"] == 1  # (open without the notice)
    graced = session() + quiet_helper + worker(SUB_C) + notice
    assert (judged(graced)["helpers"], judged(graced)["tests_open"]) == (1, 0)
    # inside the grace (the notice 10 min ago) it is still open
    inside = [e for e in graced if e not in notice] + [bg("bg.ended", RUN, 600, label="agent", i=9, agent_run=SUB_A,
                                                          how="notice")]
    assert judged(inside)["tests_open"] == 1


def test_a_nested_helper_counts_and_a_side_session_s_do_not():
    nested = three() + helper(NESTED, parent=SUB_A, tests_ago=50)
    assert (judged(nested)["helpers"], judged(nested)["tests_open"]) == (4, 3)
    side = three() + session(SIDE, link="side-session", parent=RUN) + helper(SIDE_SUB, parent=SIDE, tests_ago=50)
    assert (judged(side)["helpers"], judged(side)["tests_open"]) == (3, 2)  # the side session is its own session
    assert judged(side, run=SIDE) == {"helpers": 1, "helpers_working": 0, "tests_open": 1, "next_due": at(1150),
                                      "next_range": [at(850), at(1451)], "over": False}


def row(run_id, parent=None, link="subagent", status="idle", background="other"):
    return pj.RunStatus(run_id, status, None, ago(10), "observed", "unknown", parent, "root", link, last_active=ago(5),
                        background=background)


def test_the_walk_is_bounded_by_the_family_cap_the_depth_and_a_cycle():
    tracker = pj.StatusTracker()
    rows = {"root": row("root", link=None, background=None)}
    rows.update({f"s{i:03d}": row(f"s{i:03d}", "root") for i in range(family.MAX_FAMILY_RUNS + 40)})
    assert family.family_of("root", rows, family.children_of(rows), tracker, T)["helpers"] == family.MAX_FAMILY_RUNS
    chain = {"root": row("root", link=None, background=None)}
    for i in range(pj.MAX_FAMILY_DEPTH + 10):
        chain[f"c{i:03d}"] = row(f"c{i:03d}", "root" if i == 0 else f"c{i - 1:03d}")
    assert family.family_of("root", chain, family.children_of(chain), tracker, T)["helpers"] == pj.MAX_FAMILY_DEPTH
    loop = {"root": row("root", link=None, background=None), "a": row("a", "root"), "b": row("b", "a")}
    kids = family.children_of(loop)
    kids["b"] = ["a", "root"]  # a cycle back up: each run is looked at once
    assert family.family_of("root", loop, kids, tracker, T)["helpers"] == 2
    assert family.children_of({"x": row("x", "x")}) == {}  # a run that names itself is no edge


# --- the background of a row that is not idle ---------------------------------------------------------------------------------
def waiting_with_tests(value="waiting_input", waiting="input needed"):
    return session() + [bg("bg.started", RUN, 200), da.status(RUN, ago(20), value, waiting)] + history(SPREAD)


def test_a_waiting_or_working_row_keeps_its_open_test_run_and_its_estimate():
    for events in (waiting_with_tests(), waiting_with_tests("waiting_approval", "permission prompt"),
                   waiting_with_tests("working", None)):
        t = pj.StatusTracker().feed(events)
        found = t.snapshot(T)[RUN]
        assert found.status != "idle" and found.background is None  # the projection keeps it for idle rows only
        assert family.open_work(found, t, T) == ("tests", ago(200))
        idle = dataclasses.replace(found, status="idle", background="tests", bg_tests_since=ago(200))
        assert family.row_eta(found, t, T) == eta.run_eta(idle, t)
        assert family.row_eta(found, t, T)["usual_s"] == 1200


def test_a_waiting_row_s_closed_ended_or_stale_work_shows_nothing():
    closed = waiting_with_tests() + [bg("bg.ended", RUN, 10)]
    t = pj.StatusTracker().feed(closed)
    assert family.open_work(t.snapshot(T)[RUN], t, T) == (None, None)
    other = session() + [bg("bg.started", RUN, 200, label="other"), da.status(RUN, ago(20), "waiting_input")]
    t = pj.StatusTracker().feed(other)
    assert family.open_work(t.snapshot(T)[RUN], t, T) == ("other", None) and family.row_eta(t.snapshot(T)[RUN], t, T) \
        is None
    t = pj.StatusTracker().feed(waiting_with_tests() + [da.ended(RUN, ago(5))])
    assert family.open_work(t.snapshot(T)[RUN], t, T) == (None, None)  # ended: none (as today)
    t = pj.StatusTracker().feed(waiting_with_tests())
    found = t.snapshot(T)[RUN]
    assert family.open_work(dataclasses.replace(found, stale=True), t, T) == (None, None)
    assert family.open_work(found, None, T) == (None, None) and family.open_work(None, t, T) == (None, None)
    quiet = T + timedelta(seconds=pj.STALE_IDLE_S + 60)  # nothing for longer than the stale window: closed
    assert family.open_work(t.snapshot(quiet)[RUN], t, quiet) == (None, None)
    # the quiet rule on its own (as _derive's: a row whose newest activity is older than the stale window)
    old = dataclasses.replace(found, last_active=ago(pj.STALE_IDLE_S + 60))
    assert family.open_work(old, t, T) == (None, None) and family.open_work(found, t, T)[0] == "tests"
    assert family.open_work(dataclasses.replace(found, last_active=""), t, T) == (None, None)
    late = T + timedelta(seconds=pj.BG_CAP_S)  # past the cap the item is closed
    t = pj.StatusTracker().feed(waiting_with_tests() + [da.status(RUN, to_ts(late - timedelta(seconds=5)),
                                                                  "waiting_input", "input needed")])
    assert family.open_work(t.snapshot(late)[RUN], t, late) == (None, None)


def test_a_waiting_subagent_whose_session_exited_shows_no_work():
    events = session() + helper(SUB_A, tests_ago=300) + [da.status(SUB_A, ago(20), "waiting_input", "input needed"),
                                                          da.ended(RUN, ago(10))]
    t = pj.StatusTracker().feed(events)
    found = t.snapshot(T)[SUB_A]
    assert found.status == "waiting_input" and family.open_work(found, t, T) == (None, None)
    # its own work started after the session's end (a resumed session) is still open (its start is the projection's
    # bg_tests_since rule, which does not apply the session's exit: the first-started open item, as on an idle row)
    resumed = events + [bg("bg.started", SUB_A, 5, i=1, parent=RUN)]
    t = pj.StatusTracker().feed(resumed)
    assert family.open_work(t.snapshot(T)[SUB_A], t, T)[0] == "tests"


def notice(sub, seconds_ago, state="finished", parent=RUN):
    """5.2 FN: the parent's bg.notice for its background agent `sub` (as the adapter stores it)."""
    return da._event("bg.notice", kind="claude-code", key=f"notice-{sub}-{seconds_ago}", ts=ago(seconds_ago), run=parent,
                     data={"item": key(sub, 99), "agent_run": sub, "state": state}, source="claude.transcript")


def test_a_finished_notice_takes_the_helper_out_of_the_family_and_its_own_row(  # planner, FE x FN merge
):
    # A's test run (300 s ago) is closed by its "finished" notice 50 s ago: the summary is the one without A's run
    without_a = session() + helper(SUB_A) + helper(SUB_B, tests_ago=100) + worker(SUB_C) + history(SPREAD)
    assert judged(three() + [notice(SUB_A, 50)]) == judged(without_a)
    assert judged(three() + [notice(SUB_A, 50)])["tests_open"] == 1
    # a "waiting" notice closes nothing
    assert judged(three() + [notice(SUB_A, 50, "waiting")]) == judged(three())
    # a waiting helper's own row: its run is gone at the notice, and a run begun after it (a resume) is open again
    events = session() + helper(SUB_A, tests_ago=300) + [da.status(SUB_A, ago(20), "waiting_input", "input needed")]
    t = pj.StatusTracker().feed(events + [notice(SUB_A, 50)])
    assert family.open_work(t.snapshot(T)[SUB_A], t, T) == (None, None)
    t = pj.StatusTracker().feed(events + [notice(SUB_A, 50), bg("bg.started", SUB_A, 30, i=1, parent=RUN)])
    assert family.open_work(t.snapshot(T)[SUB_A], t, T) == ("tests", ago(30))


def scenarios():
    """Idle rows of many kinds of background state (open, ended, stopped, exited, promoted, graced, capped)."""
    return {
        "open": three(),
        "ended": three() + [bg("bg.ended", SUB_A, 20, parent=RUN)],
        "stopped": three() + [bg("bg.ended", RUN, 20, label="agent", i=9, agent_run=SUB_A, how="stop")],
        "notice": three() + [bg("bg.ended", RUN, 20, label="agent", i=9, agent_run=SUB_B, how="notice")],
        # BC's grace: a quiet helper (observed idle: an idle observation is not its own doing) whose completion notice
        # came over an hour ago, its test run closed by that grace; and one still inside it
        "graced": session() + QUIET + [da.status(SUB_A, ago(50), "idle"), bg("bg.ended", RUN, 3700, label="agent",
                                                                               i=9, agent_run=SUB_A, how="notice")],
        "in_grace": session() + QUIET + [da.status(SUB_A, ago(50), "idle"), bg("bg.ended", RUN, 600, label="agent",
                                                                                 i=9, agent_run=SUB_A, how="notice")],
        "exited": three() + [da.ended(RUN, ago(10))],
        "promoted": three() + [da.ended(SUB_A, ago(30), parent=RUN)],
        "own": session() + [bg("bg.started", RUN, 200), bg("bg.started", RUN, 100, label="other", i=1)] +
        history(SPREAD),
        "capped": session() + [bg("bg.started", RUN, pj.BG_CAP_S + 10), da.status(RUN, ago(20), "idle")],
        # a wake-up closes by itself WAIT_MARGIN_S after its own limit (bg_due); one still inside it stays open
        "wakeup": session() + [bg("bg.started", RUN, 600, label="other", wait="wakeup", limit_s=60),
                               bg("bg.started", RUN, 100, label="other", i=1, wait="wakeup", limit_s=60)],
        "wakeup_due": session() + [bg("bg.started", RUN, 600, label="other", wait="wakeup", limit_s=60)],
    }


@pytest.mark.parametrize("name", sorted(scenarios()))
def test_on_idle_rows_the_re_judged_work_is_the_projection_s_own(name):
    t = pj.StatusTracker().feed(scenarios()[name])
    rows = t.snapshot(T)
    idle = [r for r in rows.values() if r.status == "idle" and not r.stale]
    assert idle
    for r in idle:
        assert family._rejudged(r, t, T) == (r.background, r.bg_tests_since), (name, r.run_id)
    if name in ("graced", "in_grace"):  # the helper is idle (observed), its test run closed or not by the grace
        assert rows[SUB_A].status == "idle" and rows[SUB_A].background == (None if name == "graced" else "tests")
    assert any(r.background is not None for r in idle) or name in ("capped", "exited", "graced", "wakeup_due")
    if name.startswith("wakeup"):
        assert rows[RUN].background == ("other" if name == "wakeup" else None)


def test_the_demo_kinds_the_spec_raises():
    def at_(**d):
        return to_ts(T - timedelta(**d))

    run = da.run_id("claude-code", 9100)
    head = [da.started(run, at_(minutes=30), project=ATLAS), da.status(run, at_(minutes=20), "working"),
            da.usage(run, at_(minutes=15), 1)]
    t = pj.StatusTracker().feed(head + da.family_demo_events(run, 9100, at_, "family"))
    rows = t.snapshot(T, relevant_only=True)
    assert family.family_of(run, rows, family.children_of(rows), t, T) == {
        "helpers": 2, "helpers_working": 1, "tests_open": 1, "next_due": at(265), "next_range": None, "over": False}
    t = pj.StatusTracker().feed(head + da.family_demo_events(run, 9100, at_, "waiting-bg"))
    found = t.snapshot(T)[run]
    assert (found.status, family.open_work(found, t, T)) == ("waiting_input", ("tests", at(-35)))


# --- the page, the board's tree and the list agree ------------------------------------------------------------------------------
def view_at(store):
    return api.AgentsView(store.path, clock=lambda: T, local_tz=timezone.utc, load_agents_settings=wn.settings,
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)


def page_rows(live):
    out = {}

    def walk(nodes):
        for n in nodes:
            out[n["run_id"]] = n
            walk(n["children"])

    for g in live["groups"]:
        walk(g["runs"])
    return out


WAITER = da.run_id("claude-code", 7102)  # a session waiting for the user, its own test run open
BUSY = da.run_id("claude-code", 7103)  # a working session, its own test run open


@pytest.fixture
def fe_store(tmp_path):
    events = three() + helper(NESTED, parent=SUB_A, tests_ago=50) + \
        session(WAITER) + [bg("bg.started", WAITER, 200), da.status(WAITER, ago(20), "waiting_input", "input needed")] + \
        session(BUSY) + [bg("bg.started", BUSY, 150), da.status(BUSY, ago(15), "working")]
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    made = collector.Collector(s, {}, settings=wn.settings())
    made._store_batch(hook_ingest._Batch(events))
    yield s, made
    s.close()


def route_rows(made):
    parts = sr.collector_counts(made, made.tracker.snapshot(T, relevant_only=True), T)
    return dict(sr.ranked_rows(parts, []))


def test_the_page_the_tree_and_the_list_agree(fe_store):
    store, made = fe_store
    live = api.live(view_at(store), "full", T)
    page = page_rows(live)
    nodes = {n["run_id"]: n for n in live["tree"]["nodes"]}
    want = {"helpers": 4, "helpers_working": 1, "tests_open": 3, "next_due": at(900),
            "next_range": [at(600), at(1201)], "over": False}
    assert page[RUN]["family"] == nodes[RUN]["family"] == want
    assert all(page[r]["family"] is None for r in page if r != RUN)
    route = route_rows(made)
    assert route[RUN]["family"] == want and all(route[r]["family"] is None for r in route if r != RUN)
    cleaned = tool.clean_agent(route[RUN], route[RUN]["ref"])
    assert cleaned["family"] == want  # the JSON line the editor panel mod reads
    # the rows that are not idle: their own work and estimate, the same on the page and the list
    for run, pill, status in ((WAITER, "waiting", "needs_you"), (BUSY, "working", "working")):
        assert (page[run]["pill"], page[run]["background"]) == (pill, "tests")
        assert page[run]["eta"] is not None and page[run]["eta"] == nodes[run]["eta"] == route[run]["eta"]
        assert (route[run]["status"], route[run]["background"]) == (status, "tests")
    assert route[WAITER]["reason"] == "input" and route[WAITER]["family"] is None
    assert {r: (row["background"], row["eta"]) for r, row in route.items()} == \
        {r: (page[r]["background"], page[r]["eta"]) for r in route}


def test_the_family_is_the_same_at_every_privacy_level(fe_store):
    store, _made = fe_store
    seen = {level: page_rows(api.live(view_at(store), level, T))[RUN]["family"] for level in ("off", "semi", "full")}
    assert seen["off"] == seen["semi"] == seen["full"] is not None


PLANTED = {"helpers": 7, "helpers_working": 2, "tests_open": 1, "next_due": at(60), "next_range": None, "over": False}


def test_the_page_serves_the_family_from_the_shared_function(fe_store, monkeypatch):
    store, _made = fe_store
    monkeypatch.setattr(family, "family_of", lambda run_id, *_a: PLANTED if run_id == WAITER else None)
    live = api.live(view_at(store), "off", T)
    assert page_rows(live)[WAITER]["family"] == PLANTED and page_rows(live)[RUN]["family"] is None
    assert {n["run_id"]: n["family"] for n in live["tree"]["nodes"]}[WAITER] == PLANTED


def test_the_status_route_serves_the_family_from_the_shared_function(fe_store, monkeypatch):
    _store, made = fe_store
    monkeypatch.setattr(family, "family_of", lambda run_id, *_a: PLANTED if run_id == BUSY else None)
    route = route_rows(made)
    assert route[BUSY]["family"] == PLANTED and route[RUN]["family"] is None
    # never on a needs_you row, whatever the function says
    monkeypatch.setattr(family, "family_of", lambda run_id, *_a: PLANTED)
    assert route_rows(made)[WAITER]["family"] is None


def test_both_callers_read_the_shared_background_function(fe_store, monkeypatch):
    store, made = fe_store
    monkeypatch.setattr(family, "open_work", lambda row, *_a: ("other", None) if row is not None and row.run_id == BUSY
                        else (None, None))
    assert page_rows(api.live(view_at(store), "off", T))[BUSY]["background"] == "other"
    route = route_rows(made)
    assert route[BUSY]["background"] == "other" and route[WAITER]["background"] is None


# --- the served shape, the tool's cleaning, its words and table ---------------------------------------------------------------
GOOD = {"helpers": 3, "helpers_working": 1, "tests_open": 2, "next_due": at(480), "next_range": [at(300), at(1200)],
        "over": False}


def cand(**over):
    base = dict(run_id="r", label="x", kind="claude", status="idle", reason=None, seconds=1.0, parent_id=None,
                family=GOOD)
    base.update(over)
    return sr.Candidate(**base)


BAD = [{"extra": 1}, {"helpers": 0}, {"helpers": family.MAX_FAMILY_RUNS + 1}, {"helpers": 2.0}, {"helpers": True},
       {"helpers_working": 4}, {"helpers_working": -1}, {"tests_open": 5}, {"next_due": "soon"},
       {"next_due": "C:\\Users\\someone"}, {"next_range": [at(1200), at(300)]}, {"next_range": [at(300)]},
       {"next_range": "300-1200"}, {"next_due": None}, {"over": 1}, {"over": True},
       {"over": True, "next_due": None, "next_range": None, "tests_open": 0}]


@pytest.mark.parametrize("over", BAD)
def test_a_planted_family_is_served_and_cleaned_as_null(over):
    planted = {**GOOD, **over}
    assert sr.served_family(cand(family=planted)) is None, over
    raw = {**served(), "family": planted}
    assert tool.clean_agent(raw, 0) is None, over  # the tool drops the whole row, as for any bad field


def test_a_good_family_is_served_and_kept_in_any_key_order():
    assert sr.served_family(cand()) == GOOD
    over = {**GOOD, "next_due": None, "next_range": None, "over": True}
    assert sr.served_family(cand(family=over)) == over
    assert sr.served_family(cand(family=dict(sorted(GOOD.items())))) is None  # in process: built in order
    assert sr.served_family(cand(status="needs_you", reason="input")) is None
    # a loop's pending decision: its run is idle and the page shows the line on its idle pill, so the list does too
    assert sr.served_family(cand(status="needs_you", reason="decision")) == GOOD
    assert sr.served_family(cand(family=None)) is None
    for status in ("idle", "your_turn", "stuck", "working"):
        assert sr.served_family(cand(status=status)) == GOOD
    rows = dict(sr.ranked_rows({"agents": (cand(), cand(run_id="s", family={**GOOD, "helpers": 0}))},
                               [{"request_id": "0a1b2c3d-0000-4000-8000-0000000000aa", "template_id": "implementer",
                                 "age_s": 5.0}]))
    assert rows["r"]["family"] == GOOD and rows["s"]["family"] is None
    assert rows["0a1b2c3d-0000-4000-8000-0000000000aa"]["family"] is None
    # the channel sorts the keys: the tool takes any order
    assert tool.clean_agent({**served(), "family": dict(sorted(GOOD.items()))}, 0)["family"] == GOOD


def served(**over):
    base = {"label": "Atlas", "kind": "claude", "status": "idle", "minutes": 3, "reason": None, "ref": 0,
            "parent": None, "background": None, "eta": None, "work_ended_at": None, "work_label": None,
            "family": GOOD}
    base.update(over)
    return base


def test_the_tool_keeps_old_rows_and_a_family_only_off_needs_you_rows():
    assert tool.clean_agent(served(), 0) == served()
    old = served()
    del old["family"]  # a collector from before the field
    assert tool.clean_agent(old, 0) == served(family=None)
    assert tool.clean_agent(served(status="needs_you", reason="input"), 0) is None
    assert tool.clean_agent(served(status="needs_you", reason="decision"), 0)["family"] == GOOD
    assert tool.clean_agent(served(status="needs_you", reason="input", family=None), 0) is not None
    # 5.2 FE: a background on any status is kept (a waiting, working, your_turn or stuck row's own work)
    for status, reason in (("needs_you", "approval"), ("working", None), ("your_turn", None), ("stuck", None)):
        kept = tool.clean_agent(served(status=status, reason=reason, background="tests", family=None), 0)
        assert kept is not None and kept["background"] == "tests"


def test_the_tool_and_the_route_agree_on_the_shape():
    assert tool.FAMILY_KEYS == family.FAMILY_KEYS and tool.MAX_FAMILY_RUNS == family.MAX_FAMILY_RUNS
    assert "family" in tool.ROW_KEYS


NOW_S = T.timestamp()


@pytest.mark.parametrize("given, words", [
    (GOOD, "waiting on 3 helpers, next result in ~8 min (5-20)"),
    ({**GOOD, "next_range": [at(300), at(300)]}, "waiting on 3 helpers, next result in ~8 min"),
    ({**GOOD, "next_range": [at(-10), at(1200)]}, "waiting on 3 helpers, next result in ~8 min (up to 20)"),
    ({**GOOD, "next_range": None}, "waiting on 3 helpers, next result in ~8 min"),
    ({**GOOD, "next_due": at(-30), "next_range": None}, "waiting on 3 helpers, next result in ~1 min"),
    # past the soonest usual time, inside its range: "up to" (never a "~1 min" that stays until the high end)
    ({**GOOD, "next_due": at(-120), "next_range": [at(-300), at(600)]}, "waiting on 3 helpers, next result in up to 10 min"),
    ({**GOOD, "next_due": at(0), "next_range": [at(-300), at(600)]}, "waiting on 3 helpers, next result in up to 10 min"),
    ({**GOOD, "next_due": at(89), "next_range": None}, "waiting on 3 helpers, next result in ~1 min"),
    ({**GOOD, "next_due": at(90), "next_range": None}, "waiting on 3 helpers, next result in ~2 min"),
    ({**GOOD, "helpers": 1, "helpers_working": 0, "tests_open": 1, "next_due": None, "next_range": None,
      "over": True}, "waiting on 1 helper, overdue"),
    ({**GOOD, "next_due": None, "next_range": None}, "waiting on 3 helpers, tests running"),
    ({**GOOD, "tests_open": 0, "next_due": None, "next_range": None}, "waiting on 3 helpers"),
    (None, None)])
def test_the_family_words_at_their_edges(given, words):
    assert tool.family_words(given, NOW_S) == words


def test_the_table_words_the_family_and_a_waiting_row_s_background():
    eta_ = {"started": ago(60), "usual_s": 720, "range_s": None, "runs": 3, "scope": "suite",
            "recent": [[ago(5000), 700], [ago(4000), 720], [ago(3000), 740]]}
    rows = [served(), served(ref=1, status="your_turn", background="tests", eta=eta_, family=None),
            served(ref=2, status="needs_you", reason="input", background="other", family=None),
            served(ref=3, status="working", background="tests", eta=eta_, family=None),
            served(ref=4, background="tests", eta=eta_, family=None)]
    table = tool.agents_table(rows, mark=">", now=NOW_S)
    assert "idle; waiting on 3 helpers, next result in ~8 min (5-20)" in table[1]
    assert "your_turn (tests running, ~11 min left)" in table[2]
    assert "needs_you (background)" in table[3]
    assert table[4].split()[3] == "working" and "tests" not in table[4]  # a working row: the ring only, on the page
    assert "idle (tests running, ~11 min left)" in table[5]


def test_the_json_line_carries_the_family_as_served():
    body = {"ok": True, "counts": {}, "agents": [served(), served(ref=1, family=None)]}
    code, result = tool.via_ingest(b"k", 9999, [], send=lambda *_a: ("ok", 200, body), listing=True)
    assert code == 0
    assert json.loads(tool.render(result, True))["agents"] == body["agents"]


# --- the answer bound ------------------------------------------------------------------------------------------------------------
def test_the_worst_case_answer_with_thirty_families_and_estimates_stays_under_the_bound():
    from tests.test_agents_c3_status import launch as c3_launch
    ids = [str(uuid.UUID(int=i + 1)) for i in range(sr.MAX_IDS)]
    items = []
    for n, _rid in enumerate(ids):
        root = str(uuid.UUID(int=1000 + n * 100))
        items.append(c3_launch(root, "x" * 40, kind="script", findings={"high": 999, "medium": 999, "low": 999},
                               fixed=999, skipped=999, elapsed_s=9999999.9, checks_passed=True, fix_status="reported",
                               verdict="changes", step="y" * 40, outcome="interrupted",
                               commands=[{"check": True, "exit_code": 0}] * 16))
        for k in range(sr.MAX_LAUNCHES + 3):
            items.append(c3_launch(str(uuid.UUID(int=1000 + n * 100 + k + 1)), "z" * 40, parent_launch=root))
    lines = {rid: sr.line_of(items, str(uuid.UUID(int=1000 + n * 100))) for n, rid in enumerate(ids)}
    longest = "W" * 40 + " (" + max(schema.SUBAGENT_TYPES | schema.BUILTIN_AGENT_TYPES, key=len) + ")"
    biggest = {"started": ago(60), "usual_s": sr.MAX_ETA_S - 1, "range_s": [sr.MAX_ETA_S - 2, sr.MAX_ETA_S],
               "runs": eta.LAST_RUNS, "scope": "focused", "recent": [[ago(9000 + i), sr.MAX_ETA_S] for i in range(8)],
               "progress": {"done": eta.MAX_TESTS, "total": eta.MAX_TESTS, "failed": eta.MAX_TESTS,
                            "run_s": sr.MAX_ETA_S, "paced": True}}  # (5.2 TP)
    fam = {"helpers": family.MAX_FAMILY_RUNS, "helpers_working": family.MAX_FAMILY_RUNS,
           "tests_open": family.MAX_FAMILY_RUNS + 1, "next_due": at(60), "next_range": [at(30), at(90)], "over": False}
    cands = tuple(sr.Candidate(f"r{i:03d}", longest, "antigravity", "your_turn", None, 10.0 ** 9,
                               parent_id=f"r{(i + 1) % sr.MAX_CANDIDATES:03d}", background="tests", eta=biggest,
                               work=(ago(5), "tests"), family=fam)
                  for i in range(sr.MAX_CANDIDATES))
    parts = {k: 10 ** 9 for k in ("approval", "input", "failed", "working", "decision", "your_turn", "waiting", "idle")} \
        | {"stuck_ids": frozenset(str(uuid.UUID(int=i)) for i in range(500)), "agents": cands}
    rows = sr.agent_rows(parts, [])
    assert len(rows) == sr.MAX_AGENT_ROWS and all(r["family"] == fam and r["eta"] == biggest for r in rows)
    assert tool.clean_agent(rows[0]) == rows[0]
    body = {"ok": True, "store": "absent", "partial": True, "launcher": True, "counts": sr.board_counts(parts, 10 ** 9),
            "requests": [{"request_id": rid, "state": "launched", "launch_status": "unlisted", "launches": lines[rid]}
                         for rid in ids], "agents": rows}
    size = len(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())
    assert size <= sr.MAX_ANSWER_BYTES < tool.MAX_ANSWER
