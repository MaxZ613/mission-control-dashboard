"""Refresher behaviour: timeouts, the hung-thread guard, single-flight, late results, lifespan and shutdown.

Everything goes through the public surface: `Refresher.refresh_*` / `aclose` / `run_forever`, `create_app`
with `TestClient`, the cache, and the worker threads' public names (`fetch-weather` / `fetch-finance`).
"""

import asyncio
import logging
import os
import subprocess
import sys
import threading
import time

import children
import pytest
from fastapi.testclient import TestClient
from helpers import (
    HN_OK, NEWS_OK, ROOT, SYSTEM_OK, kill_tree, T0, T0_ISO, WEATHER_OK, FakeClock, Hang, Script, async_wait_until, fetch_threads, fetch_threads_done,
    finance_result, make_app, make_refresher, wait_until,
)

import server
from core.errors import SourceUnavailable
from core.weather import WeatherUnavailable

SLOW = 0.1  # fetch_timeout_s used where a fetch is meant to time out


def refresh_method(refresher, key):
    return refresher.refresh_weather if key == "weather" else refresher.refresh_finance


# --- timeouts and the hung-thread guard ------------------------------------------------------------------

def test_a_hung_fetch_times_out_then_the_guard_blocks_a_second_thread_until_it_ends():
    hang = Hang()
    weather = Script(WEATHER_OK, hang, WEATHER_OK)
    clock = FakeClock()
    with TestClient(make_app(weather=weather, clock=clock, fetch_timeout_s=SLOW)) as client:
        try:
            assert client.post("/api/weather/refresh").status_code == 200
            clock.advance(minutes=1)
            timed_out = client.post("/api/weather/refresh").json()  # the second fetch hangs
            assert timed_out["error"] == "timeout after 0.1s" and timed_out["stale"] is True
            assert (timed_out["temperature"], timed_out["fetched_at"]) == (47.9, T0_ISO)
            assert [(t.name, t.daemon) for t in fetch_threads()] == [("fetch-weather", True)]  # daemon: cannot block exit

            blocked = client.post("/api/weather/refresh").json()  # still running: no new thread
            assert blocked["error"] == "previous fetch still running (last error: timeout after 0.1s)"
            assert (blocked["stale"], blocked["temperature"]) == (True, 47.9)
            assert client.post("/api/weather/refresh").json()["error"] == blocked["error"]  # the message does not nest
            assert weather.calls == 2
        finally:
            hang.gate.set()
        assert wait_until(fetch_threads_done)
        assert wait_until(lambda: client.get("/api/weather").json()["stale"] is False)  # the late result landed
        resumed = client.post("/api/weather/refresh").json()
    assert weather.calls == 3 and (resumed["stale"], resumed["error"]) == (False, None)


def test_the_hung_guard_is_per_key():
    hang = Hang()
    with TestClient(make_app(weather=Script(hang), fetch_timeout_s=SLOW)) as client:
        try:
            client.post("/api/weather/refresh")  # times out and stays hung
            finance = client.post("/api/finance/refresh")  # finance is not held back by weather's thread
            assert finance.status_code == 200 and finance.json()["error"] is None
        finally:
            hang.gate.set()
        assert wait_until(fetch_threads_done)


def test_a_hung_finance_fetch_keeps_the_merged_data_and_flags_every_ticker_stale():
    hang = Hang(finance_result({"VOO": 1.0}))
    finance = Script(finance_result({"VOO": 600.0, "SCHD": 30.0}), hang)
    with TestClient(make_app(finance=finance, fetch_timeout_s=SLOW)) as client:
        try:
            client.post("/api/finance/refresh")
            timed_out = client.post("/api/finance/refresh").json()
            voo, schd = client.get("/api/finance/VOO").json(), client.get("/api/finance/SCHD").json()
            blocked = client.post("/api/finance/refresh").json()
        finally:
            hang.gate.set()
        assert wait_until(fetch_threads_done)
        assert wait_until(lambda: client.get("/api/finance/VOO").json()["stale"] is False)  # late result lands
    assert timed_out["error"] == "timeout after 0.1s" and set(timed_out["tickers"]) == {"VOO", "SCHD"}
    assert (voo["stale"], voo["error"], voo["price"]) == (True, "timeout after 0.1s", 600.0)
    assert schd["stale"] is True and schd["error"] == "timeout after 0.1s"
    assert blocked["error"] == "previous fetch still running (last error: timeout after 0.1s)"
    assert blocked["tickers"]["VOO"]["price"] == 600.0 and blocked["tickers"]["VOO"]["stale"] is True


