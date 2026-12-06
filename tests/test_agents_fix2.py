"""Stage 4 fix round 2 (s4-fix2): the run detail's status pill, and the cold-start fetch.

Item 1: an ended run's pill was "idle" (STATUS_PILLS had no "ended", and `.get(st, "idle")` fell back to a live pill), so the
Run details header said "Idle" beside a status line that said "Ended". Synthetic data only (tools/demo_agents.py builders,
temp stores).
Item 2b: the demo's launch reset (the launch and pipeline e2e specs' clean-up). Item 3: the cold start, where every route
waited for the one before it and then read a 0.75 s slice of its own under the view lock.
"""

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from test_agents_b7 import demo_client, demo_launch, signed  # noqa: F401  (the B7 demo server fixture and helpers)
from test_agents_perf import assert_same_as_fresh, big_store, wait_for

from core.agents import api
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import agents_profile as prof
from tools import demo_agents as da

pytestmark = pytest.mark.timeout(120)  # real git launches; each agent git call also checks the repo's config (SG): process starts on this PC sometimes stall

NOW = datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc)


def at(**delta) -> str:
    return to_ts(NOW - timedelta(**delta))


def view_with(tmp_path, events):
    path = tmp_path / "events.sqlite3"
    with Store(path, Salt.fixed()) as store:
        store.append(events)
    return api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc, load_agents_settings=da.demo_settings)


# --- item 1: the pill of an ended run ------------------------------------------------------------------------------------
@pytest.mark.parametrize("outcome, pill", [("success", "ended"), ("cancelled", "ended"), ("interrupted", "ended"),
                                           ("abandoned", "ended"), ("unknown", "ended"), ("fail", "failed")])
def test_an_ended_runs_detail_pill_is_never_a_live_one(tmp_path, outcome, pill):
    run = da.run_id("claude-code", 50)
    view = view_with(tmp_path, [da.started(run, at(hours=1)), da.status(run, at(minutes=50), "idle"),
                                da.ended(run, at(minutes=20), outcome)])
    detail = api.run_detail(view, run, "off")
    assert detail["run"]["status"] == "ended"
    assert detail["run"]["pill"] == pill


@pytest.mark.parametrize("value, pill", [("starting", "working"), ("working", "working"), ("stopping", "working"),
                                         ("waiting_input", "waiting"), ("waiting_approval", "waiting"), ("idle", "idle")])
def test_a_live_runs_detail_pill_is_unchanged(tmp_path, value, pill):
    run = da.run_id("claude-code", 51)
    view = view_with(tmp_path, [da.started(run, at(minutes=5)), da.status(run, at(minutes=1), value)])
    assert api.run_detail(view, run, "off")["run"]["pill"] == pill


def test_an_ended_child_in_the_detail_has_an_ended_pill_and_a_live_one_keeps_its_own(tmp_path):
    main = da.run_id("claude-code", 52)
    done, busy = da.run_id("claude-code", 52, "agent01"), da.run_id("claude-code", 52, "agent02")
    view = view_with(tmp_path, [da.started(main, at(minutes=30)), da.status(main, at(minutes=29), "working"),
                                da.started(done, at(minutes=20), parent=main, link="subagent"),
                                da.status(done, at(minutes=19), "working"),
                                da.ended(done, at(minutes=10), "success", parent=main),
                                da.started(busy, at(minutes=5), parent=main, link="subagent"),
                                da.status(busy, at(minutes=4), "working")])
    pills = {c["run_id"]: (c["status"], c["pill"]) for c in api.run_detail(view, main, "off")["children"]}
    assert pills == {done: ("ended", "ended"), busy: ("working", "working")}


def test_the_pill_helper_maps_every_status():
    assert {s: api.pill_of(s, "success") for s in sorted(api.schema.STATUS)} == {
        "ended": "ended", "idle": "idle", "starting": "working", "stopping": "working", "unknown": "idle",
        "waiting_approval": "waiting", "waiting_input": "waiting", "working": "working"}
    assert api.pill_of("ended", "fail") == "failed"
    assert api.pill_of("working", "fail") == "working"  # an outcome only counts once the run ended


