"""Stage 5.2 ETA: when a background test run should finish (docs/briefs/s5-2-eta.md).

Synthetic events and transcripts only (tools/demo_agents.py and tests/agents_fixtures.py shapes); no real transcript,
store or settings is read. The clock is injected everywhere (no sleeps). Covers: the history (only real ends, the same
repo, tests only, the newest 8, at least 3), the estimate and its range rule with its exact edges, the first-started
open item, restarts and refolds, the bounds, the page and the status route agreeing (one test per caller), the words
the tool prints at the exact edges, the JSON row the editor panel mod reads, and the privacy test.
"""

import json
from datetime import datetime, timedelta, timezone

import agents_fixtures as fx
import pytest
import wi_n_fixtures as wn

from core.agents import api, collector, eta, hook_ingest, schema
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.adapters import claude_transcript as ct
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.schema import make_run_id
from core.agents.store import Store, to_ts
from tools import agents_status as tool
from tools import demo_agents as da

T = datetime(2026, 11, 27, 12, 0, tzinfo=timezone.utc)
RUN = da.run_id("claude-code", 6100)  # the open run (idle, a background test run going)
SUB = da.run_id("claude-code", 6100, "agent-eta")
ATLAS, BETA = wn.ATLAS, wn.BETA
OPEN = "h:0e0e0e0e0e0e0e0e"


def ago(seconds):
    return to_ts(T - timedelta(seconds=seconds))


def item(run_n: int, i: int) -> str:
    return f"h:{run_n:08x}{i:08x}"


def bg(etype, key, seconds_ago, label="tests", run=RUN, parent=None, **data):
    body = {"item": key} if label is None else {"item": key, "label": label}
    if etype == "bg.started" and label == "tests":
        body["scope"] = "suite"  # (5.2 TL: the adapter says a test item's scope since 1.9.0; one without is no history)
    body.update(data)
    body = {k: v for k, v in body.items() if v is not None}  # (scope=None: an older adapter's start)
    return da._event(etype, kind="claude-code", key=key, ts=ago(seconds_ago), run=run, data=body,
                     source="claude.transcript", parent=parent, link="subagent" if parent else None)


def past(n: int, durations, *, repo=ATLAS, label="tests", first=20 * 3600, ended=True):
    """A finished session in `repo` whose background items took `durations` (s), each started 1000 s after the last,
    each ended by its own stored end (a notice), oldest first."""
    run = da.run_id("claude-code", n)
    events = [da.started(run, ago(first + 600), project=repo)]
    for i, seconds in enumerate(durations):
        start = first - i * 1000
        events += [bg("bg.started", item(n, i), start, label, run=run), bg("bg.ended", item(n, i), start - seconds,
                                                                             label, run=run)]
    if ended:  # the session exits a minute after its last test run ended
        last = min((first - i * 1000 - seconds for i, seconds in enumerate(durations)), default=first)
        events.append(da.ended(run, ago(last - 60)))
    return events


def open_run(elapsed=300, *, run=RUN, repo=ATLAS, key=OPEN):
    """An idle session (its turn ended a minute ago) whose background test run started `elapsed` s ago."""
    return [da.started(run, ago(3600), project=repo), da.status(run, ago(900), "working"), da.prompted(run, ago(880)),
            da.usage(run, ago(90), 1), da.turn_ended(run, ago(60)), da.status(run, ago(58), "idle"),
            bg("bg.started", key, elapsed, run=run)]


def tracker(events) -> pj.StatusTracker:
    return pj.StatusTracker().feed(events)


CORE = ("started", "usual_s", "range_s", "runs")  # the estimate itself (5.2 TL added scope and recent: test_turn_label)


def core(found):
    """The estimate's first four keys (its scope and recent runs are checked in tests/test_turn_label.py)."""
    if found is None:
        return None
    assert list(found) == list(eta.ETA_KEYS) and found["scope"] in eta.SCOPES and len(found["recent"]) == found["runs"]
    return {k: found[k] for k in CORE}


def eta_of(events, now=T, run=RUN):
    t = tracker(events)
    return core(eta.run_eta(t.snapshot(now)[run], t))


# --- the history and the estimate ---------------------------------------------------------------------------------------------
def test_fewer_than_three_finished_runs_give_no_estimate_and_three_give_one():
    assert eta_of(open_run()) is None
    assert eta_of(open_run() + past(5000, [600])) is None
    assert eta_of(open_run() + past(5000, [600, 660])) is None
    assert eta_of(open_run() + past(5000, [600, 660, 720])) == {"started": ago(300), "usual_s": 660, "range_s": None,
                                                                 "runs": 3}


def test_the_median_of_the_last_eight_and_an_older_ninth_is_ignored():
    # nine runs across three sessions; the oldest (by its end) took 5 h and is left out
    events = open_run() + past(4999, [18000], first=40 * 3600) + past(5000, [600, 620], first=30 * 3600) + \
        past(5001, [640, 660, 680]) + past(5002, [700, 720, 740], first=10 * 3600)
    found = eta_of(events)
    assert found["runs"] == 8 and found["usual_s"] == 670  # median of 600..740 (eight values: (660 + 680) / 2)
    assert tracker(events).tests_history()[(ATLAS, "suite")] == (600, 620, 640, 660, 680, 700, 720, 740)


def test_an_even_count_takes_the_mean_of_the_two_middle_runs():
    assert eta.estimate([600, 700, 800, 900]) == {"usual_s": 750, "range_s": None, "runs": 4}


def test_the_range_rule_and_its_exact_edge():
    """Spread: q3 - q1 (inclusive quartiles) MORE than half the median. For three runs that is x3 - x1 > x2."""
    assert eta.estimate([600, 1200, 1800]) == {"usual_s": 1200, "range_s": None, "runs": 3}  # 600 == 600: one number
    assert eta.estimate([600, 1200, 1802]) == {"usual_s": 1200, "range_s": [900, 1501], "runs": 3}  # 601 > 600
    assert eta.estimate([300, 1500, 2700, 2700]) == {"usual_s": 2100, "range_s": [1200, 2700], "runs": 4}


