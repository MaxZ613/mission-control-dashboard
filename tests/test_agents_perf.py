"""Stage 4 S4-perf: the agents view off the hot path (docs/briefs/s4-perf.md, docs/briefs/s4-profile-report.md).

F1 the deletion check is one statement (one read snapshot), so a commit between two reads can never look like a deletion;
F2 a shadow rebuild is read and priced outside the view lock (routes and the stream poll never wait on it), swapped in
   only once caught up, with the HC-app dirty flag and reprice gate kept; the timer rebuild is every 30 min;
F4 the usage answer is cached per (state, local day, UTC day, billing labels, privacy) and the five-hour edge.
F3 is the frontend's (Vitest: frontend/src/api/noticeRefetcher.test.ts, useSourceAgents.test.tsx).

Synthetic stores only (tools/demo_agents.py builders in tmp_path). tests/conftest.py runs shadow steps inline; the tests
of the background runner set api.SHADOW_RUNNER to None themselves.
"""

import json
import random
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from core.agents import api
from core.agents.salt import Salt
from core.agents.store import Store, StoreReader, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)
CC = "claude-code"
AG = "antigravity"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def view_of(path, cls=api.AgentsView, **kw):
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("local_tz", timezone.utc)
    return cls(path, **kw)


def caught_up(view):
    while view.refresh(force=True)["partial"]:
        pass


def answers(view, level="off", now=NOW):
    return [build(view, level, now) for build in (api.live, api.attention, api.usage)]


def assert_same_as_fresh(view, path, level="off", now=NOW, **kw):
    caught_up(view)
    other = view_of(path, pricer=view.pricer, **kw)
    caught_up(other)
    assert answers(view, level, now) == answers(other, level, now)


def mixed_events(rng, n, runs, start_n=0):
    events = []
    for i in range(n):
        run = rng.choice(runs)
        ts = to_ts(NOW - timedelta(seconds=rng.randint(0, 3 * 24 * 3600)))
        pick = rng.random()
        if pick < 0.4:
            events.append(da.usage(run, ts, start_n + i, tokens=tuple(rng.randint(0, 500) for _ in range(4)),
                                   model=rng.choice(["claude-sonnet-5-5", "claude-opus-5-5"])))
        elif pick < 0.8:
            events.append(da.status(run, ts, rng.choice(["working", "idle", "waiting_input"])))
        else:
            events.append(da.started(run, ts, project=rng.choice(da.DEMO_PROJECTS)))
    return events


RUNS = [da.run_id(CC, n) for n in range(5)]


# --- F1: the deletion check -------------------------------------------------------------------------------------------------
def old_count(reader, seq):
    return reader._conn.execute("SELECT COUNT(*) FROM events WHERE seq <= ?", (seq,)).fetchone()[0]