@pytest.mark.parametrize("timeout_s, message", [(0.05, "timeout after 0.05s"), (1.0, "timeout after 1s")])
def test_the_timeout_message_names_the_timeout(timeout_s, message):
    async def scenario():
        hang = Hang()
        cache, refresher, _ = make_refresher(weather=Script(hang), timeout_s=timeout_s if timeout_s < 1 else 1.0)
        try:
            await refresher.refresh_weather()
            return cache.get("weather")
        finally:
            hang.gate.set()
            await async_wait_until(fetch_threads_done)

    entry = asyncio.run(scenario())
    assert entry.error == message and entry.data is None and entry.stale


def test_a_thread_that_cannot_start_is_a_recorded_failure(monkeypatch):
    class Broken:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(server.threading, "Thread", Broken)

    async def scenario():
        cache, refresher, _ = make_refresher()
        await refresher.refresh_weather()
        await refresher.refresh_weather()  # the guard must not be left set by the failed start
        return cache.get("weather")

    assert asyncio.run(scenario()).error == "unexpected error: RuntimeError"


# --- unexpected failures ------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "key, steps, error",
    [
        ("weather", [WEATHER_OK, ZeroDivisionError("x")], "unexpected error: ZeroDivisionError"),
        ("weather", [WEATHER_OK, SystemExit(1)], "unexpected error: SystemExit"),
        ("weather", [WEATHER_OK, None], "unexpected error: TypeError"),
        ("weather", [WEATHER_OK, [1, 2]], "unexpected error: TypeError"),
        ("weather", [TimeoutError("inner")], "unexpected error: TimeoutError"),  # not mistaken for the fetch timeout
        ("weather", [WEATHER_OK, WeatherUnavailable("METAR: HTTP 500")], "METAR: HTTP 500"),  # the one known failure
        ("finance", [finance_result({"VOO": 600.0}), RuntimeError("x")], "unexpected error: RuntimeError"),
        ("finance", [finance_result({"VOO": 600.0}), TimeoutError("x")], "unexpected error: TimeoutError"),
    ],
)
def test_failures_are_recorded_and_the_old_data_is_kept(key, steps, error):
    async def scenario():
        cache, refresher, _ = make_refresher(**{key: Script(*steps)}, timeout_s=5)
        await refresh_method(refresher, key)()
        first = cache.get(key)
        await refresh_method(refresher, key)()
        return first, cache.get(key)

    first, entry = asyncio.run(scenario())
    assert entry.error == error and entry.stale is True
    def served(e):  # what a reader sees: the weather payload, or the finance prices (tickers get flagged stale)
        if e.data is None or key == "weather":
            return e.data
        return {s: t["price"] for s, t in e.data["tickers"].items()}

    assert served(entry) == served(first)  # whatever was good before is still served


@pytest.mark.parametrize("trigger", ["fetcher", "run_forever", "late-garbage"])
def test_unexpected_errors_are_logged_at_error_level_by_the_server_logger(caplog, trigger):
    async def scenario():
        if trigger == "fetcher":
            _, refresher, _ = make_refresher(weather=Script(ZeroDivisionError("x")))
            await refresher.refresh_weather()
        elif trigger == "run_forever":
            _, refresher, _ = make_refresher()

            async def broken(key):
                raise RuntimeError("cycle")

            refresher.refresh = broken
            task = asyncio.ensure_future(refresher.run_forever())
            await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        else:
            hang = Hang("not a dict")
            _, refresher, _ = make_refresher(weather=Script(hang), timeout_s=0.05)
            await refresher.refresh_weather()
            hang.gate.set()
            await async_wait_until(fetch_threads_done)
            await asyncio.sleep(0.1)

    with caplog.at_level(logging.WARNING, logger="server"):
        asyncio.run(scenario())
    assert any(r.name == "server" and r.levelno >= logging.ERROR for r in caplog.records)