def test_ends_by_cap_staleness_session_exit_or_a_parent_s_stop_are_not_history_and_a_stop_is():
    lost = [
        # a session that exited with its test run open (the exit closes it: no measured end)
        da.started(da.run_id("claude-code", 5100), ago(20 * 3600), project=ATLAS),
        bg("bg.started", item(5100, 0), 19 * 3600, run=da.run_id("claude-code", 5100)),
        da.ended(da.run_id("claude-code", 5100), ago(18 * 3600)),
        # one past the cap and stale (a lost end)
        da.started(da.run_id("claude-code", 5101), ago(20 * 3600), project=ATLAS),
        bg("bg.started", item(5101, 0), 19 * 3600, run=da.run_id("claude-code", 5101)),
        # a subagent whose parent stopped it (its parent's agent item ended, naming it): its own item has no end
        da.started(SUB, ago(20 * 3600), project=ATLAS, parent=RUN, link="subagent"),
        bg("bg.started", item(5102, 0), 19 * 3600, run=SUB, parent=RUN),
        bg("bg.ended", item(5102, 1), 18 * 3600, label="agent", agent_run=SUB),
    ]
    two = open_run() + lost + past(5000, [600, 660])
    assert eta_of(two) is None and tracker(two).tests_history()[(ATLAS, "suite")] == (600, 660)
    # a stop (KillShell: a bg.ended with no label, the start's label kept) is a real end
    stop = [da.started(da.run_id("claude-code", 5103), ago(9 * 3600), project=ATLAS),
            bg("bg.started", item(5103, 0), 8 * 3600, run=da.run_id("claude-code", 5103)),
            bg("bg.ended", item(5103, 0), 8 * 3600 - 900, label=None, run=da.run_id("claude-code", 5103))]
    assert eta_of(two + stop)["runs"] == 3 and tracker(two + stop).tests_history()[(ATLAS, "suite")] == (600, 660, 900)


def test_an_end_that_comes_after_the_view_closed_the_item_is_not_history():
    """Review finding 1: a stored end that arrives after the session's exit, past the cap, or after the parent stopped
    the subagent is a late end, not a measured duration."""
    exited = da.run_id("claude-code", 5100)
    late = [da.started(exited, ago(20 * 3600), project=ATLAS), bg("bg.started", item(5100, 0), 19 * 3600, run=exited),
            da.ended(exited, ago(18 * 3600)), bg("bg.ended", item(5100, 0), 17 * 3600, run=exited)]  # (within the cap)
    capped = past(5101, [pj.BG_CAP_S + 1], ended=False)
    stopped = [da.started(SUB, ago(20 * 3600), project=ATLAS, parent=RUN, link="subagent"),
               bg("bg.started", item(5102, 0), 19 * 3600, run=SUB, parent=RUN),
               bg("bg.ended", item(5102, 1), 18 * 3600, label="agent", agent_run=SUB),
               bg("bg.ended", item(5102, 0), 17 * 3600, run=SUB, parent=RUN)]
    events = open_run() + past(5000, [600, 660]) + late + capped + stopped
    assert sorted(tracker(events).tests_history()[(ATLAS, "suite")]) == [600, 660] and eta_of(events) is None
    # the cap itself still counts; an end before the session's exit counts
    kept = past(5103, [pj.BG_CAP_S]) + past(5104, [700])
    assert sorted(tracker(events + kept).tests_history()[(ATLAS, "suite")]) == [600, 660, 700, pj.BG_CAP_S]


def test_a_copied_run_s_items_count_once():
    """Review finding 2: a fork that copies the records gives a second run with the same items: one test run each."""
    original = past(5000, [600, 660, 720])
    copy = [dict(e, run_id=da.run_id("claude-code", 5001), root_run_id=da.run_id("claude-code", 5001),
                 event_id=e["event_id"][:-4] + "copy") for e in original]
    t = tracker(open_run() + original + copy + past(5002, [900]))
    assert sorted(t.tests_history()[(ATLAS, "suite")]) == [600, 660, 720, 900]


def test_a_start_that_failed_at_once_and_an_end_before_its_start_are_not_history():
    events = open_run() + past(5000, [600, 660]) + past(5001, [eta.MIN_MEASURED_S - 1, -30])
    assert tracker(events).tests_history()[(ATLAS, "suite")] == (600, 660) and eta_of(events) is None
    assert sorted(tracker(open_run() + past(5000, [600, 660]) + past(5001, [eta.MIN_MEASURED_S])).tests_history()[(ATLAS, "suite")]) \
        == [5, 600, 660]  # (exactly the minimum counts)


def test_another_repo_and_other_or_agent_items_never_feed_a_tests_estimate():
    events = open_run() + past(5000, [600, 660, 720], repo=BETA) + past(5001, [600, 660, 720], label="other") + \
        past(5002, [600, 660, 720], label="agent")
    assert eta_of(events) is None
    assert set(tracker(events).tests_history()) == {(BETA, "suite")}
    assert eta_of(events, run=RUN) is None and eta_of(events + past(5003, [60, 70, 80]))["usual_s"] == 70


def test_a_run_with_no_repo_key_gets_no_estimate_and_adds_to_no_history():
    keyless = [e for e in open_run() if e["type"] != "run.started"]
    assert eta_of(keyless + past(5000, [600, 660, 720])) is None
    nameless = past(5001, [600, 660, 720], repo=None)
    assert tracker(nameless).tests_history() == {}


def test_a_subagent_takes_its_parent_s_repo_and_a_launched_run_its_launch_repo():
    sub = [da.started(SUB, ago(500), parent=RUN, link="subagent"), da.turn_ended(SUB, ago(30)),
           bg("bg.started", OPEN, 200, run=SUB, parent=RUN)]
    events = open_run(key="h:0d0d0d0d0d0d0d0d") + sub + past(5000, [600, 660, 720])
    t = tracker(events)
    assert eta.repo_of(t, SUB) == ATLAS
    assert core(eta.run_eta(t.snapshot(T)[SUB], t)) == {"started": ago(200), "usual_s": 660, "range_s": None,
                                                         "runs": 3}
    launch = "0a1b2c3d-0000-4000-8000-00000000e7a1"
    launched = past(5004, [100, 110, 120]) + [da.launched(5004, ago(21 * 3600), launch, project=BETA)]
    t = tracker(launched)
    assert eta.repo_of(t, da.run_id("claude-code", 5004)) == BETA and set(t.tests_history()) == {(BETA, "suite")}
    # a resume that forked: the launch's end on the new session's run names it too
    forked = launched + past(5006, [100, 110, 120]) + [da.launch_ended(5006, ago(3 * 3600), launch)]
    assert eta.repo_of(tracker(forked), da.run_id("claude-code", 5006)) == BETA
    # (review finding 3) whatever order the launch's start and end arrive in
    assert eta.repo_of(tracker(list(reversed(forked))), da.run_id("claude-code", 5006)) == BETA
    # a newer launch with no project shadows the older one, as on the page: the run's own label then
    newer = launched + [da.launched(5004, ago(2 * 3600), "0a1b2c3d-0000-4000-8000-00000000e7a9")]
    assert eta.repo_of(tracker(newer), da.run_id("claude-code", 5004)) == ATLAS
    assert pj.MAX_LAUNCH_PROJECTS == api.MAX_LAUNCHES_KEPT