def test_f1_the_one_statement_count_equals_the_old_count_after_appends_a_prune_and_a_wipe(store):
    rng = random.Random(11)
    old = NOW - timedelta(days=100)
    pruned = da.run_id(CC, 90)
    store.append([da.started(pruned, to_ts(old)), *[da.usage(pruned, to_ts(old + timedelta(minutes=i)), 900 + i)
                                                    for i in range(5)]])
    store.append(mixed_events(rng, 300, RUNS))

    def check():
        with StoreReader.open(store.path) as reader:
            top = reader.max_seq()
            for seq in sorted({0, 1, 2, 5, top // 3, top // 2, top - 1, top, top + 7, *rng.sample(range(top + 1), min(20, top + 1))}):
                assert api.AgentsView._count_through(reader, seq) == old_count(reader, seq), seq

    check()
    assert store.prune(max_age_days=90, max_bytes=None, now=NOW).runs == 1  # a hole at the bottom of seq
    store.append(mixed_events(rng, 50, RUNS, 1000))
    check()
    store.wipe()
    check()  # empty
    store.append(mixed_events(rng, 40, RUNS, 2000))  # seq goes on past the wipe
    check()


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class RacingConn:
    """A reader's connection with a writer racing it: after each statement has read all its rows, the writer commits one
    more event. What a busy collector does between two statements of one refresh."""

    def __init__(self, conn, write):
        self._conn, self._write = conn, write
        self.armed = True

    def execute(self, *args):
        rows = self._conn.execute(*args).fetchall()
        if self.armed:
            self._write()
        return _Rows(rows)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def racing_writer(store):
    n = [0]

    def write():
        n[0] += 1
        store.append([da.usage(RUNS[0], to_ts(NOW - timedelta(seconds=n[0])), 5000 + n[0])])
    return write


def test_f1_a_commit_between_two_reads_is_a_false_deletion_but_never_with_one_statement(store):
    """The profiler's first what-if used two statements, and a commit between them reset the view ('deleted': it emptied
    and was read again from 0). The racing connection shows that race is real, and that the one statement is immune."""
    store.append(mixed_events(random.Random(12), 200, RUNS))
    with StoreReader.open(store.path) as reader:
        seq = reader.max_seq()
        truth = old_count(reader, seq)
        conn = RacingConn(reader._conn, racing_writer(store))
        two = (conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
               - conn.execute("SELECT COUNT(*) FROM events WHERE seq > ?", (seq,)).fetchone()[0])
        assert two == truth - 1  # the race: a row written between the reads counts in the second only
        reader._conn = conn
        assert api.AgentsView._count_through(reader, seq) == truth
        reader._conn = conn._conn


def test_f1_a_writer_racing_every_statement_of_every_refresh_never_resets_the_view(store):
    store.append(mixed_events(random.Random(13), 300, RUNS))
    write = racing_writer(store)
    racing = [0]

    def opener(path):
        reader = StoreReader.open(path)
        if reader is not None and racing[0] < 40:
            racing[0] += 1
            reader._conn = RacingConn(reader._conn, write)
        return reader

    view = view_of(store.path, opener=opener, max_events=50)
    for _ in range(40):
        view.refresh(force=True)
    assert racing[0] == 40 and view.state().fed > 300  # 40 refreshes, each raced on every statement
    assert "deleted" not in view.rebuilds and view.rebuilds == {}
    assert_same_as_fresh(view, store.path)


# --- F2: the shadow rebuild off the lock ------------------------------------------------------------------------------------
class GatedView(api.AgentsView):
    """`gate()` runs once inside the first shadow step, after the shadow was read in full and before it is priced: the
    point of a step where it holds the most work and (since S4-perf) no lock."""

    gate = None

    def _reprice(self, state, deadline=float("inf")):
        if state is not self._state and state is self._shadow and self.gate is not None:
            gate, self.gate = self.gate, None
            gate()
        return super()._reprice(state, deadline)


def big_store(store, seed=21, n=600):
    store.append(mixed_events(random.Random(seed), n, RUNS))


def start_a_rewrite(store, view, n=80, project="Fill"):
    """A collector fill-in: a run.started stored without its project, then filled in place (meta.rewrite_gen moves)."""
    run, ts = da.run_id(CC, n), to_ts(NOW - timedelta(minutes=2))
    store.append([da.started(run, ts)])
    view.refresh(force=True)
    gen = store.rewrite_gen()
    store.append([da.started(run, ts, project=project)])
    assert store.rewrite_gen() == gen + 1
    return run


def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def test_f2_the_timer_rebuild_is_every_30_minutes_now(store):
    assert api.REBUILD_EVERY_S == 30 * 60
    store.append(da.demo_events(NOW))
    mono = [1000.0]
    view = view_of(store.path, mono=lambda: mono[0])
    assert view.rebuild_every_s == 30 * 60
    caught_up(view)
    mono[0] += 301  # the old 300 s timer
    view.refresh(force=True)
    assert view.rebuilds == {}
    mono[0] += 30 * 60
    view.refresh(force=True)
    assert view.rebuilds == {"timer": 1} and view.swaps == 1


def test_f2_routes_and_the_poll_answer_while_a_rebuild_step_is_under_way(store, monkeypatch):
    """The step is blocked half way (an injected slow step on the background runner). Before S4-perf the step held the
    view lock, so every route and the stream poll waited for it (0.3-0.5 s a step, 7-15 steps a rebuild)."""
    monkeypatch.setattr(api, "SHADOW_RUNNER", None)  # the production runner: a daemon thread per step
    big_store(store)
    entered, release = threading.Event(), threading.Event()
    view = view_of(store.path, cls=GatedView)
    caught_up(view)

    def gate():
        entered.set()
        assert release.wait(30)

    view.gate = gate
    fill = start_a_rewrite(store, view)
    view.refresh(force=True)  # the rewrite: a shadow starts, and its first step is kicked onto a thread
    assert entered.wait(10)
    took = {}

    def serve():
        began = time.perf_counter()
        view.refresh(force=True)  # the stream poll
        for build in (api.live, api.attention, api.usage):
            build(view, "off", NOW)
        api.run_detail(view, RUNS[0], "off", NOW)
        took["s"] = time.perf_counter() - began

    try:
        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        worker.join(5)
        assert not worker.is_alive() and took["s"] < 2.0  # served at once, the step still blocked
        assert view._shadow is not None and view.swaps == 0
    finally:
        release.set()
    assert wait_for(lambda: (view.refresh(force=True), view.swaps)[1] >= 1)
    assert view._shadow is None and view.state().meta[fill]["project"] == "l:Fill"
    assert view.shadow_errors == 0
    assert_same_as_fresh(view, store.path)


def test_f2_the_background_runner_runs_one_step_at_a_time_and_finishes_the_rebuild(store, monkeypatch):
    monkeypatch.setattr(api, "SHADOW_RUNNER", None)
    big_store(store, n=900)
    view = view_of(store.path, max_events=100)  # a step reads at most 100 events: several steps
    caught_up(view)
    active, most = [0], [0]
    real = view._advance

    def counting(reader, state, max_seq, deadline, budget):
        if state is view._shadow:
            active[0] += 1
            most[0] = max(most[0], active[0])
            time.sleep(0.005)
            try:
                return real(reader, state, max_seq, deadline, budget)
            finally:
                active[0] -= 1
        return real(reader, state, max_seq, deadline, budget)

    view._advance = counting
    fill = start_a_rewrite(store, view)
    threads = [threading.Thread(target=lambda: [view.refresh(force=True) for _ in range(30)]) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert wait_for(lambda: (view.refresh(force=True), view.swaps)[1] >= 1)
    assert most[0] == 1  # never two steps of one view at once
    assert view.state().meta[fill]["project"] == "l:Fill" and view.rebuilds == {"rewritten": 1}


def test_f2_a_step_that_fails_is_logged_by_type_only_and_counted(store, monkeypatch, caplog):
    monkeypatch.setattr(api, "SHADOW_RUNNER", None)
    big_store(store)
    view = view_of(store.path)
    caught_up(view)
    secret = "transcript text that must never be logged"

    def broken(state, deadline=float("inf")):
        raise ValueError(secret)

    start_a_rewrite(store, view)
    real = view._reprice
    view._reprice = lambda state, deadline=float("inf"): broken(state) if state is view._shadow else real(state, deadline)
    with caplog.at_level("WARNING", logger="server.agents"):
        view.refresh(force=True)
        assert wait_for(lambda: view.shadow_errors >= 1)
        assert wait_for(lambda: not view._step_lock.locked())
    assert "ValueError" in caplog.text and secret not in caplog.text
    assert view._shadow is not None and view.swaps == 0  # the rebuild stays owed; the served view is untouched
    view._reprice = real
    assert wait_for(lambda: (view.refresh(force=True), view.swaps)[1] >= 1)


def test_f2_a_rebuild_whose_steps_keep_failing_is_given_up_and_the_next_rewrite_starts_a_fresh_one(store, monkeypatch):
    """Review R2: a step that raises on every try would hold the shadow for good (the timer and rewrites only start a
    rebuild when none is under way). After MAX_FAILED_STEPS failures in a row it is dropped."""
    monkeypatch.setattr(api, "SHADOW_RUNNER", None)
    big_store(store)
    view = view_of(store.path)
    caught_up(view)
    start_a_rewrite(store, view)
    real = view._reprice
    view._reprice = lambda state, deadline=float("inf"): (1 / 0) if state is view._shadow else real(state, deadline)
    for n in range(1, api.MAX_FAILED_STEPS + 1):
        assert wait_for(lambda: not view._step_lock.locked())
        view.refresh(force=True)
        assert wait_for(lambda: view.shadow_errors >= n)
    assert wait_for(lambda: view._shadow is None)
    assert view.swaps == 0 and view.shadow_errors == api.MAX_FAILED_STEPS
    view._reprice = real
    fill = start_a_rewrite(store, view, n=81, project="Again")
    assert wait_for(lambda: (view.refresh(force=True), view.swaps)[1] >= 1)
    assert view.state().meta[fill]["project"] == "l:Again"


def test_f2_a_store_error_in_a_step_is_swallowed_and_the_next_step_goes_on(store):
    big_store(store)
    fail = [True]

    def opener(path):
        reader = StoreReader.open(path)
        if reader is not None and fail[0] and threading.current_thread().name == "step":
            reader._conn.close()  # every statement now raises sqlite3.ProgrammingError (a sqlite3.Error)
        return reader

    view = view_of(store.path, opener=opener, shadow_runner=lambda step: None)  # steps are run by hand here
    caught_up(view)
    start_a_rewrite(store, view)
    view.refresh(force=True)
    assert view._shadow is not None
    t = threading.Thread(target=view._shadow_step, name="step")
    t.start()
    t.join(10)
    assert view._shadow is not None and view.swaps == 0 and not view._step_lock.locked()
    fail[0] = False
    view._shadow_step()
    assert view.swaps == 1 and view._shadow is None


def test_f2_a_step_on_a_store_replaced_under_it_never_swaps_and_the_next_refresh_resets(tmp_path):
    path = tmp_path / "events.sqlite3"
    first = Store(path, Salt.fixed())
    big_store(first)
    view = view_of(path, shadow_runner=lambda step: None)  # steps are run by hand here
    caught_up(view)
    start_a_rewrite(first, view)
    view.refresh(force=True)
    assert view._shadow is not None
    first.close()
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / ("events.sqlite3" + suffix)).unlink(missing_ok=True)
    second = Store(path, Salt.fixed())  # another store (another store_id), with more events than the view has read
    big_store(second, seed=22, n=900)
    view._shadow_step()
    assert view.swaps == 0  # not a mix of two stores
    view.refresh(force=True)
    assert view.rebuilds.get("store_replaced") == 1 and view._shadow is None
    caught_up(view)
    assert_same_as_fresh(view, path)
    second.close()


def test_f2_the_swap_waits_until_the_shadow_has_caught_up_with_what_the_main_view_read_meanwhile(store):
    """While a step reads off the lock the main view goes on reading. The step catches up (under the lock, a few events)
    before it swaps, so the newest runs never vanish from an answer, and the swap happens in that same step."""
    big_store(store)
    view = view_of(store.path, cls=GatedView)
    caught_up(view)
    waiting = da.run_id(CC, 61)
    seen = {}

    def gate():  # the main view reads a new waiting run while the shadow is between its read and its swap
        store.append([da.started(waiting, to_ts(NOW - timedelta(minutes=1))),
                      da.status(waiting, to_ts(NOW - timedelta(seconds=30)), "waiting_approval", "permission prompt")])
        view.refresh(force=True)  # (its own kick finds the step running: dropped)
        seen["main"], seen["shadow"] = view.state().seq, view._shadow.seq
        assert waiting in {i["run_id"] for i in api.attention(view, "off", NOW)["items"]}

    view.gate = gate
    fill = start_a_rewrite(store, view)
    view.refresh(force=True)  # the rewrite; the inline runner runs the first step: the gate, then the swap
    assert seen["shadow"] < seen["main"]  # the shadow really was behind
    assert view.swaps == 1 and view._shadow is None and view.state().seq >= seen["main"]
    assert waiting in {i["run_id"] for i in api.attention(view, "off", NOW)["items"]}
    assert view.state().meta[fill]["project"] == "l:Fill"
    assert_same_as_fresh(view, store.path)


def test_f2_a_rewrite_during_a_step_rebuilds_once_more_after_the_swap(store):
    """A rewrite of a row the shadow has already read, while it is off the lock: the dirty flag (HC-app) starts one more
    rebuild once it is swapped in, so the view ends up with both rewrites."""
    early, early_ts = da.run_id(CC, 70), to_ts(NOW - timedelta(days=1))
    store.append([da.started(early, early_ts)])
    big_store(store)
    view = view_of(store.path, cls=GatedView)
    caught_up(view)

    def gate():
        store.append([da.started(early, early_ts, project="Early")])  # read by the shadow already: it misses it
        view.refresh(force=True)  # the main view sees the new generation: the shadow under way is marked dirty
        assert view._shadow_dirty

    view.gate = gate
    late = start_a_rewrite(store, view, n=71, project="Late")
    view.refresh(force=True)
    assert view.swaps == 1 and view.rebuilds == {"rewritten": 2} and view._shadow is not None  # the second rebuild
    assert view.state().meta[early]["project"] is None  # what the first one missed...
    for _ in range(5):
        view.refresh(force=True)
    assert view.swaps == 2 and view._shadow is None
    assert view.state().meta[early]["project"] == "l:Early" and view.state().meta[late]["project"] == "l:Late"
    assert_same_as_fresh(view, store.path)


def test_f2_a_wipe_during_a_step_drops_the_shadow_and_it_is_never_swapped_in(store):
    big_store(store)
    view = view_of(store.path, cls=GatedView)
    caught_up(view)
    after = da.run_id(CC, 62)

    def gate():
        store.wipe()
        store.append([da.started(after, to_ts(NOW - timedelta(minutes=1))),
                      da.status(after, to_ts(NOW - timedelta(seconds=20)), "waiting_input")])
        view.refresh(force=True)  # the deletion check: a reset, which drops the shadow under way
        assert view._shadow is None

    view.gate = gate
    start_a_rewrite(store, view)
    view.refresh(force=True)
    assert view.swaps == 0 and view.rebuilds.get("deleted") == 1
    live = api.live(view, "off", NOW)
    assert {r["run_id"] for g in live["groups"] for r in g["runs"]} == {after}  # nothing from before the wipe
    assert_same_as_fresh(view, store.path)


def test_f2_a_rebuild_with_antigravity_usage_is_swapped_in_only_once_priced(tmp_path):
    """The reprice gate (HC-app) holds off the lock too: a shadow whose Antigravity usage is not priced yet is not
    swapped in, so the first answer after a swap never shows its costs as unknown."""
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    runs = [da.run_id(AG, 300 + i) for i in range(6)]
    store.append([da.started(r, to_ts(NOW - timedelta(hours=2)), kind=AG, model=None) for r in runs])
    store.append([da.usage(r, to_ts(NOW - timedelta(minutes=30 + i)), i, kind=AG, model="other", billing="api",
                           tokens=(2000, 600, 20000, 0))
                  for i, r in enumerate(runs)])
    tick = [1000.0]

    def mono():
        tick[0] += 0.2  # every call costs 0.2 s: a reprice prices one run per call (at least one), then stops
        return tick[0]

    view = view_of(store.path, mono=mono, rebuild_every_s=1e9, **api.a6_pricing(billing_path=tmp_path / "billing.json"))
    caught_up(view)
    priced = api.usage(view, "off", NOW)["windows"]["today"]["kinds"][AG]["cost"]
    start_a_rewrite(store, view, n=399)
    steps = 0
    while view._shadow is not None or not view.swaps:
        view.refresh(force=True)
        steps += 1
        assert not view.state().ag_pending  # the served view, before and after the swap: always fully priced
        assert api.usage(view, "off", NOW)["windows"]["today"]["kinds"][AG]["cost"] == priced
        assert steps < 50
    assert steps > 1  # it took more than one step to price
    store.close()


class PricedGateView(api.AgentsView):
    """`gate()` runs once right AFTER the shadow's off-lock pricing, before the step takes the lock to swap."""

    gate = None

    def _reprice(self, state, deadline=float("inf")):
        done = super()._reprice(state, deadline)
        if state is not self._state and state is self._shadow and self.gate is not None:
            gate, self.gate = self.gate, None
            gate()
        return done


def test_f2_a_billing_change_during_a_step_is_priced_before_the_swap_though_the_shadow_is_level(tmp_path):
    """Second review: the step prices the shadow off the lock; billing.json may change before it takes the lock. With
    no events since, the shadow is level (no catch-up), and the swap still re-checks the pricing under the lock, so the
    swapped-in view is never priced with the old billing."""
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    solo = da.run_id(AG, 310)
    store.append([da.started(solo, to_ts(NOW - timedelta(hours=1)), kind=AG, model=None),
                  da.usage(solo, to_ts(NOW - timedelta(minutes=30)), 1, kind=AG, model="other", billing="api",
                           tokens=(2000, 600, 20000, 0))])
    billing = tmp_path / "billing.json"
    view = view_of(store.path, cls=PricedGateView, **api.a6_pricing(billing_path=billing))
    caught_up(view)
    before = api.usage(view, "off", NOW)["windows"]["today"]["kinds"][AG]["cost"]["usd"]
    seen = {}

    def gate():
        billing.write_text(json.dumps(
            {"version": 1, "billing": {}, "assumed_models": {"antigravity": {"solo": "gemini-3.1-pro-preview"}}}),
            encoding="utf-8")
        view.refresh(force=True)  # the main view reads the new billing and re-prices (its own kick: dropped)
        seen["main"], seen["shadow"] = view.state().seq, view._shadow.seq
        seen["usd"] = api.usage(view, "off", NOW)["windows"]["today"]["kinds"][AG]["cost"]["usd"]

    view.gate = gate
    start_a_rewrite(store, view)
    view.refresh(force=True)  # the rewrite; the inline runner runs the step: pricing, the gate, then the swap
    assert seen["shadow"] == seen["main"] and seen["usd"] != before  # level, and the main view had the new price
    assert view.swaps == 1 and view._shadow is None
    assert view.state().ag_settings == view._settings and not view.state().ag_pending
    assert api.usage(view, "off", NOW)["windows"]["today"]["kinds"][AG]["cost"]["usd"] == seen["usd"]
    assert api.usage(view, "off", NOW) == fresh_usage(store.path, "off", NOW, **api.a6_pricing(billing_path=billing))
    store.close()


def test_f2_a_give_up_drops_only_the_failed_shadow_never_a_fresh_one_started_meanwhile(store):
    """Second review: the step that fails for the MAX_FAILED_STEPS-th time gives up the shadow IT picked up. A reset and
    a fresh rebuild between its failure and the give-up's lock leave a new shadow, which is kept. Health counts it."""
    big_store(store)
    view = view_of(store.path, shadow_runner=lambda step: None)  # steps are run by hand here
    caught_up(view)
    start_a_rewrite(store, view)
    view.refresh(force=True)
    picked, fresh = view._shadow, api._State()
    assert picked is not None
    view._failed_in_a_row = api.MAX_FAILED_STEPS - 1
    real, replace = view._reprice, [True]

    def fail_after_a_fresh_one_starts(state, deadline=float("inf")):
        if state is picked:
            if replace[0]:
                with view._lock:
                    view._shadow = fresh  # (a reset dropped the picked one and a new rebuild started)
            raise RuntimeError("step bug")
        return real(state, deadline)

    view._reprice = fail_after_a_fresh_one_starts
    view._logged_step(view._shadow_step)
    assert view._shadow is fresh  # kept
    assert view.shadow_errors == 1 and view._failed_in_a_row == 0
    assert api.health(view, None, NOW)["shadow_errors"] == 1  # a count only
    view._shadow, replace[0] = picked, False
    view._failed_in_a_row = api.MAX_FAILED_STEPS - 1
    view._logged_step(view._shadow_step)  # the shadow that failed is still the view's: given up
    assert view._shadow is None and view.shadow_errors == 2


# --- F4: the usage answer cache ---------------------------------------------------------------------------------------------
def usage_store(store):
    claude, gem = da.run_id(CC, 20), da.run_id(AG, 21)
    store.append([
        da.usage(claude, to_ts(NOW - timedelta(hours=1)), 1, tokens=(10, 20, 30, 40)),
        da.usage(claude, to_ts(NOW - timedelta(hours=6)), 2, tokens=(1, 1, 1, 1), model="claude-opus-5-5"),
        da.usage(claude, to_ts(NOW - timedelta(days=3)), 3, tokens=(100, 0, 0, 0)),
        da.usage(gem, to_ts(NOW - timedelta(minutes=5)), 5, kind=AG, model="gemini-3-pro", tokens=(7, 7, 0, 0),
                 billing="api"),
    ])


def flat(cost):
    def pricer(data, ts, *, kind):
        return api.Price(cost * (data["input"] + data["output"]), "estimated:test-1")
    return pricer


@pytest.fixture
def builds(monkeypatch):
    """Counts the usage aggregations (cache misses)."""
    count = [0]
    real = api._usage_windows

    def counting(*args, **kwargs):
        count[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(api, "_usage_windows", counting)
    return count


def fresh_usage(path, level, now, **kw):
    other = view_of(path, **kw)
    caught_up(other)
    return api.usage(other, level, now)


def key_of(view, level="off", now=NOW, kinds=(CC, AG)):
    with view._lock:
        return api._usage_key(view, view.state(), level, api._local_bounds(now, view.local_tz), now, kinds)


def test_f4_the_cache_key_changes_with_each_input(store, tmp_path):
    usage_store(store)
    billing = ["subscription"]
    view = view_of(store.path, pricer=flat(0.01), billing_for=lambda kind: billing[0])
    caught_up(view)
    base = key_of(view)
    assert key_of(view) == base  # stable while nothing moves
    changed = []  # (input, the key before, the key after)
    changed.append(("level", base, key_of(view, level="semi")))
    changed.append(("kinds", base, key_of(view, kinds=(CC,))))
    changed.append(("local day", base, key_of(view, now=NOW + timedelta(hours=10))))
    assert key_of(view, now=NOW + timedelta(hours=4)) == base  # the same day: the five-hour edge is checked apart
    minus5 = view_of(store.path, local_tz=timezone(timedelta(hours=-5)))  # 10:00 local: 00:30 UTC is still today here
    minus5.refresh(force=True)
    utc_tomorrow = key_of(minus5, now=NOW + timedelta(hours=9, minutes=30))
    assert utc_tomorrow[4] == key_of(minus5)[4]  # the local day did not change...
    changed.append(("UTC day", key_of(minus5), utc_tomorrow))  # ...the UTC day did
    billing[0] = "api"
    assert key_of(view) == base  # labels are cached until the next refresh...
    view.refresh(force=True)
    changed.append(("billing", base, key_of(view)))  # ...which reads the billing setting again
    billing[0] = "subscription"
    view.refresh(force=True)
    assert key_of(view) == base
    store.append([da.usage(RUNS[1], to_ts(NOW - timedelta(minutes=1)), 77)])
    view.refresh(force=True)
    changed.append(("seq", base, key_of(view)))
    for name, bump in (("swaps", lambda: setattr(view, "swaps", view.swaps + 1)),
                       ("reprices", lambda: setattr(view, "reprices", view.reprices + 1)),
                       ("resets", lambda: view.reset("test"))):
        before = key_of(view)
        bump()
        changed.append((name, before, key_of(view)))
    for name, before, after in changed:
        assert before != after, name


@pytest.mark.parametrize("level", api.PRIVACY_LEVELS)
def test_f4_a_cached_answer_equals_a_fresh_one_and_a_hit_does_not_walk_the_records(store, builds, level):
    usage_store(store)
    store.append(mixed_events(random.Random(31), 400, RUNS))
    view = view_of(store.path, pricer=flat(0.01))
    first = api.usage(view, level, NOW)
    second = api.usage(view, level, NOW)
    assert builds[0] == 1  # the second answer came from the cache
    assert first == second == fresh_usage(store.path, level, NOW, pricer=flat(0.01))
    later = NOW + timedelta(minutes=20)  # the five-hour edge moved, but no counted record left the window
    assert api.usage(view, level, later) == fresh_usage(store.path, level, later, pricer=flat(0.01))
    other = "semi" if level != "semi" else "full"
    assert api.usage(view, other, NOW) == fresh_usage(store.path, other, NOW, pricer=flat(0.01))  # per level


def test_f4_a_record_leaving_the_five_hour_window_is_a_miss(store, builds):
    usage_store(store)
    view = view_of(store.path)
    api.usage(view, "off", NOW)
    later = NOW + timedelta(hours=4, minutes=30)  # the claude record at NOW-1h leaves the five-hour window; same day
    answer = api.usage(view, "off", later)
    assert answer == fresh_usage(store.path, "off", later)
    assert answer["windows"]["five_hours"]["kinds"].get(CC) is None
    assert answer["windows"]["five_hours"]["since"] == to_ts(later - timedelta(hours=5))


def test_f4_a_reported_record_leaving_the_five_hour_window_is_a_miss(store):
    """Review R1: the five-hour edge counts the ledger's records (usage.reported, A3d) too, not only the estimates."""
    store.append([da.usage(RUNS[0], to_ts(NOW - timedelta(hours=7)), 1)])  # outside the window: only the ledger is in
    view = view_of(store.path)
    caught_up(view)
    view.state().reported.append(api._Usage(to_ts(NOW - timedelta(hours=1)), RUNS[0], "claude-code-3p", "other",
                                            (10, 0, 0, 0), 0.25, "reported"))
    assert api.usage(view, "off", NOW)["windows"]["five_hours"]["reported"]["claude-code-3p"]["input"] == 10
    later = NOW + timedelta(hours=4, minutes=30)  # the same day; the ledger record has left the window
    answer = api.usage(view, "off", later)
    assert answer["windows"]["five_hours"]["reported"] == {}
    assert answer["windows"]["today"]["reported"]["claude-code-3p"]["input"] == 10


def test_f4_a_clock_that_goes_back_is_a_miss(store):
    usage_store(store)
    view = view_of(store.path)
    api.usage(view, "off", NOW + timedelta(hours=4, minutes=30))
    assert api.usage(view, "off", NOW) == fresh_usage(store.path, "off", NOW)


def test_f4_the_day_boundary_new_events_and_a_billing_change_are_misses(store, builds):
    usage_store(store)
    billing = ["subscription"]
    view = view_of(store.path, pricer=flat(0.01), billing_for=lambda kind: billing[0])
    api.usage(view, "off", NOW)
    tomorrow = NOW + timedelta(hours=10)  # 01:00 the next day: "today" is a new day
    assert api.usage(view, "off", tomorrow) == fresh_usage(store.path, "off", tomorrow, pricer=flat(0.01),
                                                          billing_for=lambda kind: billing[0])
    store.append([da.usage(RUNS[2], to_ts(NOW - timedelta(minutes=3)), 88, tokens=(5, 5, 5, 5))])
    view.refresh(force=True)
    assert api.usage(view, "off", NOW) == fresh_usage(store.path, "off", NOW, pricer=flat(0.01),
                                                     billing_for=lambda kind: billing[0])
    billing[0] = "credits"
    view.refresh(force=True)
    answer = api.usage(view, "off", NOW)
    assert answer["windows"]["today"]["kinds"][CC]["cost"]["label"] == "estimate (credits)"
    assert answer == fresh_usage(store.path, "off", NOW, pricer=flat(0.01), billing_for=lambda kind: billing[0])


def test_f4_the_utc_day_bound_of_pruned_history_is_a_miss(store):
    """run.summary days count up to the UTC day of `now`, which can change while the local day does not."""
    old = NOW - timedelta(days=100)
    run = da.run_id(CC, 50)
    store.append([da.started(run, to_ts(old)), da.usage(run, to_ts(old), 1)])
    store.append([da.usage(RUNS[0], to_ts(NOW - timedelta(minutes=1)), 2)])
    minus5 = timezone(timedelta(hours=-5))
    view = view_of(store.path, local_tz=minus5)
    caught_up(view)
    # a pruned run's summary day is "tomorrow" in UTC: a planted shape, but the code path is what is tested
    view.state().summary_days.append(((NOW + timedelta(days=1)).date().isoformat(), run, CC, "other", (9, 0, 0, 0)))
    before = api.usage(view, "off", NOW)
    assert before["windows"]["today"]["kinds"][CC]["input"] == api.usage(view, "off", NOW)["windows"]["today"][
        "kinds"][CC]["input"]
    after_utc_midnight = NOW + timedelta(hours=9, minutes=30)  # 00:30 UTC tomorrow, 19:30 local today
    answer = api.usage(view, "off", after_utc_midnight)
    assert answer["windows"]["today"]["kinds"][CC]["input"] == before["windows"]["today"]["kinds"][CC]["input"] + 9


def test_f4_a_reset_back_to_the_same_seq_is_a_miss(tmp_path, builds):
    """The store replaced by another one with as many events: seq and swaps are the same again, the content is not."""
    path = tmp_path / "events.sqlite3"
    first = Store(path, Salt.fixed())
    first.append([da.usage(RUNS[0], to_ts(NOW - timedelta(minutes=10)), 1, tokens=(1, 0, 0, 0))])
    first.close()
    view = view_of(path)
    assert api.usage(view, "off", NOW)["windows"]["today"]["kinds"][CC]["input"] == 1
    for suffix in ("", "-wal", "-shm"):
        try:
            (tmp_path / ("events.sqlite3" + suffix)).unlink()
        except FileNotFoundError:
            pass
    second = Store(path, Salt.fixed())
    second.append([da.usage(RUNS[0], to_ts(NOW - timedelta(minutes=10)), 2, tokens=(5, 0, 0, 0))])
    second.close()
    view.refresh(force=True)
    assert view.rebuilds.get("store_replaced") == 1 and view.swaps == 0 and view.state().seq == 1
    assert api.usage(view, "off", NOW)["windows"]["today"]["kinds"][CC]["input"] == 5


def test_f4_a_swap_that_changes_usage_with_seq_unmoved_is_a_miss(store):
    usage_store(store)
    view = view_of(store.path)
    caught_up(view)
    assert "claude-haiku-5" not in json.dumps(api.usage(view, "off", NOW))
    conn = sqlite3.connect(store.path)  # an in-place rewrite of a usage row's model, with the generation bumped
    for seq, body in conn.execute("SELECT seq, body FROM events WHERE type = 'usage'").fetchall():
        event = json.loads(body)
        event["data"]["model"] = "claude-haiku-5"
        conn.execute("UPDATE events SET body = ? WHERE seq = ?", (json.dumps(event), seq))
    conn.execute("INSERT INTO meta(key, value) VALUES ('rewrite_gen', '1') ON CONFLICT(key) DO UPDATE SET "
                 "value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)")
    conn.commit()
    conn.close()
    seq = view.state().seq
    caught_up(view)
    view.refresh(force=True)
    assert view.swaps == 1 and view.state().seq == seq
    assert "claude-haiku-5" in json.dumps(api.usage(view, "off", NOW))


def test_f4_an_antigravity_re_pricing_with_seq_unmoved_is_a_miss(tmp_path):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    solo = da.run_id(AG, 60)
    store.append([da.started(solo, to_ts(NOW - timedelta(hours=1)), kind=AG, model=None),
                  da.usage(solo, to_ts(NOW - timedelta(minutes=30)), 1, kind=AG, model="other", billing="api",
                           tokens=(2000, 600, 20000, 0))])
    view = view_of(store.path, **api.a6_pricing(billing_path=tmp_path / "billing.json"))
    before = api.usage(view, "off", NOW)["windows"]["today"]["kinds"][AG]["cost"]["usd"]
    (tmp_path / "billing.json").write_text(json.dumps(
        {"version": 1, "billing": {}, "assumed_models": {"antigravity": {"solo": "gemini-3.1-pro-preview"}}}),
        encoding="utf-8")
    view.refresh(force=True)
    after = api.usage(view, "off", NOW)["windows"]["today"]["kinds"][AG]["cost"]["usd"]
    assert after != before and view.reprices >= 2
    assert api.usage(view, "off", NOW) == fresh_usage(store.path, "off", NOW,
                                                     **api.a6_pricing(billing_path=tmp_path / "billing.json"))
    store.close()


def test_f4_an_answer_changed_by_its_caller_never_changes_the_cache(store):
    usage_store(store)
    view = view_of(store.path)
    first = api.usage(view, "off", NOW)
    first["windows"]["today"]["kinds"][CC]["input"] = -1
    first["windows"]["today"]["kinds"][CC]["cost"]["label"] = "planted"
    assert api.usage(view, "off", NOW) == fresh_usage(store.path, "off", NOW)


def test_f4_the_labels_are_read_once_per_kind_inside_the_answer_s_lock_block(store, monkeypatch):
    usage_store(store)
    store.append(mixed_events(random.Random(32), 200, RUNS))
    view = view_of(store.path, pricer=flat(0.01))
    caught_up(view)
    calls, outside = [], []
    real = view.cost_label

    def label(kind):
        calls.append(kind)
        if not view._lock._is_owned():
            outside.append(kind)
        return real(kind)

    monkeypatch.setattr(view, "cost_label", label)
    api.usage(view, "full", NOW)
    assert not outside  # never after the block (each call took the lock again, behind any refresh)
    assert len(calls) <= 2 * 2  # the key's and the build's reads, per kind: never once per row
    calls.clear()
    api.usage(view, "full", NOW)  # a hit: only the key's reads
    assert sorted(calls) == [AG, CC]