# --- single-flight ------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "key, result, expected_error",
    [
        ("weather", WEATHER_OK, None),
        ("finance", finance_result({"VOO": 600.0}), None),
        ("weather", WeatherUnavailable("both down"), "both down"),
    ],
    ids=["weather-success", "finance-success", "weather-failure"],
)
def test_concurrent_refreshes_of_one_key_share_one_fetch_and_outcome(key, result, expected_error):
    async def scenario():
        hang = Hang(result)
        script = Script(hang)
        cache, refresher, _ = make_refresher(**{key: script})
        try:
            waiters = [asyncio.ensure_future(refresh_method(refresher, key)()) for _ in range(3)]
            assert await async_wait_until(hang.started.is_set)
            await asyncio.sleep(0.05)  # give a (buggy) second fetch time to start
            assert script.calls == 1 and not any(w.done() for w in waiters)  # the waiters really wait
        finally:
            hang.gate.set()
        await asyncio.gather(*waiters)
        return script, cache.get(key)

    script, entry = asyncio.run(scenario())
    assert script.calls == 1 and entry.error == expected_error and entry.stale is (expected_error is not None)


def test_sequential_refreshes_each_fetch_and_refresh_all_runs_both_keys_together():
    async def scenario():
        weather = Script(WEATHER_OK)
        _, refresher, _ = make_refresher(weather=weather)
        await refresher.refresh_weather()
        await refresher.refresh_weather()
        hang = Hang()
        cache, refresher2, _ = make_refresher(weather=Script(hang), finance=Script(finance_result({"VOO": 600.0})))
        try:
            everything = asyncio.ensure_future(refresher2.refresh_all())
            # finance lands while weather is still blocked: the keys are not run one after the other
            assert await async_wait_until(lambda: cache.get("finance") is not None)
            assert hang.started.is_set() and not everything.done()
        finally:
            hang.gate.set()
        await everything
        return weather.calls, cache.get("weather"), cache.get("finance")

    calls, weather, finance = asyncio.run(scenario())
    assert calls == 2 and weather.data == WEATHER_OK and "VOO" in finance.data["tickers"]


def test_cancelling_one_waiter_does_not_cancel_the_shared_fetch():
    async def scenario():
        hang = Hang()
        script = Script(hang)
        cache, refresher, _ = make_refresher(weather=script)
        try:
            first = asyncio.ensure_future(refresher.refresh_weather())
            second = asyncio.ensure_future(refresher.refresh_weather())
            assert await async_wait_until(hang.started.is_set)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert not second.done()
        finally:
            hang.gate.set()
        await second
        return script.calls, cache.get("weather")

    calls, entry = asyncio.run(scenario())
    assert calls == 1 and entry.data == WEATHER_OK and not entry.stale


def test_aclose_cancels_waiters_and_a_worker_that_finishes_afterwards_writes_nothing():
    async def scenario():
        hang = Hang()
        cache, refresher, _ = make_refresher(weather=Script(hang))
        waiter = asyncio.ensure_future(refresher.refresh_weather())
        assert await async_wait_until(hang.started.is_set)
        await refresher.aclose()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        hang.gate.set()
        assert await async_wait_until(fetch_threads_done)
        await asyncio.sleep(0.1)  # negative check: give a (buggy) late write time to happen
        return cache.get("weather")

    assert asyncio.run(scenario()) is None


# --- late results -------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "key, late, good",
    [
        ("weather", {**WEATHER_OK, "temperature": 51.5}, True),
        ("finance", finance_result({"VOO": 601.0, "SCHD": 31.0}), True),
        ("weather", WeatherUnavailable("late boom"), False),
        ("finance", RuntimeError("late boom"), False),
        ("weather", "not a dict", False),
    ],
    ids=["weather-good", "finance-good", "weather-late-failure", "finance-late-failure", "garbage"],
)
def test_a_result_that_arrives_after_the_timeout_is_stored_only_if_it_is_good(key, late, good):
    async def scenario():
        hang = Hang(late)
        clock = FakeClock()
        cache, refresher, _ = make_refresher(**{key: Script(hang)}, timeout_s=0.05, clock=clock)
        await refresh_method(refresher, key)()
        timed_out = cache.get(key)
        clock.advance(minutes=2)
        hang.gate.set()
        if good:
            assert await async_wait_until(lambda: cache.get(key).data is not None)
        else:
            assert await async_wait_until(fetch_threads_done)
            await asyncio.sleep(0.1)
        return timed_out, cache.get(key)

    timed_out, final = asyncio.run(scenario())
    assert timed_out.error == "timeout after 0.05s" and timed_out.data is None
    if good:
        assert (final.stale, final.error) == (False, None) and final.fetched_at == T0.replace(minute=42)
        assert (final.data["temperature"] == 51.5) if key == "weather" else (set(final.data["tickers"]) == {"VOO", "SCHD"})
    else:
        assert final == timed_out  # the timeout error stays; nothing was stored