def test_the_live_list_and_older_never_hold_an_ended_run(tmp_path):
    """The Running now list and Older take live statuses only (projections.LIVE_STATUSES), so their pills never needed the
    ended case; this pins it, so a later change that lets an ended run in also has to give it an honest pill."""
    gone, idle = da.run_id("claude-code", 53), da.run_id("claude-code", 54)
    view = view_with(tmp_path, [da.started(gone, at(minutes=10)), da.status(gone, at(minutes=9), "idle"),
                                da.ended(gone, at(minutes=8), "success"),
                                da.started(idle, at(hours=7)), da.status(idle, at(hours=7), "idle")])
    answer = api.live(view, "off")

    def walk(nodes):
        for n in nodes:
            yield n
            yield from walk(n["children"])

    rows = [n for g in answer["groups"] for n in walk(g["runs"])] + list(answer["older"])
    assert gone not in {n["run_id"] for n in rows}
    assert {n["run_id"]: n["pill"] for n in answer["older"]} == {idle: "idle"}
    assert all(n["status"] != "ended" and n["pill"] in ("working", "waiting", "idle") for n in rows)


# --- item 2b: the demo's launch reset (the launch and pipeline specs' clean-up) -------------------------------------------


def store_count(collector) -> int:
    store = Store(collector.path, Salt.fixed())
    try:
        return store.count()
    finally:
        store.close()