def test_a_run_s_first_project_label_is_its_repo_as_on_the_page():
    """A resumed run whose later run.started names another project keeps its first one (api's meta project rule)."""
    run = da.run_id("claude-code", 5000)
    t = tracker(past(5000, [600, 660, 720]) + [da.started(run, ago(100), project=BETA)])
    assert eta.repo_of(t, run) == ATLAS and set(t.tests_history()) == {(ATLAS, "suite")}


def test_the_launch_facts_the_tracker_keeps_are_bounded():
    t = pj.StatusTracker()
    for n in range(pj.MAX_LAUNCH_PROJECTS + 20):
        t.feed([da.launched(7000 + n, to_ts(T - timedelta(hours=9) + timedelta(seconds=n)),
                            f"0a1b2c3d-0000-4000-8000-{n:012x}", project=BETA),
                da.launch_ended(9000 + n, to_ts(T - timedelta(hours=8) + timedelta(seconds=n)),
                                f"0a1b2c3d-0000-4000-8000-{n:012x}")])
    assert len(t._launch_projects) == len(t._launches) == len(t._launch_forks) == pj.MAX_LAUNCH_PROJECTS
    assert t.launch_project_of(da.run_id("claude-code", 7000)) == (False, None)  # the oldest went first
    assert t.launch_project_of(da.run_id("claude-code", 7000 + pj.MAX_LAUNCH_PROJECTS + 19)) == (True, BETA)


def test_the_repo_key_is_the_one_the_page_names_a_run_by(tmp_path):
    """eta.repo_of and api._project_of give the same key: own label, a parent's, a launch repo's, none."""
    launch = "0a1b2c3d-0000-4000-8000-00000000e7a2"
    keyless = da.run_id("claude-code", 5005)
    events = open_run() + [da.started(SUB, ago(500), parent=RUN, link="subagent"),
                           bg("bg.started", OPEN, 200, run=SUB, parent=RUN)] + past(5004, [100, 110, 120]) + \
        [da.launched(5004, ago(21 * 3600), launch, project=BETA), da.status(keyless, ago(100), "idle")] + \
        past(5006, [100, 110, 120]) + [da.launch_ended(5006, ago(3 * 3600), launch)]
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    s.append(events, None)
    view = view_at(s)
    api.live(view, "off", T)
    state = view.state()
    for run in (RUN, SUB, da.run_id("claude-code", 5004), keyless, da.run_id("claude-code", 5006)):
        assert eta.repo_of(state.tracker, run) == api._project_of(state, run), run
    assert [eta.repo_of(state.tracker, r) for r in (RUN, SUB, keyless)] == [ATLAS, ATLAS, None]
    assert eta.MAX_INHERIT == api.MAX_INHERIT == sr.MAX_INHERIT
    s.close()


# --- the open run --------------------------------------------------------------------------------------------------------------
def test_with_several_open_test_runs_the_first_started_is_used():
    events = open_run(100) + [bg("bg.started", "h:0c0c0c0c0c0c0c0c", 300), bg("bg.started", "h:0b0b0b0b0b0b0b0b", 500,
                                                                                "other"),
                              bg("bg.started", "h:0a0a0a0a0a0a0a0a", 900), bg("bg.ended", "h:0a0a0a0a0a0a0a0a", 800)]
    events += past(5000, [600, 660, 720])
    assert eta_of(events)["started"] == ago(300)  # not the other work (500), nor the test run that ended (900)


def test_only_an_idle_row_with_a_test_run_open_gets_an_estimate():
    history = past(5000, [600, 660, 720])
    assert eta_of([e for e in open_run() if e["type"] != "bg.started"] + [bg("bg.started", OPEN, 300, "other")] +
                  history) is None
    working = open_run() + [da.status(RUN, ago(10), "working")] + history
    assert eta_of(working) is None
    t = tracker(open_run() + history)
    import dataclasses
    row = t.snapshot(T)[RUN]
    assert eta.run_eta(dataclasses.replace(row, stale=True), t) is None  # stale: the shared rule says no background
    assert eta.run_eta(dataclasses.replace(row, bg_tests_since=None), t) is None
    late = T + timedelta(seconds=pj.BG_CAP_S)  # past the cap the open item is closed: no background, no estimate
    assert eta_of(open_run() + [da.status(RUN, to_ts(late - timedelta(seconds=30)), "idle")] + history, late) is None


def test_the_open_run_s_start_comes_from_the_same_rule_as_its_background():
    """A top-level run's end closes the items it began before (no background, no start); a subagent's end does not."""
    t = tracker(open_run() + [da.ended(RUN, ago(30))] + past(5000, [600, 660, 720]))
    row = t.snapshot(T)[RUN]
    assert (row.background, row.bg_tests_since) == (None, None)
    sub = [da.started(SUB, ago(500), project=ATLAS, parent=RUN, link="subagent"), da.turn_ended(SUB, ago(40)),
           bg("bg.started", OPEN, 200, run=SUB, parent=RUN), da.ended(SUB, ago(35), parent=RUN)]
    t = tracker(open_run(key="h:0d0d0d0d0d0d0d0d") + sub)
    row = t.snapshot(T)[SUB]
    assert (row.status, row.background, row.bg_tests_since) == ("idle", "tests", ago(200))
    # its session's exit closes its work (5.2 BG): the start goes with the background
    exited = tracker(open_run(key="h:0d0d0d0d0d0d0d0d") + sub + [da.ended(RUN, ago(20))]).snapshot(T)[SUB]
    assert (exited.background, exited.bg_tests_since) == (None, None)


# --- restarts, refolds and bounds ----------------------------------------------------------------------------------------------
def mixed():
    return open_run() + past(5000, [600, 660, 720, 2000]) + past(5001, [300, 3000], repo=BETA) + \
        past(5002, [100, 200, 300], label="other")


def test_a_refold_in_chunks_reversed_twice_or_after_a_drop_gives_the_same_estimate():
    events = mixed()
    whole = eta_of(events)
    assert whole == {"started": ago(300), "usual_s": 690, "range_s": [645, 1040], "runs": 4}
    chunked = pj.StatusTracker()
    for i in range(0, len(events), 4):
        chunked.feed(events[i:i + 4])
    assert core(eta.run_eta(chunked.snapshot(T)[RUN], chunked)) == whole
    assert eta_of(list(reversed(events))) == whole and eta_of(events + events) == whole
    chunked.tests_history()
    chunked.drop(da.run_id("claude-code", 5000))
    assert eta.run_eta(chunked.snapshot(T)[RUN], chunked) is None  # dropped: its history went with it (no stale cache)
    chunked.feed([e for e in events if e["run_id"] == da.run_id("claude-code", 5000)])
    assert core(eta.run_eta(chunked.snapshot(T)[RUN], chunked)) == whole