@pytest.mark.parametrize("key", ["weather", "finance"])
def test_a_newer_success_that_lands_before_a_late_result_wins(key):
    # Widens the window between "flag cleared" and "result handed to the loop": the hand-off is held
    # back on a gate so a second fetch can run and succeed in between.
    async def scenario():
        handoff_gate, handoff_waiting, first_seen = threading.Event(), threading.Event(), []
        if key == "weather":
            old, new = Hang({**WEATHER_OK, "temperature": 1.0}), {**WEATHER_OK, "temperature": 99.0}
        else:
            old, new = Hang(finance_result({"VOO": 1.0})), finance_result({"VOO": 99.0})
        cache, refresher, _ = make_refresher(**{key: Script(old, new)}, timeout_s=0.05)
        loop = asyncio.get_running_loop()
        real = loop.call_soon_threadsafe

        def gated(callback, *args):
            if not first_seen:  # only the old worker's hand-off is held back
                first_seen.append(1)
                handoff_waiting.set()
                handoff_gate.wait(10)
            return real(callback, *args)

        loop.call_soon_threadsafe = gated
        try:
            await refresh_method(refresher, key)()  # the old fetch times out
            old.gate.set()
            assert await async_wait_until(handoff_waiting.is_set)  # old worker finished; its hand-off is blocked
            await refresh_method(refresher, key)()  # a newer fetch starts and succeeds meanwhile
        finally:
            handoff_gate.set()
            loop.call_soon_threadsafe = real
        await asyncio.sleep(0.1)  # the old result is delivered now; it must be ignored
        return cache.get(key)

    entry = asyncio.run(scenario())
    value = entry.data["temperature"] if key == "weather" else entry.data["tickers"]["VOO"]["price"]
    assert value == 99.0 and entry.stale is False and entry.error is None


def test_a_slow_but_working_source_fills_the_cache_instead_of_timing_out_forever():
    class Slow:
        calls = 0

        def __call__(self):
            Slow.calls += 1
            time.sleep(0.3)
            return WEATHER_OK

    with TestClient(make_app(weather=Slow(), fetch_timeout_s=SLOW)) as client:
        first = client.post("/api/weather/refresh")
        assert first.status_code == 503 and first.json()["detail"]["error"] == "timeout after 0.1s"
        assert wait_until(lambda: client.get("/api/weather").status_code == 200, timeout=3.0)
        body = client.get("/api/weather").json()
    assert (body["stale"], body["error"], body["temperature"]) == (False, None, 47.9)
    assert Slow.calls == 1  # the guard stopped a second thread from starting while the first ran


def test_a_late_result_after_the_whole_event_loop_closed_is_dropped_quietly():
    hang, state = Hang(), {}

    async def scenario():
        state["cache"] = make_refresher(weather=Script(hang), timeout_s=0.05)[0:2]
        cache, refresher = state["cache"]
        await refresher.refresh_weather()

    asyncio.run(scenario())  # returns while the fetch thread is still blocked
    hang.gate.set()
    assert wait_until(fetch_threads_done)
    time.sleep(0.05)  # a thread exception would surface as a warning, which this suite turns into an error
    assert state["cache"][0].get("weather").data is None


# --- lifespan and the background loop ---------------------------------------------------------------------------

def test_the_background_loop_refreshes_repeatedly_serves_the_cache_and_stops_cleanly():
    weather, finance = Script(WEATHER_OK), Script(finance_result({"VOO": 600.0}))
    app = make_app(weather=weather, finance=finance, start_refresher=True, refresh_interval_s=0.05)
    with TestClient(app) as client:
        assert wait_until(lambda: weather.calls >= 3 and finance.calls >= 3, timeout=3.0)  # immediately, then on interval
        assert client.get("/api/weather").status_code == 200 and client.get("/api/finance/VOO").status_code == 200
        task = app.state.refresher_task
        assert task is not None and not task.done()
    assert task.cancelled()
    calls_at_exit = weather.calls
    time.sleep(0.2)
    assert weather.calls == calls_at_exit  # nothing keeps refreshing after shutdown


def test_no_background_task_runs_without_start_refresher():
    weather = Script(WEATHER_OK)
    app = make_app(weather=weather, refresh_interval_s=0.01)
    with TestClient(app):
        time.sleep(0.1)
    assert app.state.refresher_task is None and weather.calls == 0


def test_startup_does_not_wait_for_the_first_fetch():
    hang = Hang()
    app = make_app(weather=Script(hang), start_refresher=True, refresh_interval_s=60)
    start = time.monotonic()
    with TestClient(app) as client:
        try:
            assert time.monotonic() - start < 2.0
            assert hang.started.wait(timeout=2)  # the fetch has begun and is blocked
            assert client.get("/api/health").status_code == 200
            assert client.get("/api/weather").status_code == 503
        finally:
            hang.gate.set()


