"""Stage 5.2 TP: a test run's ring shows % done; an overrun shows % over (docs/briefs/s5-2-tp-test-progress.md).

The recorder's live progress file (tools/test_record_pytest.py: Progress) and the views' reader (core/agents/eta.py:
ProgressReader, served as the estimate's `progress` by the page, the status route and the status tool). Synthetic runs
only: a child pytest on a tiny temp project, or a progress file written into a temp checkout; the clock and the writer's
liveness are injected (no sleeps). No real checkout's `.mc/` is read: the module's own reader is off under pytest.
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import children
import pytest
import test_eta as te

from core.agents import api, eta
from core.agents import projections as pj
from core.agents import status_route as sr
from tools import agents_status as tool
from tools import test_record_pytest as plugin

T = te.T
RUN, ATLAS = te.RUN, te.ATLAS
OTHER = te.da.run_id("claude-code", 6150)
ROOT = Path(__file__).resolve().parent.parent
HISTORY = te.past(5000, [600, 660, 720])  # three finished suites in ATLAS: an estimate ("usually 11 min")


def ago(seconds) -> str:
    return te.ago(seconds)


def at_epoch(seconds_ago: float) -> float:
    return (T - timedelta(seconds=seconds_ago)).timestamp()


def body(started_ago=297, updated_ago=2, *, scope="suite", total=5500, done=3410, failed=0, pid=4321, run=None,
         tested_ago="started", moved_ago=None):
    """A progress file as the recorder writes it. tested: when the tests began (default: at the start; None: still
    collecting); moved: when the counts last moved (default: at the last update)."""
    tested = ago(started_ago) if tested_ago == "started" else None if tested_ago is None else ago(tested_ago)
    return {"v": 1, "suite": "pytest", "run": run or "0a1b2c3d-0000-4000-8000-000000000001", "pid": pid,
            "started": ago(started_ago), "tested": tested,
            "moved": ago(updated_ago if moved_ago is None else moved_ago), "updated": ago(updated_ago),
            "scope": scope, "total": total, "done": done, "failed": failed}


def put(checkout: Path, data, name="0a1b2c3d-0000-4000-8000-000000000001") -> Path:
    path = checkout / ".mc" / f"test-progress-{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode("ascii"))
    return path


def reader(*roots, alive=lambda pid: True, clock=None):
    return eta.ProgressReader(roots, clock=clock or (lambda: T.timestamp()), alive=alive)


COUNTS = ("done", "total", "failed")


def served_of(events, rd, run=RUN):
    t = te.tracker(events)
    found = eta.run_eta(t.snapshot(T)[run], t, progress=rd)
    return None if found is None else found["progress"]


def progress_of(events, rd, run=RUN):
    """The counts alone (the pace keys have their own tests)."""
    found = served_of(events, rd, run)
    return None if found is None else {k: found[k] for k in COUNTS}


# --- the reader: a fresh file, stale, a dead writer, two checkouts, missing or malformed ------------------------------------
def test_a_fresh_file_gives_the_open_test_run_its_progress(tmp_path):
    put(tmp_path, body())
    found = served_of(te.open_run(300) + HISTORY, reader(tmp_path))
    assert found == {"done": 3410, "total": 5500, "failed": 0, "run_s": 295, "paced": True}
    assert list(found) == list(eta.PROGRESS_KEYS)


def test_the_progress_is_the_last_key_of_the_estimate_and_null_without_a_file(tmp_path):
    t = te.tracker(te.open_run(300) + HISTORY)
    found = eta.run_eta(t.snapshot(T)[RUN], t, progress=reader(tmp_path))
    assert list(found) == list(eta.ETA_KEYS) and eta.ETA_KEYS[-1] == "progress" and found["progress"] is None


# --- planner fix: progress never rides on the history ----------------------------------------------------------------------
def scopeless_run(elapsed=300):
    """An idle session whose open test item has no scope (an older adapter's start): never any history."""
    return te.open_run(elapsed)[:-1] + [te.bg("bg.started", te.OPEN, elapsed, scope=None)]


def eta_with(events, rd):
    t = te.tracker(events)
    return eta.run_eta(t.snapshot(T)[RUN], t, progress=rd)


@pytest.mark.parametrize("events, scope", [(te.open_run(300), "suite"),
                                           (te.open_run(300) + te.past(5000, [600, 660]), "suite"),
                                           (scopeless_run(300), None)], ids=["first-ever", "two-past-runs", "scope-less"])
def test_a_run_with_no_history_still_shows_its_progress(tmp_path, events, scope):
    put(tmp_path, body())
    found = eta_with(events, reader(tmp_path))
    assert found is not None and list(found) == list(eta.ETA_KEYS)
    assert {k: found[k] for k in ("started", "usual_s", "range_s", "runs", "recent")} == {
        "started": ago(300), "usual_s": None, "range_s": None, "runs": 0, "recent": []}
    assert found["progress"] == {"done": 3410, "total": 5500, "failed": 0, "run_s": 295, "paced": True}
    assert found["scope"] == scope


def test_a_run_with_no_history_and_no_progress_has_no_estimate(tmp_path):
    assert eta_with(te.open_run(300), reader(tmp_path)) is None  # as before: nothing to show


@pytest.mark.parametrize("plant", [dict(updated_ago=eta.PROGRESS_STALE_S + 1, started_ago=400), "dead"])
def test_a_history_less_run_loses_its_progress_by_the_same_rules(tmp_path, plant):
    if plant == "dead":
        put(tmp_path, body())
        rd = reader(tmp_path, alive=lambda pid: False)
    else:
        put(tmp_path, body(**plant))
        rd = reader(tmp_path)
    assert eta_with(te.open_run(300), rd) is None


def test_a_scope_less_item_never_takes_a_file_it_shares_with_another_open_test_run(tmp_path):
    # two open test items (one scope-less) and one file: ambiguous, so neither gets it
    other = te.open_run(290, run=OTHER, key="h:0f0f0f0f0f0f0f0f")
    put(tmp_path, body())
    assert eta_with(scopeless_run(300) + other, reader(tmp_path)) is None


HISTORYLESS = {"started": ago(60), "usual_s": None, "range_s": None, "runs": 0, "scope": None, "recent": [],
               "progress": {"done": 9, "total": 10, "failed": 1, "run_s": 55, "paced": True}}


def test_the_route_and_the_tool_keep_a_history_less_row():
    assert sr.served_eta(cand(HISTORYLESS)) == HISTORYLESS
    assert sr.served_eta(cand({**HISTORYLESS, "scope": "focused"}))["scope"] == "focused"
    wire = json.loads(json.dumps(HISTORYLESS, sort_keys=True))
    assert tool.clean_eta(wire) == HISTORYLESS
    for bad in ({"progress": None}, {"runs": 3}, {"range_s": [1, 2]}, {"recent": [[ago(9000), 60]]}, {"scope": "x"},
                {"progress": {**HISTORYLESS["progress"], "done": 11}}, {"runs": False}):
        assert sr.served_eta(cand({**HISTORYLESS, **bad})) is None, bad
        assert tool.clean_eta({**wire, **bad}) is None, bad


def test_the_tool_says_a_history_less_rows_share_and_pace_never_over():
    now = T.timestamp()
    assert tool.eta_progress(HISTORYLESS, now) == (0.9, False)
    assert tool.eta_words(HISTORYLESS, now) == "under 1 min left"  # 55 x 1 / 9 = 6 s
    slow = {**HISTORYLESS, "progress": {"done": 100, "total": 1000, "failed": 0, "run_s": 600, "paced": True}}
    assert tool.eta_words(slow, now) == "about 90 min left"
    early = {**HISTORYLESS, "progress": {**slow["progress"], "paced": False}}
    assert tool.eta_words(early, now) is None and tool.eta_progress(early, now) == (0.1, False)


def test_a_history_less_row_reaches_the_page_and_the_status_route(tmp_path, monkeypatch):
    put(tmp_path, body(started_ago=297, done=40, total=50, failed=2))
    monkeypatch.setattr(eta, "PROGRESS", reader(tmp_path))
    (tmp_path / "store").mkdir()
    store = te.Store(tmp_path / "store" / "events.sqlite3", te.Salt.fixed())
    made = te.collector.Collector(store, {}, settings=te.wn.settings())
    made._store_batch(te.hook_ingest._Batch(te.open_run(300)))  # a first-ever run: no history at all
    try:
        page = te.page_etas(api.live(te.view_at(store), "off", T))
        assert page[RUN]["usual_s"] is None and page[RUN]["progress"]["done"] == 40
        assert te.route_etas(made)[RUN][2] == page[RUN]
    finally:
        store.close()


def test_a_history_less_run_does_not_upset_its_familys_times(tmp_path):
    from core.agents import family
    assert family._timed(HISTORYLESS) is None


@pytest.mark.parametrize("updated_ago, shown", [(2, True), (eta.PROGRESS_STALE_S, True),
                                                (eta.PROGRESS_STALE_S + 1, False)])
def test_a_file_not_updated_for_longer_than_the_bound_reads_as_null(tmp_path, updated_ago, shown):
    put(tmp_path, body(updated_ago=updated_ago, started_ago=297 if updated_ago < 297 else updated_ago))
    found = progress_of(te.open_run(300) + HISTORY, reader(tmp_path))
    assert (found is not None) is shown


def test_a_file_updated_far_in_the_future_is_a_clock_jump_not_a_live_file(tmp_path):
    put(tmp_path, body(updated_ago=-(eta.PROGRESS_FUTURE_S + 1)))
    assert progress_of(te.open_run(300) + HISTORY, reader(tmp_path)) is None


def test_a_dead_writer_reads_as_null_never_a_frozen_percentage(tmp_path):
    put(tmp_path, body(pid=4321))
    asked = []

    def alive(pid):
        asked.append(pid)
        return False

    assert progress_of(te.open_run(300) + HISTORY, reader(tmp_path, alive=alive)) is None
    assert asked == [4321]


def test_the_real_liveness_check_tells_a_running_writer_from_a_finished_one():
    assert eta._alive(os.getpid()) is True
    gone = children.spawn([sys.executable, "-c", "pass"])
    gone.wait(timeout=60)
    assert eta._alive(gone.pid) is False
    assert eta._alive(2 ** 40) is False  # a pid nothing can have


def test_two_runs_in_two_checkouts_each_take_their_own_file(tmp_path):
    main = tmp_path / "repo"
    side = main / ".claude" / "worktrees" / "agent-x"
    put(main, body(started_ago=297, done=100, total=1000))  # the main checkout's run: started 3 s after RUN's item
    put(side, body(started_ago=237, done=7, total=40, scope="suite",  # the worktree's: 3 s after OTHER's item
                   run="0a1b2c3d-0000-4000-8000-000000000002"), name="0a1b2c3d-0000-4000-8000-000000000002")
    events = te.open_run(300) + te.open_run(240, run=OTHER, key="h:0e0e0e0e0e0e0e01") + HISTORY
    rd = reader(main)
    assert progress_of(events, rd) == {"done": 100, "total": 1000, "failed": 0}
    assert progress_of(events, rd, run=OTHER) == {"done": 7, "total": 40, "failed": 0}


def test_one_file_for_two_close_runs_is_ambiguous_and_shows_on_neither(tmp_path):
    # self-review: a file inside both runs' windows could be either's; a wrong percentage is worse than none
    put(tmp_path, body(started_ago=237))
    events = te.open_run(300) + te.open_run(240, run=OTHER, key="h:0e0e0e0e0e0e0e01") + HISTORY
    assert progress_of(events, reader(tmp_path)) is None
    assert progress_of(events, reader(tmp_path), run=OTHER) is None


def test_two_runs_whose_files_cross_in_time_still_pair_by_start_order(tmp_path):
    # self-review's case: items at 0 s and 3 s, files at 4 s and 10 s: the first file is nearer the second item, but the
    # first run started first, so its file is the first one
    put(tmp_path, body(started_ago=296, done=1, total=10), name="0a1b2c3d-0000-4000-8000-00000000000a")
    put(tmp_path, body(started_ago=290, done=2, total=20), name="0a1b2c3d-0000-4000-8000-00000000000b")
    events = te.open_run(300) + te.open_run(297, run=OTHER, key="h:0e0e0e0e0e0e0e01") + HISTORY
    assert progress_of(events, reader(tmp_path)) == {"done": 1, "total": 10, "failed": 0}
    assert progress_of(events, reader(tmp_path), run=OTHER) == {"done": 2, "total": 20, "failed": 0}


def test_a_foreground_runs_file_beside_the_items_own_makes_it_ambiguous(tmp_path):
    # a run with no background item (a foreground pytest, a terminal's) writes a file too: two files, one item
    put(tmp_path, body(started_ago=297), name="0a1b2c3d-0000-4000-8000-00000000000a")
    put(tmp_path, body(started_ago=250, done=5, total=9), name="0a1b2c3d-0000-4000-8000-00000000000b")
    assert progress_of(te.open_run(300) + HISTORY, reader(tmp_path)) is None


def test_a_file_still_collecting_counts_in_the_group_but_shows_nothing(tmp_path):
    put(tmp_path, body(started_ago=297, total=None, done=0), name="0a1b2c3d-0000-4000-8000-00000000000a")
    put(tmp_path, body(started_ago=237, done=7, total=40), name="0a1b2c3d-0000-4000-8000-00000000000b")
    events = te.open_run(300) + te.open_run(240, run=OTHER, key="h:0e0e0e0e0e0e0e01") + HISTORY
    assert progress_of(events, reader(tmp_path)) is None
    assert progress_of(events, reader(tmp_path), run=OTHER) == {"done": 7, "total": 40, "failed": 0}


def test_leftovers_of_killed_runs_never_crowd_out_the_live_file(tmp_path):
    for i in range(eta.MAX_PROGRESS_FILES + 6):
        old = put(tmp_path, body(started_ago=300 - i % 3, updated_ago=4000), name=f"0a1b2c3d-0000-4000-8000-{i:012d}")
        os.utime(old, (at_epoch(4000), at_epoch(4000)))
    put(tmp_path, body(), name="0a1b2c3d-0000-4000-8000-ffffffffffff")
    rd = reader(tmp_path)
    assert progress_of(te.open_run(300) + HISTORY, rd) == {"done": 3410, "total": 5500, "failed": 0}
    assert rd.stats["refused"] == 0  # skipped unread, not refused


@pytest.mark.skipif(sys.platform != "win32", reason="a junction is a Windows folder link")
@pytest.mark.machine_dependent("a junction made by a non-admin user cannot be followed in the spare PC's ssh session (Windows error 448)")
def test_a_junctioned_mc_folder_is_never_read(tmp_path):
    import _winapi
    elsewhere = tmp_path / "elsewhere"
    put(elsewhere, body())
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    _winapi.CreateJunction(str(elsewhere / ".mc"), str(checkout / ".mc"))
    assert (checkout / ".mc").exists()
    assert progress_of(te.open_run(300) + HISTORY, reader(checkout)) is None
    trees = tmp_path / "trees"
    put(trees / "agent-1", body())  # a plain worktree folder with a live file, behind a junctioned worktrees folder
    side = tmp_path / "repo2"
    (side / ".claude").mkdir(parents=True)
    _winapi.CreateJunction(str(trees), str(side / ".claude" / "worktrees"))
    assert (side / ".claude" / "worktrees" / "agent-1" / ".mc").is_dir()
    assert progress_of(te.open_run(300) + HISTORY, reader(side)) is None  # a junctioned worktrees folder too
    plain = tmp_path / "repo3"
    put(plain / ".claude" / "worktrees" / "agent-1", body())  # the same layout, no junction: read
    assert progress_of(te.open_run(300) + HISTORY, reader(plain)) is not None


def test_a_file_outside_its_own_items_window_breaks_the_group(tmp_path):
    # counts match and both files fall in the group's span, but the second run's file started before its item
    put(tmp_path, body(started_ago=295), name="0a1b2c3d-0000-4000-8000-00000000000a")
    put(tmp_path, body(started_ago=290, done=2, total=20), name="0a1b2c3d-0000-4000-8000-00000000000b")
    events = te.open_run(300) + te.open_run(200, run=OTHER, key="h:0e0e0e0e0e0e0e01") + HISTORY
    assert progress_of(events, reader(tmp_path)) is None
    assert progress_of(events, reader(tmp_path), run=OTHER) is None


@pytest.mark.parametrize("started_after, shown", [(-eta.PROGRESS_EARLY_S, True), (-eta.PROGRESS_EARLY_S - 1, False),
                                                  (eta.PROGRESS_LATE_S, True), (eta.PROGRESS_LATE_S + 1, False)])
def test_the_file_must_start_inside_the_items_window(tmp_path, started_after, shown):
    put(tmp_path, body(started_ago=300 - started_after, updated_ago=0))
    found = progress_of(te.open_run(300) + HISTORY, reader(tmp_path))
    assert (found is not None) is shown


def test_two_files_in_one_items_window_are_ambiguous(tmp_path):
    put(tmp_path, body(started_ago=200, done=1, total=2), name="0a1b2c3d-0000-4000-8000-00000000000a")  # 100 s after
    put(tmp_path, body(started_ago=297, done=3, total=4), name="0a1b2c3d-0000-4000-8000-00000000000b")  # 3 s after
    assert progress_of(te.open_run(300) + HISTORY, reader(tmp_path)) is None


def test_a_focused_item_takes_a_focused_runs_file(tmp_path):
    put(tmp_path, body(scope="focused", done=4, total=9))
    run = te.da.run_id("claude-code", 5100)
    events = [te.da.started(run, ago(20 * 3600 + 600), project=ATLAS)]
    for i, seconds in enumerate((60, 70, 80)):  # three finished focused runs in ATLAS
        start = 20 * 3600 - i * 1000
        events += [te.bg("bg.started", te.item(5100, i), start, run=run, scope="focused"),
                   te.bg("bg.ended", te.item(5100, i), start - seconds, run=run)]
    opened = te.open_run(300)
    opened[-1] = te.bg("bg.started", te.OPEN, 300, scope="focused")
    assert progress_of(opened + events, reader(tmp_path)) == {"done": 4, "total": 9, "failed": 0}


def test_a_focused_runs_file_never_joins_a_full_suites_item(tmp_path):
    put(tmp_path, body(scope="focused"))
    assert progress_of(te.open_run(300) + HISTORY, reader(tmp_path)) is None


@pytest.mark.parametrize("total", [None, 0])
def test_before_collection_ends_there_is_no_progress(tmp_path, total):
    put(tmp_path, body(total=total, done=0))
    assert progress_of(te.open_run(300) + HISTORY, reader(tmp_path)) is None


def test_a_missing_folder_or_file_is_null_never_an_error(tmp_path):
    assert progress_of(te.open_run(300) + HISTORY, reader(tmp_path / "nowhere")) is None
    (tmp_path / ".mc").mkdir()
    assert progress_of(te.open_run(300) + HISTORY, reader(tmp_path)) is None


@pytest.mark.parametrize("data", [
    b"{not json", b"\xff\xfe", b"[]", json.dumps({**body(), "name": "tests/test_x.py::test_y"}).encode(),
    json.dumps({k: v for k, v in body().items() if k != "pid"}).encode(), json.dumps({**body(), "v": 2}).encode(),
    json.dumps({**body(), "suite": "vitest"}).encode(), json.dumps({**body(), "scope": "all"}).encode(),
    json.dumps({**body(), "done": 5501}).encode(), json.dumps({**body(), "failed": 5501}).encode(),
    json.dumps({**body(), "done": -1}).encode(), json.dumps({**body(), "done": 1.5}).encode(),
    json.dumps({**body(), "total": True}).encode(), json.dumps({**body(), "pid": 0}).encode(),
    json.dumps({**body(), "total": eta.MAX_TESTS + 1, "done": 0}).encode(),
    json.dumps({**body(), "started": "C:\\Users\\someone"}).encode(),
    json.dumps({**body(), "updated": ago(400)}).encode(),  # updated before it started
    (json.dumps(body()) + " " * eta.MAX_PROGRESS_BYTES).encode(),  # valid, but too big: refused unread
])
def test_a_malformed_file_is_null_never_an_error(tmp_path, data):
    put(tmp_path, data)
    rd = reader(tmp_path)
    assert progress_of(te.open_run(300) + HISTORY, rd) is None
    assert rd.stats["refused"] == 1


def test_a_file_whose_name_is_not_the_recorders_is_never_read(tmp_path):
    put(tmp_path, body(), name="notes")
    rd = reader(tmp_path)
    assert progress_of(te.open_run(300) + HISTORY, rd) is None and rd.stats["refused"] == 0


def test_the_folders_are_listed_at_most_every_scan_interval(tmp_path):
    now = [T.timestamp()]
    rd = reader(tmp_path, clock=lambda: now[0])
    events = te.open_run(300) + HISTORY
    assert progress_of(events, rd) is None
    put(tmp_path, body())
    now[0] += eta.PROGRESS_SCAN_S - 0.5
    assert progress_of(events, rd) is None and rd.stats["scans"] == 1  # still the last listing
    now[0] += 1
    assert progress_of(events, rd) is not None and rd.stats["scans"] == 2
    now[0] -= 60  # a clock that went back lists again rather than trusting an old listing
    rd.files()
    assert rd.stats["scans"] == 3


def test_the_main_checkout_of_a_side_session_worktree_is_its_project_root(tmp_path):
    root = tmp_path / "Repo"
    assert eta.main_checkout(root / ".claude" / "worktrees" / "agent-1") == root
    assert eta.main_checkout(root / ".Claude" / "Worktrees" / "agent-1") == root  # (Windows folds case)
    assert eta.main_checkout(root) == root
    assert eta.main_checkout(root / "worktrees" / "x") == root / "worktrees" / "x"


def test_the_default_reader_is_off_under_pytest_and_watches_this_checkout(monkeypatch):
    assert "PYTEST_CURRENT_TEST" in os.environ and eta._default_active() is False
    assert eta.PROGRESS.files() == []  # this suite's own live file never joins a test's synthetic item
    assert eta.PROGRESS.roots == (eta.main_checkout(eta.CODE_ROOT),)
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    assert eta.PROGRESS.active() is True


def test_the_recorder_and_the_reader_agree_on_the_file():
    assert plugin.PROGRESS_VERSION == eta.PROGRESS_VERSION and plugin.SUITE == eta.PROGRESS_SUITE
    assert eta.PROGRESS_NAME_RX.fullmatch(f"{plugin.PROGRESS_PREFIX}{plugin.Progress(Path('.'), 'suite').run}.json")
    assert plugin.RECORD_DIR == eta.PROGRESS_DIR and (plugin.SCOPE_SUITE, plugin.SCOPE_FOCUSED) == eta.SCOPES


def test_what_the_recorder_writes_is_what_the_reader_takes(tmp_path):
    clock = [datetime.now(timezone.utc)]
    writer = plugin.Progress(tmp_path, "suite", now=lambda: clock[0])
    writer.pytest_sessionstart(None)
    writer.total = 12
    writer.done = 5
    writer.flush(force=True)
    facts = eta.parse_progress(writer.path.read_bytes())
    assert facts is not None and (facts["total"], facts["done"], facts["failed"], facts["pid"]) == (12, 5, 0, os.getpid())



# --- the run's own pace (the user, 2026-12-01): a floor of share done and seconds measured ---------------------------------
@pytest.mark.parametrize("started_ago, updated_ago, done, run_s, want", [
    (297, 2, 3410, 295, True),  # well past the floor
    (32, 2, 275, 30, True),  # exactly 5% and exactly 30 s: paced
    (31, 2, 275, 29, False),  # 1 s short
    (40, 2, 274, 38, False),  # one test short of 5%
    (297, 2, 0, 295, False),  # nothing finished yet: no rate at all
])
def test_the_counts_time_the_rest_only_past_the_floor(tmp_path, started_ago, updated_ago, done, run_s, want):
    put(tmp_path, body(started_ago=started_ago, updated_ago=updated_ago, done=done))
    found = served_of(te.open_run(max(started_ago, 33)) + HISTORY, reader(tmp_path))
    assert found is not None and (found["run_s"], found["paced"]) == (run_s, want)
    assert eta.paced(done, 5500, run_s) is want


def test_the_measured_seconds_end_at_the_last_update_not_now(tmp_path):
    # a run between two writes: the rate is done over the time those counts took, never over a clock still ticking
    put(tmp_path, body(started_ago=300, updated_ago=60, done=1000))
    found = served_of(te.open_run(300) + HISTORY, reader(tmp_path))
    assert found is not None and found["run_s"] == 240


def test_a_stalled_run_drops_to_unknown_never_a_frozen_pace(tmp_path):
    put(tmp_path, body(started_ago=600, updated_ago=eta.PROGRESS_STALE_S + 1, done=3000))
    assert served_of(te.open_run(600) + HISTORY, reader(tmp_path)) is None
    put(tmp_path, body(started_ago=600, updated_ago=eta.PROGRESS_STALE_S - 1, done=3000))
    found = served_of(te.open_run(600) + HISTORY, reader(tmp_path))
    assert found is not None and found["paced"] is True



def test_start_up_and_collection_are_not_test_time(tmp_path):
    # self-review: a long collection (or xdist's workers starting) before the first test is not part of the rate
    put(tmp_path, body(started_ago=297, tested_ago=27, done=3410))
    found = served_of(te.open_run(300) + HISTORY, reader(tmp_path))
    assert found is not None and (found["run_s"], found["paced"]) == (25, False)  # 25 s of tests: under the floor
    put(tmp_path, body(started_ago=297, tested_ago=None, done=0, total=None))
    assert served_of(te.open_run(300) + HISTORY, reader(tmp_path)) is None  # still collecting: no counts at all


def test_counts_that_stop_moving_lose_their_pace_but_keep_the_ring(tmp_path):
    # self-review: the heartbeat keeps a long test's file fresh; counts unmoved past PACE_STALL_S time nothing
    put(tmp_path, body(started_ago=600, updated_ago=2, moved_ago=eta.PACE_STALL_S + 1, done=3000))
    found = served_of(te.open_run(600) + HISTORY, reader(tmp_path))
    assert found is not None and found["done"] == 3000 and found["paced"] is False
    put(tmp_path, body(started_ago=600, updated_ago=2, moved_ago=eta.PACE_STALL_S - 1, done=3000))
    found = served_of(te.open_run(600) + HISTORY, reader(tmp_path))
    assert found is not None and found["paced"] is True and found["run_s"] == 600 - eta.PACE_STALL_S + 1


@pytest.mark.parametrize("change", [{"moved": ago(1)}, {"moved": ago(400)}, {"tested": ago(400)}, {"tested": ago(1)},
                                    {"tested": 5}, {"moved": None}])
def test_a_file_whose_times_cross_is_refused(tmp_path, change):
    # moved between started and updated; tested (when known) between started and moved
    put(tmp_path, {**body(started_ago=297, updated_ago=2, moved_ago=10), **change})
    assert served_of(te.open_run(300) + HISTORY, reader(tmp_path)) is None

# --- the route, the tool and the page agree --------------------------------------------------------------------------------
def test_the_page_and_the_status_route_serve_the_same_progress(tmp_path, monkeypatch):
    put(tmp_path, body(started_ago=297, done=40, total=50, failed=2))
    monkeypatch.setattr(eta, "PROGRESS", reader(tmp_path))
    (tmp_path / "store").mkdir()
    store = te.Store(tmp_path / "store" / "events.sqlite3", te.Salt.fixed())
    made = te.collector.Collector(store, {}, settings=te.wn.settings())
    made._store_batch(te.hook_ingest._Batch(te.mixed()))
    try:
        page = te.page_etas(api.live(te.view_at(store), "off", T))
        assert page[RUN]["progress"] == {"done": 40, "total": 50, "failed": 2, "run_s": 295, "paced": True}
        assert api.run_detail(te.view_at(store), RUN, "off", T)["run"]["eta"]["progress"] == page[RUN]["progress"]
        assert te.route_etas(made)[RUN][2]["progress"] == page[RUN]["progress"]
    finally:
        store.close()


GOOD = {"started": ago(60), "usual_s": 600, "range_s": None, "runs": 3, "scope": "suite",
        "recent": [[ago(5000), 590], [ago(4000), 600], [ago(3000), 610]], "progress": {"done": 9, "total": 10,
                                                                                         "failed": 1, "run_s": 55,
                                                                                         "paced": True}}
P = GOOD["progress"]


def cand(found):
    return sr.Candidate(run_id="r", label="x", kind="claude", status="idle", reason=None, seconds=1.0, parent_id=None,
                        background="tests", eta=found)


@pytest.mark.parametrize("bad", [
    {**P, "done": 11}, {**P, "failed": 11}, {**P, "done": 0, "total": 0, "failed": 0, "paced": False},
    {**P, "done": 9.0}, {**P, "done": True}, {"done": 1, "total": 10, "failed": 0},
    {**P, "name": "x"}, dict(reversed(list(P.items()))),  # (out of order)
    {**P, "total": eta.MAX_TESTS + 1}, {**P, "run_s": -1}, {**P, "run_s": 55.0}, {**P, "run_s": sr.MAX_ETA_S + 1},
    {**P, "paced": 1}, {**P, "paced": None}, {**P, "run_s": 29, "paced": True}, {**P, "done": 0, "paced": True},
    "62%", [1, 10, 0]])
def test_a_planted_progress_is_served_as_null_and_the_estimate_kept(bad):
    assert sr.served_eta(cand({**GOOD, "progress": {**P, "paced": False}}))["progress"]["paced"] is False  # (stalled)
    assert sr.served_eta(cand(GOOD)) == GOOD
    assert sr.served_eta(cand({**GOOD, "progress": bad})) == {**GOOD, "progress": None}


def test_the_tool_keeps_the_progress_in_any_order_and_an_older_collectors_estimate():
    wire = json.loads(json.dumps(GOOD, sort_keys=True))
    assert tool.clean_eta(wire) == GOOD
    assert tool.clean_eta({**wire, "progress": dict(reversed(list(P.items())))}) == GOOD  # the channel sorts
    before = {k: v for k, v in wire.items() if k != "progress"}  # a collector from before TP
    assert tool.clean_eta(before) == {**GOOD, "progress": None}
    for bad in ({**P, "done": 11}, {**P, "run_s": -1}, {**P, "paced": 1}, {"done": 9, "total": 10, "failed": 1}):
        assert tool.clean_eta({**wire, "progress": bad}) == {**GOOD, "progress": None}
    assert tool.PROGRESS_KEYS == eta.PROGRESS_KEYS and tool.MAX_TESTS == eta.MAX_TESTS


def test_the_tool_says_the_pages_pace_words_never_over_while_the_run_moves():
    # the page's half-speed case (progress.test.tsx HALF_SPEED): 48 min in, usual 40, half done
    now = T.timestamp()
    half = {"started": ago(48 * 60), "usual_s": 2400, "range_s": None, "runs": 8, "scope": "suite", "recent": [],
            "progress": {"done": 2750, "total": 5500, "failed": 0, "run_s": 48 * 60, "paced": True}}
    assert tool.eta_words(half, now) == "about 48 min left"
    assert tool.eta_words({**half, "progress": {**half["progress"], "paced": False}}, now) == "over by 8 min"
    assert tool.eta_words({**half, "progress": None}, now) == "over by 8 min"
    assert tool.eta_words({**half, "progress": {**half["progress"], "done": 5500}}, now) == "under 1 min left"
    assert tool.eta_words({**half, "progress": {**half["progress"], "done": 0}}, now) == "over by 8 min"


def test_the_tool_still_drops_an_estimate_with_an_unknown_key():
    assert tool.clean_eta({**GOOD, "percent": 90}) is None


# --- the recorder's progress writer: unit rules --------------------------------------------------------------------------
class Report:
    def __init__(self, nodeid, when, outcome):
        self.nodeid, self.when = nodeid, when
        self.failed, self.passed, self.skipped = outcome == "failed", outcome == "passed", outcome == "skipped"


def test_a_test_is_done_at_its_teardown_and_failed_once_whatever_phase_failed(tmp_path):
    writes = []
    p = plugin.Progress(tmp_path, "suite", write=lambda path, b: writes.append(b), every_s=0)
    for nodeid, phases in (("a", ("passed", "passed", "passed")), ("b", ("passed", "failed", "failed")),
                           ("c", ("failed", None, "passed")), ("d", ("skipped", None, "passed"))):
        for when, outcome in zip(("setup", "call", "teardown"), phases):
            if outcome is not None:
                p.pytest_runtest_logreport(Report(nodeid, when, outcome))
    assert (p.done, len(p.failed_ids)) == (4, 2)
    assert writes[-1]["done"] == 4 and writes[-1]["failed"] == 2
    assert not any(n in json.dumps(w) for w in writes for n in ('"b"', '"c"'))


def test_the_recorder_says_when_the_tests_began_and_when_the_counts_last_moved(tmp_path):
    clock = [datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)]
    writes = []
    p = plugin.Progress(tmp_path, "suite", now=lambda: clock[0], write=lambda path, b: writes.append(dict(b)), every_s=0)
    p.pytest_sessionstart(None)
    assert (writes[-1]["tested"], writes[-1]["moved"]) == (None, writes[-1]["started"])  # collecting
    clock[0] += timedelta(seconds=20)
    p.pytest_collection_finish(type("S", (), {"items": [1, 2, 3]})())
    assert writes[-1]["tested"] == writes[-1]["moved"] == plugin.utc_iso_ms(clock[0])
    clock[0] += timedelta(seconds=7)
    p.pytest_runtest_logreport(Report("a", "teardown", "passed"))
    assert writes[-1]["moved"] == plugin.utc_iso_ms(clock[0])
    assert writes[-1]["tested"] == plugin.utc_iso_ms(clock[0] - timedelta(seconds=7))
    facts = eta.parse_progress(json.dumps(writes[-1]).encode("ascii"))
    assert facts is not None and facts["moved"] - facts["tested"] == 7