def test_a_restart_rebuilds_the_same_estimate_from_the_store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    made = collector.Collector(s, {}, settings=wn.settings())
    made._store_batch(hook_ingest._Batch(mixed()))
    before = eta.run_eta(made.tracker.snapshot(T)[RUN], made.tracker)
    made.rebuild()  # the collector's restart path: a new tracker from the store
    after = eta.run_eta(made.tracker.snapshot(T)[RUN], made.tracker)
    assert after == before and core(after) == eta_of(mixed())  # (its recent runs too)
    s.close()


def test_the_history_stays_bounded_and_follows_new_runs():
    events = open_run()
    for n in range(40):
        events += past(5000 + n, [600 + n, 600 + n], first=(50 - n) * 3600)
    t = tracker(events)
    history = t.tests_history()
    assert len(history[(ATLAS, "suite")]) == eta.LAST_RUNS == 8
    assert history[(ATLAS, "suite")] == (636, 636, 637, 637, 638, 638, 639, 639)  # the newest eight, by their end
    assert eta.run_eta(t.snapshot(T)[RUN], t)["usual_s"] == 638
    t.feed(past(6000, [3000, 3000, 3000, 3000, 3000], first=3 * 3600))  # newer runs: the cache follows the new event
    assert eta.run_eta(t.snapshot(T)[RUN], t)["usual_s"] == 3000
    assert all(len(v) <= eta.LAST_RUNS for v in t.tests_history().values())


# --- the page and the status route agree ----------------------------------------------------------------------------------------
def view_at(store):
    return api.AgentsView(store.path, clock=lambda: T, local_tz=timezone.utc, load_agents_settings=wn.settings,
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)


def page_etas(live):
    out = {}

    def walk(nodes):
        for n in nodes:
            out[n["run_id"]] = n["eta"]
            walk(n["children"])

    for g in live["groups"]:
        walk(g["runs"])
    return out


@pytest.fixture
def eta_store(tmp_path):
    other = da.run_id("claude-code", 6101)
    fresh = da.run_id("claude-code", 6102)  # a test run in a repo with no history
    events = mixed() + open_run(200, run=other, key="h:0f0f0f0f0f0f0f0f", repo=BETA)
    events += [e for e in open_run(100, run=fresh, key="h:0f0f0f0f0f0f0f01", repo=wn.GAMMA)]
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    made = collector.Collector(s, {}, settings=wn.settings())
    made._store_batch(hook_ingest._Batch(events))
    yield s, made, {"other": other, "fresh": fresh}
    s.close()


def route_etas(made):
    parts = sr.collector_counts(made, made.tracker.snapshot(T, relevant_only=True), T)
    return {r: (row["status"], row["background"], row["eta"]) for r, row in sr.ranked_rows(parts, [])}


def test_the_page_and_the_status_route_agree(eta_store):
    store, made, names = eta_store
    page = page_etas(api.live(view_at(store), "full", T))
    want = {"started": ago(300), "usual_s": 690, "range_s": [645, 1040], "runs": 4}
    assert core(page[RUN]) == want and page[names["fresh"]] is None
    want = page[RUN]  # (with its scope and recent runs: the same everywhere)
    assert page[names["other"]] is None  # BETA has two finished test runs: too few
    route = route_etas(made)
    assert route[RUN] == ("idle", "tests", want)
    assert {r: e for r, (_s, _b, e) in route.items()} == {r: page[r] for r in route}
    detail = api.run_detail(view_at(store), RUN, "full", T)
    assert detail["run"]["eta"] == want
    nodes = {n["run_id"]: n for n in api.live(view_at(store), "full", T)["tree"]["nodes"]}
    assert nodes[RUN]["eta"] == want


def test_the_page_serves_the_estimate_from_the_shared_function(eta_store, monkeypatch):
    """One test per caller: the page's rows and run details come from eta.run_eta (a planted one changes them)."""
    store, _made, _names = eta_store
    planted = {"started": ago(1), "usual_s": 7, "range_s": None, "runs": 3, "scope": "suite",
               "recent": [[ago(90), 6], [ago(60), 7], [ago(30), 8]], "progress": None}  # (5.2 TP: + progress)
    monkeypatch.setattr(eta, "run_eta", lambda row, _t: planted if row.run_id == RUN else None)
    assert page_etas(api.live(view_at(store), "off", T))[RUN] == planted
    assert api.run_detail(view_at(store), RUN, "off", T)["run"]["eta"] == planted


def test_the_status_route_serves_the_estimate_from_the_shared_function(eta_store, monkeypatch):
    _store, made, _names = eta_store
    planted = {"started": ago(1), "usual_s": 7, "range_s": None, "runs": 3, "scope": "suite",
               "recent": [[ago(90), 6], [ago(60), 7], [ago(30), 8]], "progress": None}  # (5.2 TP: + progress)
    monkeypatch.setattr(eta, "run_eta", lambda row, _t: planted if row.run_id == RUN else None)
    assert route_etas(made)[RUN][2] == planted


def test_the_estimate_is_the_same_at_every_privacy_level(eta_store):
    store, _made, _names = eta_store
    seen = {level: page_etas(api.live(view_at(store), level, T))[RUN] for level in ("off", "semi", "full")}
    assert seen["off"] == seen["semi"] == seen["full"] is not None


def test_a_planted_candidate_estimate_is_served_as_null():
    good = {"started": ago(60), "usual_s": 600, "range_s": [300, 900], "runs": 5, "scope": "focused",
            "recent": [[ago(900 - i), 300 + 150 * i] for i in range(5)], "progress": None}

    def cand(**over):
        base = dict(run_id="r", label="x", kind="claude", status="idle", reason=None, seconds=1.0, parent_id=None,
                    background="tests", eta=good)
        base.update(over)
        return sr.Candidate(**base)

    assert sr.served_eta(cand()) == good
    for over in ({"background": "other"}, {"background": None}, {"eta": {**good, "extra": 1}},
                 {"eta": {"usual_s": 600, "started": ago(60), "range_s": None, "runs": 5}},
                 {"eta": {**good, "started": "C:\\Users\\someone"}}, {"eta": {**good, "usual_s": 600.5}},
                 {"eta": {**good, "usual_s": True}}, {"eta": {**good, "runs": 2}}, {"eta": {**good, "runs": 9}},
                 {"eta": {**good, "range_s": [900, 300]}}, {"eta": {**good, "range_s": [700, 900]}},
                 {"eta": {**good, "range_s": [300]}}, {"eta": {**good, "usual_s": sr.MAX_ETA_S + 1}}, {"eta": "soon"}):
        assert sr.served_eta(cand(**over)) is None, over
    rows = dict(sr.ranked_rows({"agents": (cand(), cand(run_id="s", eta={**good, "runs": 1}))},
                               [{"request_id": "0a1b2c3d-0000-4000-8000-0000000000aa", "template_id": "implementer",
                                 "age_s": 5.0}]))
    assert rows["r"]["eta"] == good and rows["s"]["eta"] is None
    assert rows["0a1b2c3d-0000-4000-8000-0000000000aa"]["eta"] is None