def test_the_demo_launch_reset_forgets_every_launch_ends_a_running_one_silently_and_restores_the_store(demo_client):
    from core.agents import launcher
    client, app = demo_client
    collector = app.state.b4_demo_collector
    folder = collector.path.parent / launcher.LAUNCH_DIR
    _, committed = demo_launch(client)
    assert committed.status_code == 200
    assert wait_for(lambda: signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"][0]["status"]
                    == "running")  # the launcher starts it on its own thread
    assert folder.is_dir()
    jobs = collector._launcher.jobs
    collector.demo_raise(2)  # left-over attention, as a spec could leave it
    answer = client.post("/api/demo/agents/reset-launches")
    assert answer.json() == {"ok": True, "stopped": 1}
    assert all(run["code"] == 1 for run in jobs.runs.values())  # a later poll of the dropped launcher writes nothing
    assert collector._launcher is None and not folder.exists()
    assert signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"] == []  # a fresh launcher
    store = Store(collector.path, Salt.fixed())
    try:
        assert store.count() == len(da.all_demo_events(collector.now()))  # the demo store as it starts
    finally:
        store.close()
    assert collector.raised == 0 and collector.agent_settings.seen == ()
    # a start still under way on the dropped launcher's thread spawns into a closed stand-in: ended, no board event
    restored = store_count(collector)
    job = jobs.create("late")
    with open(collector.path.parent / "late.out", "w", encoding="utf-8") as out:
        late = jobs.spawn(["--session-id", "0a0b0c0d-0000-4000-8000-00000000fe02"], cwd=collector.path.parent, env={},
                          stdout=out, job=job, flags=0)
    assert jobs.runs[late.pid]["code"] == 1 and store_count(collector) == restored
    assert wait_for(lambda: signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"] == [])
    _, again = demo_launch(client)  # the settings approval is kept: a launch works again at once
    assert again.status_code == 200
    assert wait_for(lambda: signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"][0]["status"]
                    == "running")
    assert client.post("/api/demo/agents/reset-launches").json() == {"ok": True, "stopped": 1}
    assert client.post("/api/demo/agents/reset-launches").json() == {"ok": True, "stopped": 0}  # nothing left: idempotent


def _running_launch(client, collector):
    _, committed = demo_launch(client)
    assert committed.status_code == 200
    assert wait_for(lambda: signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"][0]["status"]
                    == "running")
    return collector._launcher


def test_review_m1_a_launches_poll_during_the_reset_never_rebuilds_a_launcher_from_the_old_state(demo_client):
    client, app = demo_client
    collector = app.state.b4_demo_collector
    old = _running_launch(client, collector)
    real_close, polls = old.close, []

    def close_then_poll():  # the page, still open in afterEach, polls launches in the middle of the reset
        real_close()
        poll = threading.Thread(target=lambda: polls.append(da._demo_launcher(collector)))
        poll.start()
        polls.append(poll)

    old.close = close_then_poll
    assert client.post("/api/demo/agents/reset-launches").json()["ok"]
    polls[0].join(10)
    assert polls[1] is not old  # it waited for the reset, then made a fresh launcher
    assert signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"] == []


def test_review_m2_a_tick_of_the_dropped_launcher_writes_nothing_into_the_restored_store(demo_client):
    client, app = demo_client
    collector = app.state.b4_demo_collector
    old = _running_launch(client, collector)
    assert client.post("/api/demo/agents/reset-launches").json()["ok"]
    restored = store_count(collector)
    old.tick()  # a launches poll that took the old launcher just before the reset
    assert store_count(collector) == restored


# --- item 3: the cold start ------------------------------------------------------------------------------------------------
@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def cold_view(path, **kw):
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("local_tz", timezone.utc)
    return api.AgentsView(path, **kw)


def test_a_behind_view_reads_one_short_slice_under_the_lock_and_a_caught_up_one_the_whole_budget(store):
    big_store(store)
    view = cold_view(store.path, max_events=100)
    assert view._slice_s() == api.CATCH_UP_SLICE_S < api.MAX_SECONDS_PER_REFRESH  # nothing read yet
    assert view.refresh(force=True)["partial"]
    assert view._slice_s() == api.CATCH_UP_SLICE_S  # still behind
    while view.refresh(force=True)["partial"]:
        pass
    assert view._slice_s() == api.MAX_SECONDS_PER_REFRESH
    assert cold_view(store.path, max_seconds=0.05)._slice_s() == 0.05  # never longer than the view's own bound


def test_review_l3_a_behind_refresh_re_prices_for_its_share_of_the_slice_and_a_caught_up_one_of_the_budget(store):
    big_store(store)
    seen = []

    class Recording(api.AgentsView):
        def _reprice(self, state, deadline=float("inf")):
            if state is self._state:
                seen.append(round(deadline - self.mono(), 6))
            return super()._reprice(state, deadline)

    view = Recording(store.path, clock=lambda: NOW, mono=lambda: 5.0, max_events=100)  # the clock stands still
    view.refresh(force=True)
    assert seen == [round(api.CATCH_UP_SLICE_S * api.REPRICE_SHARE, 6)]
    while view.refresh(force=True)["partial"]:
        pass
    seen.clear()
    view.refresh(force=True)
    assert seen == [round(api.MAX_SECONDS_PER_REFRESH * api.REPRICE_SHARE, 6)]


def test_a_behind_refresh_stops_reading_at_the_slice_deadline(store, monkeypatch):
    big_store(store, n=8000)

    def first_read() -> int:
        clock = [0.0]

        def mono():
            clock[0] += 0.1  # every look at the clock is 100 ms later (one batch of 2000 events between two)
            return clock[0]

        view = cold_view(store.path, mono=mono, max_events=10**9)
        view.refresh(force=True)
        return view._state.fed

    sliced = first_read()
    monkeypatch.setattr(api, "CATCH_UP_SLICE_S", api.MAX_SECONDS_PER_REFRESH)  # as before the fix
    whole = first_read()
    assert 0 < sliced < whole  # the 0.2 s slice stopped it sooner than the 0.75 s budget


def test_a_refresh_that_waited_for_another_answers_from_it(store):
    """The cold-start chain: each route waited for the refresh before it, then read a slice of its own (2.5 s)."""
    big_store(store)
    opened, inside, release = [], threading.Event(), threading.Event()

    def opener(path):
        opened.append(1)
        if len(opened) == 1:
            inside.set()
            release.wait(10)
        return api.StoreReader.open(path)

    entered = threading.Event()

    def mono():  # fix round N2: the waiting thread's first look at the clock is its `entered` stamp, before the lock
        if threading.current_thread().name == "waited":
            entered.set()
        return time.monotonic()

    view = cold_view(store.path, opener=opener, mono=mono)
    first = threading.Thread(target=view.refresh, kwargs={"force": True})
    first.start()
    assert inside.wait(10)
    view._last_refresh = -1e9  # as if the running refresh began long ago: only the wait can share it
    waited = threading.Thread(target=view.refresh, name="waited")
    waited.start()
    assert entered.wait(10)  # it stamped its entry while the first refresh still holds the lock
    release.set()
    first.join(10)
    waited.join(10)
    assert len(opened) == 1
    view._last_refresh = -1e9
    view.refresh()  # one that did not wait reads again
    assert len(opened) == 2


def test_the_catch_up_loop_reads_the_rest_and_ends_equal_to_a_fresh_view(store):
    big_store(store)
    view = cold_view(store.path, max_events=50, catch_up_runner=api.run_inline)
    assert view.refresh(force=True)["partial"]  # this answer came from the first slice
    assert view.catch_ups == 1 and not view._status()["partial"]  # the loop read the rest
    assert_same_as_fresh(view, store.path)
    view.refresh(force=True)
    assert view.catch_ups == 1  # caught up: no loop


def test_the_background_catch_up_runs_on_its_own_thread_once_at_a_time(store, monkeypatch):
    monkeypatch.setattr(api, "CATCH_UP_RUNNER", None)
    monkeypatch.setattr(api, "CATCH_UP_PAUSE_S", 0.001)
    big_store(store, n=2000)
    view = cold_view(store.path, max_events=40)
    assert view.refresh(force=True)["partial"]
    view.refresh(force=True)  # a second kick while the loop runs starts no other
    assert wait_for(lambda: not view._catch_up_lock.locked() and not view._status()["partial"])
    assert view.catch_ups == 1
    assert_same_as_fresh(view, store.path)


def test_the_catch_up_loop_ends_when_the_store_goes_and_logs_a_failure_by_type_only(store, caplog):
    big_store(store)
    view = cold_view(store.path, max_events=50, catch_up_runner=lambda loop: None)
    view.refresh(force=True)
    view.store_path = None  # the store is gone: the loop's refresh answers absent and the loop ends
    view._catch_up()
    assert not view._catch_up_lock.locked() and view.catch_ups == 1

    class Broken(api.AgentsView):
        def refresh(self, *, force=False):
            raise RuntimeError("TOPSECRET")

    broken = Broken(store.path, catch_up_runner=lambda loop: None)
    broken._catch_up()
    assert "RuntimeError" in caplog.text and "TOPSECRET" not in caplog.text
    assert not broken._catch_up_lock.locked()


def test_the_catch_up_loop_gives_up_after_its_time_bound(store, monkeypatch):
    big_store(store)
    clock = [0.0]

    def mono():
        clock[0] += 100.0
        return clock[0]

    class Counting(api.AgentsView):
        refreshes = 0

        def refresh(self, *, force=False):
            self.refreshes += 1
            return super().refresh(force=force)

    view = Counting(store.path, clock=lambda: NOW, mono=mono, max_events=10, catch_up_runner=lambda loop: None)
    view.refresh(force=True)
    assert view._status()["partial"]
    monkeypatch.setattr(api, "CATCH_UP_MAX_S", 250.0)
    view.refreshes = 0
    view._catch_up()
    assert 1 <= view.refreshes <= 3  # each look at the clock is 100 s later: the 250 s bound ends it, still partial
    assert view._status()["partial"] and not view._catch_up_lock.locked()


def test_the_profile_tool_measures_a_cold_start(tmp_path):
    source = da.populate_demo_store(tmp_path / "src" / "events.sqlite3")
    result = prof.run_load(source, seconds=2.5, rate=2, cold=True, out=lambda *_: None)
    assert result["cold"] is True and result["warm"]["refreshes"] == 0
    for route in prof.AGENTS_PAGE:
        assert result["samples"]["cold.fetch." + route]["n"] >= 1
    assert result["samples"]["cold.poll"]["n"] >= 1 and result["cold_caught_up_s"] is not None
    assert "cold start" in prof.format_load(result)
    warm = prof.run_load(source, seconds=1.5, rate=2, out=lambda *_: None)
    assert warm["cold"] is False and not any(k.startswith("cold.") for k in warm["samples"])


# --- fix round (second review) ---------------------------------------------------------------------------------------------
def test_fix_m1_a_route_waits_at_most_about_one_slice_while_the_loop_runs(store, monkeypatch):
    """The loop lets the lock go between two slices: a route that wants it never waits for the whole catch-up."""
    monkeypatch.setattr(api, "CATCH_UP_RUNNER", None)
    big_store(store)
    hold_s = 0.08

    def slow_opener(path):  # each slice holds the lock at least this long (the open is under it)
        time.sleep(hold_s)
        return api.StoreReader.open(path)

    class GapLock:
        """The view's RLock, recording when the loop thread lets it go and takes it again (outermost only)."""

        def __init__(self):
            self._lock, self._depth, self.gaps, self._left = threading.RLock(), threading.local(), [], None

        def __enter__(self):
            self._lock.acquire()
            depth = getattr(self._depth, "n", 0)
            if depth == 0 and threading.current_thread().name == "agents-catch-up" and self._left is not None:
                self.gaps.append(time.monotonic() - self._left)
            self._depth.n = depth + 1
            return self

        def __exit__(self, *exc):
            self._depth.n -= 1
            if self._depth.n == 0 and threading.current_thread().name == "agents-catch-up":
                self._left = time.monotonic()
            self._lock.release()
            return False

    view = cold_view(store.path, opener=slow_opener, max_events=20)
    view._lock = GapLock()
    assert view.refresh(force=True)["partial"]
    assert wait_for(lambda: view._catch_up_lock.locked(), 5)
    waits = []
    while view._catch_up_lock.locked() and len(waits) < 8:
        began = time.monotonic()
        with view._lock:
            waits.append(time.monotonic() - began)
        time.sleep(0.001)
    assert len(waits) >= 4  # the loop was still running for all of them
    assert max(waits) < hold_s + 0.25, waits  # about one slice, with margin (without the pause: the whole loop)
    assert wait_for(lambda: not view._catch_up_lock.locked(), 30)
    # between two of its slices the loop leaves the lock free for its pause (the waiter's chance on any lock scheduler):
    # most gaps are the pause, a few are shorter only where the loop's next refresh is the shared-status short cut
    long_gaps = [g for g in view._lock.gaps if g >= api.CATCH_UP_PAUSE_S * 0.5]
    assert len(view._lock.gaps) >= 5 and len(long_gaps) >= len(view._lock.gaps) // 2, view._lock.gaps


def test_fix_m1_a_second_loop_returns_at_once_while_one_runs(store):
    big_store(store)
    view = cold_view(store.path, max_events=50, catch_up_runner=lambda loop: None)
    view.refresh(force=True)
    assert view._catch_up_lock.acquire(blocking=False)  # a loop is running
    try:
        view._catch_up()
        assert view.catch_ups == 0 and view._status()["partial"]  # it read nothing and counted nothing
    finally:
        view._catch_up_lock.release()


def test_fix_l1_a_loop_that_gave_up_is_counted_and_not_restarted_during_the_cool_down(store, monkeypatch):
    big_store(store)
    clock = [0.0]
    kicks = []
    view = cold_view(store.path, mono=lambda: clock[0], max_events=10, catch_up_runner=kicks.append)
    monkeypatch.setattr(api, "CATCH_UP_MAX_S", 0.0)  # the bound has passed at once: still behind
    view.refresh(force=True)
    assert len(kicks) == 1
    view._catch_up()
    assert view.catch_up_give_ups == 1 and view._status()["partial"]
    clock[0] += api.REFRESH_MIN_S
    view.refresh(force=True)
    clock[0] += api.CATCH_UP_COOLDOWN_S - 1
    view.refresh(force=True)
    assert len(kicks) == 1  # the polls still read a slice each, but no new loop during the cool-down
    clock[0] += 1
    view.refresh(force=True)
    assert len(kicks) == 2
    answer = api.health(view, prof.SlowCollector(0))
    assert answer["catch_up_give_ups"] == 1 and answer["catch_up_errors"] == 0


def test_fix_l2_a_reset_replay_reads_the_short_slice_and_re_prices_for_its_share(store):
    big_store(store)
    seen = []

    class Recording(api.AgentsView):
        def _reprice(self, state, deadline=float("inf")):
            if state is self._state:
                seen.append(round(deadline - self.mono(), 6))
            return super()._reprice(state, deadline)

    view = Recording(store.path, clock=lambda: NOW, mono=lambda: 5.0, max_events=100)
    while view.refresh(force=True)["partial"]:
        pass
    assert view._slice_s() == api.MAX_SECONDS_PER_REFRESH  # caught up: the whole budget
    store.wipe()  # a wipe (or a prune) removed counted events: the next refresh resets and replays from seq 0
    big_store(store, seed=5)
    seen.clear()
    view.refresh(force=True)
    assert view.rebuilds.get("deleted") == 1
    assert view._slice_used == api.CATCH_UP_SLICE_S
    assert seen == [round(api.CATCH_UP_SLICE_S * api.REPRICE_SHARE, 6)]


def test_fix_l3_catch_up_failures_are_logged_the_first_time_then_every_100th(store, caplog):
    class Broken(api.AgentsView):
        def refresh(self, *, force=False):
            raise RuntimeError("TOPSECRET")

    broken = Broken(store.path, catch_up_runner=lambda loop: None)
    for _ in range(200):
        broken._catch_up()
    lines = [r for r in caplog.records if "catch-up stopped" in r.getMessage()]
    assert broken.catch_up_errors == 200 and len(lines) == 3  # the 1st, the 100th, the 200th
    assert not any("TOPSECRET" in r.getMessage() for r in lines)


def test_fix_n3_a_launch_reset_that_leaves_the_state_file_fails_loudly(demo_client, monkeypatch, caplog):
    import shutil
    client, app = demo_client
    collector = app.state.b4_demo_collector
    _running_launch(client, collector)
    monkeypatch.setattr(shutil, "rmtree", lambda *a, **k: None)  # the folder could not be removed
    with pytest.raises(RuntimeError):
        client.post("/api/demo/agents/reset-launches")
    assert "launch state file survived" in caplog.text