def test_the_xdist_controller_says_when_the_tests_began(tmp_path):
    writes = []
    p = plugin.Progress(tmp_path, "suite", write=lambda path, b: writes.append(dict(b)), every_s=0)
    p.pytest_sessionstart(None)
    p.pytest_xdist_node_collection_finished(None, ["a", "b"])
    assert writes[-1]["tested"] is not None and writes[-1]["total"] == 2


def test_the_heartbeat_rewrites_the_file_during_a_long_test_and_stops_at_the_end(tmp_path):
    writes = []
    p = plugin.Progress(tmp_path, "suite", write=lambda path, b: writes.append(dict(b)), beat_s=0.02)
    p.pytest_sessionstart(None)
    deadline = time.monotonic() + 5
    while len(writes) < 4 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(writes) >= 4 and {w["done"] for w in writes} == {0}  # no test finished: fresh, counts unmoved
    p.pytest_sessionfinish(None, 0)
    assert p.beat is not None and not p.beat.is_alive()
    count = len(writes)
    time.sleep(0.1)
    assert len(writes) == count  # nothing after the end (the file is gone)


def test_a_real_run_has_its_heartbeat(tmp_path):
    registered = {}
    manager = type("M", (), {"register": lambda self, obj, name: registered.__setitem__(name, obj)})()
    option = type("O", (), {"collectonly": False, "keyword": ""})()
    config = type("C", (), {"rootpath": tmp_path, "args": [], "option": option, "pluginmanager": manager})()
    plugin.pytest_configure(config)
    assert registered["mc-test-progress"].beat_s == plugin.PROGRESS_EVERY_S