# --- privacy ---------------------------------------------------------------------------------------------------------------------
CANARY_CMD = "pytest tests/test_CANARYPATH_secret.py -k CANARYKEYWORD"
CANARY_DESC = "CANARY-DESCRIPTION run the suite"
CANARY_CWD = "C:\\Users\\someone\\CANARYREPO"
CANARIES = (CANARY_CMD, "CANARYPATH", "CANARYKEYWORD", CANARY_DESC, CANARY_CWD, "CANARYREPO", "CANARY-OUT",
            "bCANARYtask")
NOW = fx.BASE + timedelta(seconds=400)


def bg_call(n, t, tool_id):
    block = {"type": "tool_use", "id": tool_id, "name": "Bash",
             "input": {"command": CANARY_CMD, "description": CANARY_DESC, "run_in_background": True}}
    return fx.assistant(n, t, f"msg_01Eta{n:06d}", [block], stop="tool_use", cwd=CANARY_CWD)


def bg_launched(n, t, tool_id, task):
    rec = fx.tool_result(n, t, tool_id, extra_top={"cwd": CANARY_CWD})
    rec["message"]["content"][0]["content"] = (f"Command running in background with ID: {task}. Output is being "
                                               f"written to: C:\\Users\\someone\\CANARY-OUT\\{task}.output")
    rec["toolUseResult"] = {"stdout": "", "stderr": "", "interrupted": False, "isImage": False,
                            "backgroundTaskId": task}
    return rec


def bg_notice(n, t, task):
    text = (f"<task-notification>\n<task-id>{task}</task-id>\n<output-file>C:\\Users\\someone\\CANARY-OUT\\{task}"
            f".output</output-file>\n<status>completed</status>\n<summary>Background command \"{CANARY_DESC}\" "
            f"completed (exit code 0)</summary>\n</task-notification>")
    return fx.envelope("user", n, t, message={"role": "user", "content": text}, cwd=CANARY_CWD)


def test_no_command_description_path_or_id_reaches_the_estimate_or_any_answer(tmp_path):
    """Three finished background test runs and an open one, every text a canary: the answers carry the estimate (a
    time and numbers) and nothing of the commands, their descriptions, the output paths, the task ids or the folder."""
    root = tmp_path / "claude"
    records = [fx.envelope("user", 1, 1, message={"role": "user", "content": "go"}, cwd=CANARY_CWD)]
    n, t = 2, 2
    for i, seconds in enumerate((60, 90, 120)):
        tool_id, task = f"toolu_01EtaRun{i}Aaaaaaaaaaaaaaaa", f"bCANARYtask{i}"
        records += [bg_call(n, t, tool_id), bg_launched(n + 1, t + 1, tool_id, task),
                    bg_notice(n + 2, t + seconds, task)]
        n, t = n + 3, t + seconds + 5
    records += [bg_call(n, t, "toolu_01EtaOpenBbbbbbbbbbbbbbbb"),
                bg_launched(n + 1, t + 1, "toolu_01EtaOpenBbbbbbbbbbbbbbbb", "bCANARYtaskOpen"),
                fx.assistant(n + 2, t + 2, "msg_01EtaEnd", stop="end_turn", cwd=CANARY_CWD)]
    fx.write_jsonl(fx.main_path(root), records)
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    ingest_once(ct.ClaudeTranscriptAdapter(root, Salt.fixed(), clock=lambda: NOW), s, force_flush=True)
    s.close()
    run = make_run_id("claude-code", fx.SESSION)
    view = api.AgentsView(tmp_path / "events.sqlite3", clock=lambda: NOW, local_tz=timezone.utc,
                          load_agents_settings=wn.settings, catch_up_runner=api.run_inline,
                          shadow_runner=api.run_inline)
    live = api.live(view, "off", NOW)
    answers = [live, api.run_detail(view, run, "off", NOW)]
    with Store(tmp_path / "events.sqlite3", Salt.fixed()) as again:
        made = collector.Collector(again, {}, settings=wn.settings())
        made.rebuild()
        parts = sr.collector_counts(made, made.tracker.snapshot(NOW, relevant_only=True), NOW)
        answers.append(sr.StatusService(store_path=None, launcher=lambda: None, counts=lambda: parts,
                                        wall=lambda: NOW.timestamp()).answer([], listing=True))
    found = page_etas(live)[run]
    assert core(found) == {"started": fx.at(t), "usual_s": 90, "range_s": None, "runs": 3}  # the answers carry it...
    assert found["scope"] == "focused" and [s for _e, s in found["recent"]] == [60, 90, 120]  # (5.2 TL)
    assert answers[1]["run"]["eta"] == found and answers[2]["agents"][0]["eta"] == found
    blob = json.dumps(answers)
    for canary in CANARIES:  # ...and nothing else of the run's work
        assert canary not in blob, canary
    assert list(found) == list(eta.ETA_KEYS) and schema.TS_RX.fullmatch(found["started"])
    assert all(type(found[k]) is int for k in ("usual_s", "runs"))


# --- the JSON row the editor panel mod sees (tools/agents_status.py --list --json) -------------------------------------------
GOOD_ETA = {"started": "2026-11-27T11:32:00.000Z", "usual_s": 2400, "range_s": None, "runs": 8, "scope": "suite",
            "recent": [[f"2026-11-27T0{i}:00:00.000Z", 2400] for i in range(8)],
            "progress": None}  # (5.2 TL: + scope, recent; 5.2 TP: + progress)


def served_row(**over):
    base = {"label": "Atlas", "kind": "claude", "status": "idle", "minutes": 3, "reason": None, "ref": 0,
            "parent": None, "background": "tests", "eta": GOOD_ETA, "work_ended_at": None, "work_label": None, "family": None}
    base.update(over)
    return base


def test_the_tool_keeps_a_good_estimate_and_a_row_without_one():
    assert tool.clean_agent(served_row(), 0) == served_row()
    ranged = served_row(eta={**GOOD_ETA, "range_s": [1500, 3000]})
    assert tool.clean_agent(ranged, 0) == ranged
    assert tool.clean_agent(served_row(eta=None), 0)["eta"] is None
    old = served_row()
    del old["eta"]  # a collector from before the field
    assert tool.clean_agent(old, 0) == served_row(eta=None)
    # 5.2 LH: the channel sends the keys sorted (any order is the same estimate; it was dropped before LH)
    assert tool.clean_agent(served_row(eta=dict(sorted(GOOD_ETA.items()))), 0) == served_row()