@pytest.mark.machine_dependent("a speed or load bound set for this PC; the spare PC is slower or busier")
def test_leaving_the_lifespan_cancels_the_loop_and_every_in_flight_fetch():
    # Driven by hand so the assertions run right after lifespan exit, before anything else cancels leftovers.
    # (A8) EVERY source hangs: with only weather and finance held, a quick fake (hn, news, system) could still be in
    # flight when `pending` is taken on a loaded machine and then finish normally during shutdown: not "cancelled", a
    # false failure. Held fetches leave nothing in `pending` that can end except by cancellation.
    async def scenario():
        hangs = {"weather": Hang(), "finance": Hang(finance_result({"VOO": 1.0})), "hn": Hang(HN_OK), "news": Hang(NEWS_OK),
                 "system": Hang(SYSTEM_OK)}
        app = make_app(**{key: Script(hang) for key, hang in hangs.items()}, start_refresher=True, refresh_interval_s=60)
        me = asyncio.current_task()
        async with app.router.lifespan_context(app):
            assert await async_wait_until(lambda: all(hang.started.is_set() for hang in hangs.values()))
            pending = asyncio.all_tasks() - {me}  # at least the loop task plus one refresh task per key
            assert len(pending) >= 3 and not any(t.done() for t in pending)
        after = (all(t.cancelled() for t in pending), asyncio.all_tasks() - {me})
        for hang in hangs.values():  # only now let the worker threads end, so asyncio.run can close
            hang.gate.set()
        await async_wait_until(fetch_threads_done)
        return after

    all_cancelled, leftovers = asyncio.run(scenario())
    assert all_cancelled and leftovers == set()


@pytest.mark.parametrize("failure", ["cycle", "fetchers"])
def test_the_background_loop_survives_a_failing_cycle_or_failing_fetchers(failure):
    weather = Script(RuntimeError("one"), RuntimeError("two"), WEATHER_OK) if failure == "fetchers" else Script(WEATHER_OK)
    app = make_app(weather=weather, start_refresher=True, refresh_interval_s=0.02)
    if failure == "cycle":
        real, raised = app.state.refresher.refresh, []

        async def flaky(key):
            if not raised:
                raised.append(1)
                raise RuntimeError("cycle blew up")
            await real(key)

        app.state.refresher.refresh = flaky
    with TestClient(app) as client:
        assert wait_until(lambda: client.get("/api/weather").status_code == 200, timeout=3.0)
        assert wait_until(lambda: client.get("/api/weather").json()["stale"] is False, timeout=3.0)
        assert not app.state.refresher_task.done()


# --- the process really exits (unchanged in intent) --------------------------------------------------------------

HUNG_UVICORN = """
import asyncio, socket, sys, threading, time, urllib.request
import uvicorn
import server

def hang():
    threading.Event().wait()  # never returns

from pathlib import Path
app = server.create_app(weather_fetcher=hang, finance_fetcher=hang, hn_fetcher=hang, news_fetcher=hang, system_fetcher=hang,
                        refresh_interval_s=60, hn_interval_s=60, news_interval_s=60, system_interval_s=60, fetch_timeout_s=0.2,
                        deadlines_path=Path("no-such-dir/d.txt"), archive_path=Path("no-such-dir/a.txt"))
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
srv = uvicorn.Server(config)
t = threading.Thread(target=lambda: asyncio.run(srv.serve()), daemon=False)
t.start()
deadline = time.monotonic() + 90  # generous: under coverage tracing the imports alone take a while
while not srv.started and time.monotonic() < deadline:
    time.sleep(0.02)
assert srv.started, "server did not start"
print(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=30).status, flush=True)
time.sleep(0.5)  # let the first (hung) fetches begin and time out
print("stopping", flush=True)
srv.should_exit = True
t.join(timeout=20)
print("joined" if not t.is_alive() else "STILL ALIVE", flush=True)
if t.is_alive():  # (A8) the failure path ends the process at once (the uvicorn thread is not a daemon), so the test fails
    import os     # with "STILL ALIVE" instead of hanging until the per-test timeout
    os._exit(3)
"""