def test_writes_come_at_most_every_five_seconds_and_when_collection_ends(tmp_path):
    clock = [100.0]
    writes = []
    p = plugin.Progress(tmp_path, "suite", mono=lambda: clock[0], write=lambda path, b: writes.append(dict(b)))
    assert p.every_s == plugin.PROGRESS_EVERY_S == 5.0
    p.pytest_sessionstart(None)
    assert len(writes) == 1 and writes[0]["total"] is None
    for step in (1.0, 2.0, 1.9):  # 4.9 s of reports: no write
        clock[0] += step
        p.pytest_runtest_logreport(Report("x", "teardown", "passed"))
    assert len(writes) == 1
    clock[0] += 0.1  # 5.0 s after the last write
    p.pytest_runtest_logreport(Report("x", "teardown", "passed"))
    assert len(writes) == 2 and writes[1]["done"] == 4

    class Session:
        items = [1, 2, 3]

    p.pytest_collection_finish(Session())  # forced, whatever the interval
    assert len(writes) == 3 and writes[2]["total"] == 3


def test_under_xdist_the_first_workers_collection_gives_the_total(tmp_path):
    writes = []
    p = plugin.Progress(tmp_path, "suite", write=lambda path, b: writes.append(dict(b)))

    class Empty:
        items = []

    p.pytest_collection_finish(Empty())  # the controller collects nothing
    assert p.total is None and writes == []
    p.pytest_xdist_node_collection_finished(None, ["a", "b", "c"])
    p.pytest_xdist_node_collection_finished(None, ["a", "b"])  # a second worker: the first one's count stays
    assert p.total == 3 and [w["total"] for w in writes] == [3]