@pytest.mark.parametrize("over", [
    {"background": "other"}, {"background": None}, {"status": "working", "background": None},
    {"eta": {**GOOD_ETA, "extra": 1}}, {"eta": {k: GOOD_ETA[k] for k in ("usual_s", "started", "range_s")}},
    {"eta": {k: GOOD_ETA[k] for k in ("started", "usual_s", "range_s", "runs", "recent")}},
    {"eta": {**GOOD_ETA, "scope": "tests/x.py"}}, {"eta": {**GOOD_ETA, "recent": GOOD_ETA["recent"][:7]}},
    {"eta": {**GOOD_ETA, "started": "11:32"}}, {"eta": {**GOOD_ETA, "usual_s": -1}},
    {"eta": {**GOOD_ETA, "usual_s": 2400.0}}, {"eta": {**GOOD_ETA, "runs": 2}}, {"eta": {**GOOD_ETA, "runs": 9}},
    {"eta": {**GOOD_ETA, "range_s": [3000, 1500]}}, {"eta": {**GOOD_ETA, "range_s": [2500, 3000]}},
    {"eta": {**GOOD_ETA, "range_s": [1500]}}, {"eta": {**GOOD_ETA, "usual_s": tool.MAX_ETA_S + 1}}, {"eta": "soon"}])
def test_the_tool_drops_a_row_with_a_bad_estimate(over):
    assert tool.clean_agent(served_row(**over), 0) is None


def test_the_tool_the_route_and_the_estimate_agree_on_the_shape():
    assert tool.ETA_KEYS == eta.ETA_KEYS and (tool.ETA_MIN_RUNS, tool.ETA_LAST_RUNS) == (eta.MIN_RUNS, eta.LAST_RUNS)
    assert tool.MAX_ETA_S == sr.MAX_ETA_S and tool.TS_RX.pattern == schema.TS_RX.pattern.strip("^$")
    assert "eta" in tool.ROW_KEYS


def test_the_json_line_carries_the_estimate_as_served():
    body = {"ok": True, "counts": {}, "agents": [served_row(), served_row(ref=1, background="other", eta=None)]}
    code, result = tool.via_ingest(b"k", 9999, [], send=lambda *_a: ("ok", 200, body), listing=True)
    assert code == 0
    line = json.loads(tool.render(result, True))
    assert line["agents"] == body["agents"]
    assert list(line["agents"][0]) == sorted(served_row())  # (the JSON line sorts its keys)


START = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)


def words(usual, spread, elapsed):
    return tool.eta_words({"started": to_ts(START), "usual_s": usual, "range_s": spread, "runs": 8},
                          START.timestamp() + elapsed)


def test_the_words_at_their_exact_edges():
    """5.2 TL: the short words ("~12 min left", "over by 8 min"); tests/test_turn_label.py has the ring."""
    assert words(2400, None, 1680) == "~12 min left"
    assert words(2400, None, 2399) == "~1 min left"  # never "0 min"
    assert words(2400, None, 2400) == "over by 1 min"  # elapsed equal to the usual time
    assert words(2400, None, 9000) == "over by 110 min"
    assert words(2400, None, 2400 - 90) == "~2 min left"  # 1.5 min rounds half up
    assert words(2400, None, -60) == "~40 min left"  # a start in the future counts as now
    assert words(1500, [600, 1500], 0) == "~10-25 min left"
    assert words(1500, [600, 1500], 599) == "~1-15 min left"
    assert words(1500, [600, 1500], 600) == "up to 15 min left"  # at the low end
    assert words(1500, [600, 1500], 1500) == "over by 1 min"  # at the high end
    assert words(1500, [1480, 1500], 0) == "~25 min left"  # the range rounds to one number
    assert tool.eta_words(None, 0) is None and tool.eta_words({"started": "bad"}, 0) is None


def test_the_table_words_the_estimate():
    now = START.timestamp() + 1680
    lines = tool.agents_table([served_row(eta={**GOOD_ETA, "started": to_ts(START)}),
                               served_row(ref=1, label="Beta", eta=None),
                               served_row(ref=2, label="Gamma", background="other", eta=None)], mark=">", now=now)
    assert "idle (tests running, ~12 min left)" in lines[1]
    assert "idle (tests running)" in lines[2] and "idle (background)" in lines[3]


# --- fix round (docs/briefs/s5-2-eta-review.md) ----------------------------------------------------------------------------------
def scoped(n, durations, scope, **kw):
    """past(), each start carrying the adapter's scope."""
    return [dict(e, data={**e["data"], "scope": scope}) if e["type"] == "bg.started" else e
            for e in past(n, durations, **kw)]


def with_scope(events, scope):
    return [dict(e, data={**e["data"], "scope": scope}) if e["type"] == "bg.started" else e for e in events]


def test_focused_runs_and_full_suites_keep_their_own_history():
    """Finding 1: a quick run of one test file and a full suite never share one estimate. 5.2 TL: an older start
    without a scope is no history (tests/test_turn_label.py), and an open one gets no estimate."""
    suites = scoped(5000, [1500, 1560], "suite") + past(5001, [1620]) +         with_scope(past(5005, [45], first=11 * 3600), None)  # (the last without a scope: left out)
    focused = scoped(5002, [40, 45, 50, 55], "focused", first=10 * 3600)
    history = tracker(open_run() + suites + focused).tests_history()
    assert {k: sorted(v) for k, v in history.items()} == {(ATLAS, "suite"): [1500, 1560, 1620],
                                                          (ATLAS, "focused"): [40, 45, 50, 55]}
    assert eta_of(with_scope(open_run(), "suite") + suites + focused)["usual_s"] == 1560
    assert eta_of(with_scope(open_run(), None) + suites + focused) is None  # an open item without a scope: no guess
    assert eta_of(with_scope(open_run(), "focused") + suites + focused) == \
        {"started": ago(300), "usual_s": 48, "range_s": None, "runs": 4}
    assert eta_of(with_scope(open_run(), "focused") + suites) is None  # no focused history: none (never the suite's)


def test_a_stop_or_a_start_that_never_ran_is_not_history_and_a_failed_run_s_notice_is():
    """The planner's decision: a stop is an abandoned run, an "error" end a start that never ran; a completion notice of
    any status counts; an older end without `how` counts as before."""
    def ending(n, how):
        return [dict(e, data={**e["data"], "how": how}) if e["type"] == "bg.ended" and how else e
                for e in past(n, [900])]
    base = past(5000, [600, 660])
    t = tracker(open_run() + base + ending(5001, "stop") + ending(5002, "error"))
    assert t.tests_history()[(ATLAS, "suite")] == (600, 660) and eta.run_eta(t.snapshot(T)[RUN], t) is None
    for how in ("notice", None):
        assert sorted(tracker(base + ending(5003, how)).tests_history()[(ATLAS, "suite")]) == [600, 660, 900], how
    # the earliest end's `how` wins, whatever order the two arrive in
    key = item(5004, 0)
    run = da.run_id("claude-code", 5004)
    two = [da.started(run, ago(9 * 3600), project=ATLAS), bg("bg.started", key, 8 * 3600, run=run),
           bg("bg.ended", key, 8 * 3600 - 700, run=run, how="stop"),  # the earliest end: a stop
           bg("bg.ended", key, 8 * 3600 - 900, run=run, how="notice")]
    for events in (base + two, list(reversed(base + two))):
        assert tracker(events).tests_history()[(ATLAS, "suite")] == (600, 660)