@pytest.mark.timeout(150)  # (A8) the suite's 30 s also covered the child's start; under load its imports alone took that
def test_the_process_exits_promptly_even_with_hung_fetchers():
    # Only the SHUTDOWN is timed (from the child's "stopping" line to its exit): startup speed depends on the machine
    # (and on coverage tracing, which this child inherits), the bound on shutdown does not.
    with children.spawn([sys.executable, "-c", HUNG_UVICORN], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True) as child:  # (the context manager closes both pipes)
        try:
            lines = []
            while (line := child.stdout.readline()) and line.strip() != "stopping":
                lines.append(line.strip())
            stopped = time.monotonic()
            rest, err = child.communicate(timeout=60)  # (A8) drains both pipes while waiting: a full stderr never blocks it
            elapsed = time.monotonic() - stopped
            lines += rest.split()
        finally:
            kill_tree(child)
        assert child.returncode == 0, err[-2000:]
    assert lines == ["200", "joined"]
    assert elapsed < 10, f"process took {elapsed:.1f}s to exit with hung fetchers"


def test_a_timeout_and_a_still_running_refresh_each_warn_once_not_on_every_repeat(caplog):
    async def scenario():
        hang = Hang(WEATHER_OK)
        _, refresher, _ = make_refresher(weather=Script(hang), timeout_s=SLOW)
        for _ in range(4):  # 1st: timeout; 2nd: still running; 3rd and 4th repeat the 2nd
            await refresher.refresh_weather()
        hang.gate.set()
        await async_wait_until(fetch_threads_done)
        await refresher.aclose()

    with caplog.at_level(logging.INFO, logger="server"):
        asyncio.run(scenario())
    warnings = [r for r in caplog.records if r.name == "server" and r.levelno == logging.WARNING]
    assert len(warnings) == 2


# --- step 7: the source registry (each key on its own interval, general failure handling) ----------------------------

ALL_KEYS = ["weather", "finance", "hn", "news", "system"]
GOOD = {"weather": WEATHER_OK, "finance": finance_result({"VOO": 600.0}), "hn": HN_OK, "news": NEWS_OK, "system": SYSTEM_OK}


def refresh_of(refresher, key):
    return lambda: refresher.refresh(key)


def test_every_source_refreshes_at_its_own_interval_and_first_fetches_start_immediately():
    fetchers = {key: Script(GOOD[key]) for key in ALL_KEYS}
    intervals = {"weather": 0.02, "hn": 0.2, "finance": 60, "news": 60}
    cache, refresher, _ = make_refresher(**fetchers, interval_s=intervals)

    async def scenario():
        task = asyncio.ensure_future(refresher.run_forever())
        try:
            assert await async_wait_until(lambda: all(f.calls >= 1 for f in fetchers.values()))  # every first fetch, at once
            assert await async_wait_until(lambda: fetchers["weather"].calls >= 15, timeout=5)
            return {key: fetcher.calls for key, fetcher in fetchers.items()}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await refresher.aclose()

    calls = asyncio.run(scenario())
    assert calls["finance"] == 1 and calls["news"] == 1  # a 60 s interval: no repeat yet
    assert calls["hn"] >= 1 and calls["hn"] * 3 < calls["weather"]  # 0.2 s against 0.02 s: far fewer than weather


def test_a_hung_fetcher_for_one_key_does_not_hold_up_the_others():
    hang = Hang(HN_OK)
    weather, news = Script(WEATHER_OK), Script(NEWS_OK)
    app = make_app(weather=weather, news=news, hn=Script(hang), start_refresher=True, refresh_interval_s=0.03,
                   hn_interval_s=0.03, news_interval_s=0.03, fetch_timeout_s=SLOW)
    with TestClient(app) as client:
        try:
            assert hang.started.wait(timeout=3)
            assert wait_until(lambda: weather.calls >= 4 and news.calls >= 4, timeout=5)  # others keep refreshing
            assert wait_until(lambda: client.get("/api/hn").status_code == 503)
            assert client.get("/api/weather").status_code == 200 and client.get("/api/news").status_code == 200
        finally:
            hang.gate.set()
        assert wait_until(fetch_threads_done)