def test_a_write_failure_warns_once_without_a_path_and_later_writes_still_try(tmp_path, capsys):
    tries = []

    def failing(path, b):
        tries.append(1)
        raise PermissionError(f"denied: {path}")

    p = plugin.Progress(tmp_path, "suite", write=failing, every_s=0)
    for _ in range(3):
        p.flush()
    err = capsys.readouterr().err
    assert err == "test progress: not written (PermissionError)\n" and len(tries) == 3
    assert str(tmp_path) not in err


def test_a_run_start_removes_this_checkouts_leftovers_older_than_an_hour(tmp_path):
    folder = tmp_path / ".mc"
    folder.mkdir()
    old = folder / "test-progress-0a1b2c3d-0000-4000-8000-000000000001.json"
    recent = folder / "test-progress-0a1b2c3d-0000-4000-8000-000000000002.json"
    other = folder / "test-runs.jsonl"
    for path in (old, recent, other):
        path.write_text("{}")
    long_ago = time.time() - plugin.LEFTOVER_S - 60
    os.utime(old, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))
    p = plugin.Progress(tmp_path, "suite", write=lambda path, b: None)
    p.pytest_sessionstart(None)
    assert sorted(x.name for x in folder.iterdir()) == sorted([recent.name, other.name])  # the record is never touched