def test_a_subagent_s_end_after_its_session_s_exit_is_a_late_end():
    """Finding 4: a subagent's own item whose end came after the family root (its session) had exited."""
    root = da.run_id("claude-code", 5200)
    sub = da.run_id("claude-code", 5200, "agent-late")
    head = [da.started(root, ago(20 * 3600), project=ATLAS),
            da.started(sub, ago(19 * 3600 + 60), parent=root, link="subagent"),
            bg("bg.started", item(5200, 0), 19 * 3600, run=sub, parent=root)]
    late = head + [da.ended(root, ago(18 * 3600)), bg("bg.ended", item(5200, 0), 17 * 3600, run=sub, parent=root)]
    assert tracker(past(5000, [600, 660]) + late).tests_history()[(ATLAS, "suite")] == (600, 660)
    # an end before the session's exit is a measured run (its repo: the session's)
    kept = head + [bg("bg.ended", item(5200, 0), 18 * 3600 + 600, run=sub, parent=root), da.ended(root, ago(18 * 3600))]
    assert sorted(tracker(past(5000, [600, 660]) + kept).tests_history()[(ATLAS, "suite")]) == [600, 660, 3000]


def test_the_cached_history_is_always_the_one_built_fresh_and_only_events_it_reads_rebuild_it():
    """Finding 3: the tracker keeps the history until an event it reads arrives. After every event of a mixed feed, in
    either order, the cached answer equals one built from scratch; a usage or status event keeps the same object."""
    parent = da.run_id("claude-code", 5000)
    late = [da.started(SUB, ago(20 * 3600), parent=parent, link="subagent"),
            bg("bg.started", item(5300, 0), 19 * 3600, run=SUB, parent=parent),
            bg("bg.ended", item(5300, 0), 19 * 3600 - 800, run=SUB, parent=parent)]
    launch = "0a1b2c3d-0000-4000-8000-00000000e7b1"
    # a session whose exit (fed last, timed before its item's end) makes that end a late one
    exited = da.run_id("claude-code", 5400)
    exit_last = [da.started(exited, ago(20 * 3600), project=ATLAS),
                 bg("bg.started", item(5400, 0), 19 * 3600, run=exited),
                 bg("bg.ended", item(5400, 0), 17 * 3600, run=exited), da.ended(exited, ago(18 * 3600))]
    # a launched session's grandchild: its repo key needs the middle run, first seen on a usage event fed last
    top, middle, child = (da.run_id("claude-code", 5401), da.run_id("claude-code", 5401, "agent-mid"),
                          da.run_id("claude-code", 5401, "agent-low"))
    grand = [da.launched(5401, ago(21 * 3600), "0a1b2c3d-0000-4000-8000-00000000e7b2", project=BETA),
             da.started(child, ago(20 * 3600), parent=middle, link="subagent"),
             bg("bg.started", item(5401, 0), 19 * 3600, run=child, parent=middle),
             bg("bg.ended", item(5401, 0), 19 * 3600 - 500, run=child, parent=middle),
             da.usage(middle, ago(19 * 3600), 1, parent=top)]
    events = mixed() + late + [da.launched(5001, ago(21 * 3600), launch, project=ATLAS)] + \
        scoped(5004, [50, 60, 70], "focused", first=5 * 3600) + exit_last + grand
    for order in (events, list(reversed(events))):
        t = pj.StatusTracker()
        for event in order:
            t.feed([event])
            assert t.tests_history() == eta.build_history(t)
    held = t.tests_history()
    t.feed([da.usage(RUN, ago(30), 5), da.status(RUN, ago(20), "idle")])
    assert t.tests_history() is held  # nothing it reads: no rebuild
    t.feed(past(5005, [3000]))
    assert t.tests_history() is not held and t.tests_history() == eta.build_history(t)


def test_a_prune_rebuilds_the_collector_s_tracker_so_the_history_matches_a_fresh_one(tmp_path, monkeypatch):
    """Finding 5: the collector rebuilds its tracker after a prune removes runs, so the pruned run's items leave the
    history at once (as after a restart)."""
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    made = collector.Collector(s, {}, settings=wn.settings())
    old = past(5003, [700, 800], first=40 * 3600)
    made._store_batch(hook_ingest._Batch(mixed() + old))
    assert sorted(made.tracker.tests_history()[(ATLAS, "suite")]) == [600, 660, 700, 720, 800, 2000]
    monkeypatch.setattr(s, "prune", lambda: Store.prune(s, max_bytes=None, max_age_days=30 / 24, now=T))
    made._next.update(prune=0, checkpoint=float("inf"), summary=float("inf"))
    made._maintenance()
    fresh = pj.StatusTracker().feed(s.iter_events())
    assert made.tracker.tests_history() == fresh.tests_history()
    assert sorted(made.tracker.tests_history()[(ATLAS, "suite")]) == [600, 660, 720, 2000]
    s.close()


# --- the adapter's fixed enums (fix round) -----------------------------------------------------------------------------------
@pytest.mark.parametrize("command, scope", [
    ("pytest -n 6 -q", "suite"), ("pnpm verify", "suite"), ("pytest tests", "suite"), ("go test ./...", "suite"),
    ('MC_TEST_RECORD=0 ".venv\\Scripts\\python.exe" -m pytest -n 6 -q', "suite"), ("npx playwright test", "suite"),
    ("pytest -q -p no:cacheprovider", "suite"), ("cargo test --workspace", "suite"),
    ("timeout 600 pytest -q", "suite"), ("echo x.py; pytest -q", "suite"),
    ("pytest tests/test_eta.py -q", "focused"), ("pytest tests/test_eta.py::test_x", "focused"),
    ("pytest -k eta", "focused"), ("pytest -keta", "focused"), ("python -m pytest C:\\w\\tests\\test_a.py", "focused"),
    ("pnpm exec vitest run src/x.test.tsx", "focused"), ("pnpm exec playwright test e2e/agents-eta.spec.ts", "focused"),
    ('bash -c "pytest tests/test_a.py"', "focused"), ("pytest -q; pytest tests/test_b.py", "suite"),
    ("pytest tests/test_a.py && pnpm exec vitest run src/x.test.tsx", "focused"),
    ("pnpm verify && npx playwright test e2e/a.spec.ts", "suite"),
    ("npx playwright test -c e2e/playwright.config.ts", "suite"), ("vitest run --config vitest.config.ts", "suite"),
    ("pytest --ignore tests/test_slow.py -n 8", "suite"), ("pytest --deselect tests/x.py::t", "suite"),
    ("pytest -q > out.py", "suite"), ("pytest -q 2> err.py", "suite"), ("pytest -q >out.py", "suite"),
    ("pytest -c pytest.ini tests/test_a.py", "focused"), ("pytest --ignore=tests/test_slow.py", "suite"),
    (None, "suite"), ("", "suite"),
])
def test_the_scope_classifier(command, scope):
    assert ct.classify_scope(command) == scope