@pytest.mark.parametrize("key", ALL_KEYS)
def test_every_key_has_single_flight_a_timeout_the_hung_guard_and_late_results(key):
    async def scenario():
        hang = Hang(GOOD[key])
        script = Script(hang)
        cache, refresher, _ = make_refresher(**{key: script}, timeout_s=SLOW)
        try:
            await asyncio.gather(*(refresh_of(refresher, key)() for _ in range(3)))  # one fetch, shared by all three
            first = cache.get(key)
            await refresh_of(refresher, key)()  # the thread is still running: no second one
            second = cache.get(key)
            calls = script.calls
        finally:
            hang.gate.set()
        assert await async_wait_until(fetch_threads_done)
        assert await async_wait_until(lambda: cache.get(key).data is not None)  # the late result is stored
        return first, second, calls, cache.get(key)

    first, second, calls, final = asyncio.run(scenario())
    assert calls == 1 and first.error == f"timeout after {SLOW:g}s" and first.data is None
    assert second.error == f"previous fetch still running (last error: timeout after {SLOW:g}s)"
    assert (final.stale, final.error) == (False, None)


class StubUnavailable(SourceUnavailable):
    pass


@pytest.mark.parametrize("key", ALL_KEYS)
@pytest.mark.parametrize(
    "failure, error",
    [
        (SourceUnavailable("why it failed"), "why it failed"),
        (StubUnavailable("a subclass says why"), "a subclass says why"),
        (RuntimeError("boom"), "unexpected error: RuntimeError"),
        (ValueError("not a SourceUnavailable"), "unexpected error: ValueError"),
    ],
    ids=["base", "subclass", "runtime", "value"],
)
def test_a_source_unavailable_message_becomes_the_cache_error_and_anything_else_is_unexpected(key, failure, error):
    async def scenario():
        cache, refresher, _ = make_refresher(**{key: Script(GOOD[key], failure)})
        await refresh_of(refresher, key)()
        good = cache.get(key)
        await refresh_of(refresher, key)()
        return good, cache.get(key)

    good, entry = asyncio.run(scenario())
    assert (entry.error, entry.stale) == (error, True)

    def served(e):  # finance flags its tickers stale on failure; the prices are what must survive
        return {s: t["price"] for s, t in e.data["tickers"].items()} if key == "finance" else e.data

    assert served(entry) == served(good)  # the last good data is kept


def test_the_real_unavailable_exceptions_are_source_unavailable():
    from core.hn import HnUnavailable
    from core.news import NewsUnavailable

    assert all(issubclass(cls, SourceUnavailable) for cls in (WeatherUnavailable, HnUnavailable, NewsUnavailable))


def test_refreshing_an_unknown_key_and_a_non_positive_interval_are_errors():
    async def scenario():
        _, refresher, _ = make_refresher()
        with pytest.raises(KeyError):
            await refresher.refresh("nope")

    asyncio.run(scenario())
    with pytest.raises(ValueError):
        server.Source("x", Script(), 0, server._weather_body)


def test_refresh_all_covers_every_source_and_a_partial_hn_result_is_stored_stale_with_its_message():
    async def scenario():
        partial = {**HN_OK, "errors": "2 of 5 stories failed"}
        cache, refresher, _ = make_refresher(hn=Script(partial, HN_OK))
        await refresher.refresh_all()
        first = {key: cache.get(key) for key in ALL_KEYS}
        await refresher.refresh_all()
        return first, cache.get("hn")

    first, hn_after = asyncio.run(scenario())
    assert all(entry is not None for entry in first.values())  # refresh_all reached all four
    assert (first["hn"].stale, first["hn"].error, first["hn"].data) == (True, "2 of 5 stories failed", HN_OK)  # no "errors" in data
    assert (hn_after.stale, hn_after.error) == (False, None)  # the next clean result clears it


@pytest.mark.parametrize(
    "fast", [{"refresh_interval_s": 0.02}, {"hn_interval_s": 0.02}, {"news_interval_s": 0.02}, {"system_interval_s": 0.02}],
    ids=["weather+finance", "hn", "news", "system"],
)
def test_create_app_gives_each_source_its_own_interval_parameter(fast):
    fetchers = {key: Script(GOOD[key]) for key in ALL_KEYS}
    slow = {"refresh_interval_s": 60, "hn_interval_s": 60, "news_interval_s": 60, "system_interval_s": 60, **fast}
    app = make_app(**fetchers, start_refresher=True, **slow)
    watched = {"refresh_interval_s": ["weather", "finance"], "hn_interval_s": ["hn"], "news_interval_s": ["news"],
               "system_interval_s": ["system"]}[next(iter(fast))]
    with TestClient(app):
        assert wait_until(lambda: all(fetchers[key].calls >= 6 for key in watched), timeout=5)
        others = [key for key in ALL_KEYS if key not in watched]
        assert all(fetchers[key].calls == 1 for key in others)  # a 60 s interval: only the first fetch


# --- step 8: a per-source fetch timeout ----------------------------------------------------------------------------------