def test_the_end_of_run_removal_is_tried_again_while_a_reader_holds_the_file(tmp_path, monkeypatch, capsys):
    p = plugin.Progress(tmp_path, "suite", every_s=0)
    p.flush(force=True)
    real, tries = Path.unlink, []

    def held(self, *a, **k):
        tries.append(1)
        if len(tries) < plugin.UNLINK_TRIES:
            raise PermissionError("held by a reader")
        return real(self, *a, **k)

    monkeypatch.setattr(plugin.time, "sleep", lambda s: None)
    monkeypatch.setattr(Path, "unlink", held)
    p.pytest_sessionfinish(None, 0)
    assert len(tries) == plugin.UNLINK_TRIES and not p.path.exists() and capsys.readouterr().err == ""


@pytest.mark.skipif(sys.platform != "win32", reason="Windows refuses to replace or remove a file another handle holds")
def test_a_real_reader_holding_the_file_never_fails_the_writer(tmp_path, capsys, monkeypatch):
    p = plugin.Progress(tmp_path, "suite", every_s=0)
    p.flush(force=True)
    monkeypatch.setattr(plugin.time, "sleep", lambda s: None)
    with open(p.path, "rb"):
        p.flush()  # os.replace refused: one warning, no exception
        p.pytest_sessionfinish(None, 0)  # removal refused three times: one line at most
    err = capsys.readouterr().err
    assert err.count("\n") <= 1 and "test progress: not" in err and str(tmp_path) not in err