def test_the_schema_takes_only_the_fixed_scope_and_how():
    run = da.run_id("claude-code", 5000)
    key = "h:0123456789abcdef"
    for scope in ("focused", "suite"):
        schema.validate_event(da._event("bg.started", kind="claude-code", key=key, ts=ago(1), run=run,
                                        data={"item": key, "label": "tests", "scope": scope}, source="claude.transcript"))
    for how in ("notice", "stop", "error"):
        schema.validate_event(da._event("bg.ended", kind="claude-code", key=key, ts=ago(1), run=run,
                                        data={"item": key, "how": how}, source="claude.transcript"))
    for etype, data in (("bg.started", {"item": key, "label": "tests", "scope": "tests/test_x.py"}),
                        ("bg.started", {"item": key, "label": "tests", "scope": 1}),
                        ("bg.ended", {"item": key, "how": "killed by KillShell"}),
                        ("bg.ended", {"item": key, "how": "stop", "status": "failed"})):
        with pytest.raises(schema.SchemaError):
            da._event(etype, kind="claude-code", key=key, ts=ago(1), run=run, data=data, source="claude.transcript")
    assert schema.BG_SCOPE == {"suite", "focused"} and schema.BG_HOW == {"notice", "stop", "error"}


def test_the_adapter_sets_scope_and_how_and_a_command_sent_to_the_background_starts_at_its_call(tmp_path):
    import test_background_work as bw
    stop = {"type": "tool_use", "id": "toolu_01StopEtaEeeeeeeeeeeeeeeeee", "name": "KillShell",
            "input": {"shell_id": "bCANARYtaskB"}}
    bw.write_main(tmp_path, [
        bw.call(2, 2, "toolu_01EtaAaaaaaaaaaaaaaaaaaaa", command="pytest -n 6 -q"),  # a suite, with the flag
        bw.launched(3, 3, "toolu_01EtaAaaaaaaaaaaaaaaaaaaa", "bCANARYtaskA"),
        bw.call(4, 4, "toolu_01EtaBbbbbbbbbbbbbbbbbbbb", background=False),  # focused, sent to the background at 70
        bw.launched(5, 70, "toolu_01EtaBbbbbbbbbbbbbbbbbbbb", "bCANARYtaskB"),
        bw.call(6, 71, "toolu_01EtaCcccccccccccccccccccc", command="pnpm verify"),  # never ran
        bw.launched(7, 72, "toolu_01EtaCcccccccccccccccccccc", None, is_error=True),
        bw.notice(8, 80, "bCANARYtaskA", status="failed"),  # a failed run's notice: still its measured end
        fx.assistant(9, 90, "msg_01EtaStop0009", [stop], stop="tool_use")])
    found = bw.bg_events(bw.events_of(tmp_path))
    starts = [(e["ts"], e["data"]["scope"]) for e in found if e["type"] == "bg.started"]
    assert starts == [(fx.at(2), "suite"), (fx.at(4), "focused"), (fx.at(71), "suite")]  # B: at its call, not at 70
    assert sorted((e["ts"], e["data"]["how"]) for e in found if e["type"] == "bg.ended") == \
        [(fx.at(72), "error"), (fx.at(80), "notice"), (fx.at(90), "stop")]
    blob = json.dumps(found)
    for canary in bw.CANARIES + ("bCANARYtaskA", "bCANARYtaskB"):
        assert canary not in blob, canary
    for e in found:
        assert set(e["data"]) <= {"item", "label", "scope", "how", "agent_run"}


def test_the_cursor_keeps_only_the_call_s_time_and_scope_and_a_later_read_starts_the_item_at_the_call(tmp_path):
    """The call and its result in two reads: the cursor carries [the call's ts, its scope] (no text), and the result
    read later still starts the item at the call."""
    import test_background_work as bw
    bw.write_main(tmp_path, [bw.call(2, 2, "toolu_01EtaDddddddddddddddddddd", background=False)])
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    ingest_once(ct.ClaudeTranscriptAdapter(tmp_path, Salt.fixed(), clock=lambda: bw.NOW), s, force_flush=True)
    extras = [json.loads(row[0]) for row in s._conn.execute("SELECT extra FROM cursors").fetchall()]
    calls = [x["bg_calls"] for x in extras if isinstance(x, dict) and "bg_calls" in x]
    assert [list(c.values()) for c in calls] == [[[fx.at(2), "focused"]]]
    for canary in bw.CANARIES:
        assert canary not in json.dumps(extras), canary
    with open(fx.main_path(tmp_path), "a", encoding="utf-8") as f:
        f.write(json.dumps(bw.launched(3, 70, "toolu_01EtaDddddddddddddddddddd", "bCANARYtaskD")) + "\n")
    ingest_once(ct.ClaudeTranscriptAdapter(tmp_path, Salt.fixed(), clock=lambda: bw.NOW), s, force_flush=True)
    starts = [e for e in s.iter_events() if e["type"] == "bg.started"]
    assert [(e["ts"], e["data"]["scope"]) for e in starts] == [(fx.at(2), "focused")]
    s.close()
    assert ct._bg_calls({"h:0123456789abcdef": [fx.at(2), "focused"], "h:0123456789abcdee": ["pytest x", "focused"],
                         "h:0123456789abcded": [fx.at(2), "tests/x.py"], "toolu_raw": [fx.at(2), None]}) == \
        {"h:0123456789abcdef": [fx.at(2), "focused"]}


@pytest.mark.parametrize("status, how", [("killed", "stop"), ("stopped", "stop"), ("cancelled", "stop"),
                                         ("completed", "notice"), ("failed", "notice")])
def test_a_run_killed_from_the_ui_is_a_stop_and_any_other_ended_status_a_notice(tmp_path, status, how):
    """Review 2, finding 2: a shell killed from Claude Code's own background-task list sends no stop call, only a
    notice with status "killed": that is an abandoned run (how "stop"), not a measured one."""
    import test_background_work as bw
    bw.write_main(tmp_path, [bw.call(2, 2, bw.BASH_ID), bw.launched(3, 3, bw.BASH_ID, bw.TASK), bw.end_turn(4, 4),
                             bw.notice(5, 60, bw.TASK, status=status)])
    ends = bw.bg_events(bw.events_of(tmp_path), "bg.ended")
    assert [(e["ts"], e["data"]["how"]) for e in ends] == [(fx.at(60), how)]