def test_a_source_with_its_own_timeout_times_out_at_that_limit_while_the_others_use_the_refreshers():
    async def scenario():
        weather_hang, system_hang = Hang(), Hang(SYSTEM_OK)
        cache, refresher, _ = make_refresher(weather=Script(weather_hang), system=Script(system_hang), timeout_s=0.4,
                                             timeouts={"system": 0.05})
        try:
            start = time.monotonic()
            await refresher.refresh("system")
            system_elapsed = time.monotonic() - start
            await refresher.refresh("weather")
            return cache.get("system"), system_elapsed, cache.get("weather")
        finally:
            weather_hang.gate.set()
            system_hang.gate.set()
            await async_wait_until(fetch_threads_done)

    system_entry, system_elapsed, weather_entry = asyncio.run(scenario())
    assert system_entry.error == "timeout after 0.05s" and system_elapsed < 0.3  # its own limit, not the 0.4 default
    assert weather_entry.error == "timeout after 0.4s"


@pytest.mark.parametrize("bad", [0, -1, -0.5])
def test_a_non_positive_source_timeout_is_rejected(bad):
    with pytest.raises(ValueError):
        server.Source("x", Script(), 1.0, server._weather_body, timeout_s=bad)


def test_create_app_gives_the_system_source_its_own_timeout_and_a_hung_sampler_delays_no_other_key(monkeypatch):
    monkeypatch.setattr(server, "SYSTEM_TIMEOUT_S", 0.1)
    hang = Hang(SYSTEM_OK)
    weather = Script(WEATHER_OK)
    app = make_app(weather=weather, system=Script(hang), start_refresher=True, refresh_interval_s=0.03,
                   system_interval_s=0.03, fetch_timeout_s=30.0)  # the default timeout is 30 s: only the per-source one fits
    with TestClient(app) as client:
        try:
            assert wait_until(lambda: client.get("/api/system").status_code == 503 and
                              client.get("/api/system").json()["detail"]["error"] == "timeout after 0.1s", timeout=5)
            assert wait_until(lambda: weather.calls >= 4, timeout=5) and client.get("/api/weather").status_code == 200
        finally:
            hang.gate.set()
        assert wait_until(fetch_threads_done)


def test_the_default_system_fetcher_is_a_working_sampler_and_the_interval_default_is_one_second():
    import inspect

    assert inspect.signature(server.create_app).parameters["system_interval_s"].default == 1.0
    assert server.SYSTEM_TIMEOUT_S == 5.0
    app = server.create_app(weather_fetcher=Script(WEATHER_OK), finance_fetcher=Script(finance_result({"VOO": 1.0})),
                            hn_fetcher=Script(HN_OK), news_fetcher=Script(NEWS_OK), system_interval_s=0.05,
                            start_refresher=True, refresh_interval_s=60, hn_interval_s=60, news_interval_s=60,
                            deadlines_path=server.ROOT / "tests" / "fixtures" / "no-such-dir" / "d.txt",
                            archive_path=server.ROOT / "tests" / "fixtures" / "no-such-dir" / "a.txt")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert wait_until(lambda: client.get("/api/system").status_code == 200, timeout=10)
        body = client.get("/api/system").json()
    assert body["stale"] is False and 0 <= body["cpu_pct"] <= 100 and body["disk_path"].endswith(os.sep)


# --- phase 2 review fix round: the news source has its own timeout ----------------------------------------------------------

def test_the_news_source_has_a_60_second_timeout_of_its_own_and_a_hung_news_fetch_delays_no_other_key(monkeypatch):
    assert server.NEWS_TIMEOUT_S == 60.0  # connect 10 + headers 10 + the 20 s read deadline + one more read is about 50 s
    monkeypatch.setattr(server, "NEWS_TIMEOUT_S", 0.2)
    hang = Hang(NEWS_OK)
    weather = Script(WEATHER_OK)
    app = make_app(weather=weather, news=Script(hang), start_refresher=True, refresh_interval_s=0.03, news_interval_s=0.03,
                   fetch_timeout_s=30.0)  # the default timeout is 30 s: only the per-source one can produce "0.2s"
    with TestClient(app) as client:
        try:
            assert wait_until(lambda: client.get("/api/news").status_code == 503 and
                              client.get("/api/news").json()["detail"]["error"] == "timeout after 0.2s", timeout=5)
            assert wait_until(lambda: weather.calls >= 4, timeout=5)
        finally:
            hang.gate.set()
        assert wait_until(fetch_threads_done)