def test_nothing_is_written_after_the_session_finished(tmp_path):
    writes = []
    p = plugin.Progress(tmp_path, "suite", write=lambda path, b: writes.append(b), every_s=0)
    p.pytest_sessionfinish(None, 0)
    p.flush(force=True)
    assert writes == []


@pytest.mark.parametrize("args, keyword, scope", [
    (["tests"], "", "suite"), ([], "", "suite"), (["C:\\repo\\tests"], "", "suite"),
    (["tests/test_eta.py"], "", "focused"), (["tests/test_eta.py::test_x"], "", "focused"),
    (["tests/agents::Thing"], "", "focused"), (["tests"], "eta and not slow", "focused"), (["tests"], "  ", "suite"),
    (["TESTS/TEST_X.PY"], "", "focused")])
def test_the_runs_scope_follows_the_adapters_words(args, keyword, scope):
    assert plugin.run_scope(args, keyword) == scope


def test_the_atomic_write_leaves_no_temp_file_behind(tmp_path):
    path = tmp_path / ".mc" / "test-progress-x.json"
    plugin.write_progress(path, {"a": 1})
    plugin.write_progress(path, {"a": 2})
    assert json.loads(path.read_text()) == {"a": 2} and sorted(p.name for p in path.parent.iterdir()) == [path.name]


def test_a_failed_atomic_write_removes_its_temp_file_and_raises(tmp_path, monkeypatch):
    path = tmp_path / ".mc" / "test-progress-x.json"
    monkeypatch.setattr(plugin.os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError("held")))
    with pytest.raises(OSError):
        plugin.write_progress(path, {"a": 1})
    assert list(path.parent.iterdir()) == []


# --- the recorder's progress writer: real child runs -----------------------------------------------------------------------
WATCHER = """
import glob, json, os

def test_one():
    pass

def test_two():
    pass

def test_watch():
    found = [json.load(open(p)) for p in glob.glob(os.path.join(".mc", "test-progress-*.json"))]
    with open(os.path.join("..", "seen.json"), "w") as out:
        json.dump({"files": found, "worker": os.environ.get("PYTEST_XDIST_WORKER"), "pid": os.getpid()}, out)
"""


def child(project: Path, *args, **env):
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "tools.test_record_pytest", *args]
    base = {k: v for k, v in os.environ.items() if k not in ("MC_TEST_RECORD", "PYTEST_ADDOPTS", "PYTEST_CURRENT_TEST")}
    return children.run(command, cwd=project, env={**base, "PYTHONPATH": str(ROOT), **env}, capture_output=True,
                        text=True, timeout=180)


def project_with(tmp_path: Path, text: str) -> Path:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (project / "test_sample.py").write_text(text, encoding="utf-8")
    return project


@pytest.mark.timeout(240)
def test_a_run_writes_its_progress_while_it_goes_and_removes_it_at_the_end(tmp_path):
    project = project_with(tmp_path, WATCHER)
    result = child(project, "test_sample.py", MC_TEST_RECORD="1")
    assert result.returncode == 0, result.stdout[-400:]
    seen = json.loads((tmp_path / "seen.json").read_text())
    [found] = seen["files"]
    assert set(found) == {"v", "suite", "run", "pid", "started", "tested", "moved", "updated", "scope", "total", "done",
                          "failed"}
    assert (found["total"], found["scope"], found["failed"], found["pid"]) == (3, "focused", 0, seen["pid"])
    assert 0 <= found["done"] <= 2 and eta.parse_progress(json.dumps(found).encode()) is not None
    assert sorted(p.name for p in (project / ".mc").iterdir()) == ["test-runs.jsonl"]  # the record stays; progress gone


@pytest.mark.timeout(240)
def test_mc_test_record_0_still_writes_progress_but_no_record(tmp_path):
    project = project_with(tmp_path, WATCHER)
    result = child(project, MC_TEST_RECORD="0")
    assert result.returncode == 0, result.stdout[-400:]
    [found] = json.loads((tmp_path / "seen.json").read_text())["files"]
    assert found["total"] == 3 and found["scope"] == "suite"  # no test file named: the suite
    assert not (project / ".mc").exists()  # no record, and the folder the progress made is gone again


@pytest.mark.timeout(240)
@pytest.mark.machine_dependent("a nested pytest run with its own limit, too slow on the spare PC while the whole suite runs on it")
def test_under_xdist_only_the_controller_writes_progress(tmp_path):
    project = project_with(tmp_path, WATCHER)
    result = child(project, "-n", "2", MC_TEST_RECORD="0")
    assert result.returncode == 0, result.stdout[-400:]
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["worker"] in ("gw0", "gw1")
    [found] = seen["files"]  # one file: no worker wrote its own
    assert found["pid"] != seen["pid"] and found["total"] == 3
    assert not (project / ".mc").exists()


@pytest.mark.timeout(240)
def test_an_unwritable_progress_file_warns_once_and_the_run_passes(tmp_path):
    project = project_with(tmp_path, WATCHER)
    (project / ".mc").write_text("a file where the folder would be\n", encoding="utf-8")
    result = child(project, MC_TEST_RECORD="0")
    assert result.returncode == 0, result.stdout[-400:]
    assert result.stderr.count("test progress: not written") == 1, result.stderr[-400:]
    assert str(project) not in result.stderr


# --- the demo's progress feed (the e2e spec's) -----------------------------------------------------------------------------
@pytest.mark.parametrize("kind, want", [("bg-progress", {"done": 3410, "total": 5500, "failed": 0}),
                                        ("bg-progress-over", {"done": 5200, "total": 5500, "failed": 3}),
                                        ("bg-progress-early", {"done": 200, "total": 5500, "failed": 0}),
                                        ("bg-progress-new", {"done": 200, "total": 5500, "failed": 0}),
                                        ("bg-progress-stalled", {"done": 2000, "total": 5500, "failed": 0})])
def test_the_demo_raises_a_tests_run_with_its_live_progress(tmp_path, monkeypatch, kind, want):
    monkeypatch.setattr(eta, "PROGRESS", eta.PROGRESS)  # restored after the test (the demo installs its own reader)
    demo = te.da.DemoCollector(tmp_path / "events.sqlite3")
    demo.raised = 0
    events = te.da.b4_events(demo, kind)
    assert eta.PROGRESS.roots == (te.da.tp_root(demo),) and eta.PROGRESS.active() is True
    t = te.tracker(events)
    now = datetime.now(timezone.utc)
    [row] = [r for r in t.snapshot(now).values() if pj.background_of(r) == "tests"]
    found = eta.run_eta(row, t)
    assert found is not None and {k: found["progress"][k] for k in COUNTS} == want
    unpaced = ("bg-progress-early", "bg-progress-stalled", "bg-progress-new")  # (the e2e spec's words)
    assert found["progress"]["paced"] is (kind not in unpaced)
    assert (found["usual_s"] is None) is (kind == "bg-progress-new")  # the first-ever run: no history
    [path] = (te.da.tp_root(demo) / ".mc").glob("test-progress-*.json")
    stale = json.loads(path.read_text())
    stale["updated"] = te.to_ts(now - timedelta(seconds=eta.PROGRESS_STALE_S + 30))
    path.write_text(json.dumps(stale))
    eta.PROGRESS.scan_s = 0  # (list again at once)
    assert (eta.run_eta(row, t) or {}).get("progress") is None  # gone stale (a first-ever run: no estimate at all)...
    te.da.tp_refresh(demo)
    again = eta.run_eta(row, t)["progress"]
    assert again is not None and {k: again[k] for k in COUNTS} == want  # ...and the keep-alive's tick makes it fresh
    assert again["paced"] is (kind not in unpaced)  # (a stalled run stays stalled: its counts did not move)
    te.da.tp_clear(demo)
    assert not te.da.tp_root(demo).exists()


def test_the_demo_server_points_the_reader_at_its_own_folder_before_any_raise(tmp_path, monkeypatch):
    # self-review: until a progress raise the demo server used the default reader, which watches the real checkouts
    monkeypatch.setattr(eta, "PROGRESS", eta.PROGRESS)
    demo = te.da.DemoCollector(tmp_path / "events.sqlite3")
    te.da.tp_install_reader(demo)
    assert eta.PROGRESS.roots == (te.da.tp_root(demo),)
    source = Path(te.da.__file__).read_text(encoding="utf-8")
    start = source.index("def start_keep_alive(")
    assert "tp_install_reader(collector)" in source[start:source.index("\ndef ", start + 1)]
