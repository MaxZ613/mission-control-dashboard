"""GET /api/stream: the hub tested directly as an async iterator, plus the cheap HTTP checks.

The shutdown proof with a real uvicorn process is in test_stream_process.py.
"""

import asyncio
import json
import re
import runpy
import signal
import threading
import time

import httpx2
import pytest
from fastapi.testclient import TestClient
from helpers import HN_OK, NEWS_OK, ROOT, SYSTEM_OK, T0, WEATHER_OK, Hang, Script, finance_result, make_app, make_sources

import server
from core.cache import Cache, to_iso
from server import StreamHub

EVENT = re.compile(r"event: (\w+)\nid: (\d+)\ndata: (.*)\n\n", re.S)
QUIET = 0.15  # how long "nothing arrives" is watched for


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def parse(chunk):
    """('retry'|'ping', None) or (key, event-dict), with the id checked against the data's version."""
    if chunk.startswith("retry:"):
        return "retry", None
    if chunk == ": ping\n\n":
        return "ping", None
    match = EVENT.fullmatch(chunk)
    assert match, chunk
    key, event_id, data = match.group(1), int(match.group(2)), json.loads(match.group(3))
    assert data["version"] == event_id
    return key, data


class Stream:
    """A client of Stream(hub). A read that times out keeps waiting in the background, because cancelling an
    async generator's __anext__ would end the generator itself."""

    def __init__(self, hub):
        self.gen = hub.events()
        self._pending = None

    async def next(self, timeout=3):
        if self._pending is None:
            self._pending = asyncio.ensure_future(self.gen.__anext__())
        done, _ = await asyncio.wait({self._pending}, timeout=timeout)
        if not done:
            raise asyncio.TimeoutError
        pending, self._pending = self._pending, None
        return parse(pending.result())

    async def quiet(self):
        with pytest.raises(asyncio.TimeoutError):
            await self.next(QUIET)

    async def latest(self):
        """Read until the stream goes quiet; return the last event."""
        last = await self.next()
        while True:
            try:
                last = await self.next(QUIET)
            except asyncio.TimeoutError:
                return last

    async def aclose(self):
        if self._pending is not None:
            self._pending.cancel()
            await asyncio.gather(self._pending, return_exceptions=True)
        await self.gen.aclose()


def start(heartbeat_s=60.0):
    hub = StreamHub(heartbeat_s)
    cache = Cache(on_change=hub.notify)
    hub.bind(cache, make_sources())
    hub.attach(asyncio.get_running_loop())
    return hub, cache


def weather(temperature):
    return {**WEATHER_OK, "temperature": temperature}


def test_a_new_client_gets_a_retry_hint_then_the_current_state_of_each_key_that_has_one():
    async def scenario():
        hub, cache = start()
        cache.set_success(server.WEATHER, weather(1.0))
        gen = Stream(hub)
        assert (await gen.next())[0] == "retry"
        key, event = await gen.next()
        assert key == "weather" and event["available"] and event["body"]["temperature"] == 1.0
        await gen.quiet()  # finance has no entry yet: nothing is sent for it
        cache.set_success(server.FINANCE, {"tickers": finance_result({"VOO": 600.0})["tickers"], "unavailable": {}})
        key, event = await gen.next()
        assert key == "finance" and event["body"]["tickers"]["VOO"]["price"] == 600.0
        await gen.aclose()

    run(scenario())


WRITES = {
    "success": lambda cache: cache.set_success(server.WEATHER, weather(2.0)),
    "partial": lambda cache: cache.set_partial(server.WEATHER, weather(2.0), "half stale"),
    "failure_after_success": lambda cache: (
        cache.set_success(server.WEATHER, weather(2.0)),
        cache.set_failure(server.WEATHER, "source down"),
    ),
}


WRITES_STALE = {"success": False, "partial": True, "failure_after_success": True}
WRITES_ERROR = {"success": None, "partial": "half stale", "failure_after_success": "source down"}


@pytest.mark.parametrize("write", WRITES)
def test_every_kind_of_write_reaches_the_client_with_stale_and_error_as_the_get_body_has_them(write):
    async def scenario():
        hub, cache = start()
        gen = Stream(hub)
        await gen.next()  # retry
        WRITES[write](cache)
        key, event = await gen.latest()
        entry = cache.get(server.WEATHER)
        assert key == "weather" and event["version"] == cache.version(server.WEATHER)
        expected = {**entry.data, "fetched_at": to_iso(entry.fetched_at), "stale": entry.stale, "error": entry.error}
        assert event["available"] and event["body"] == expected
        assert (event["body"]["stale"], event["body"]["error"]) == (WRITES_STALE[write], WRITES_ERROR[write])
        await gen.aclose()

    run(scenario())


def test_before_the_first_success_the_event_says_not_available_with_the_reason():
    async def scenario():
        hub, cache = start()
        gen = Stream(hub)
        await gen.next()
        cache.set_failure(server.FINANCE, "VOO: down")
        key, event = await gen.next()
        assert key == "finance"
        assert event == {"version": 1, "available": False, "body": None, "error": "VOO: down"}
        await gen.aclose()

    run(scenario())


def test_the_body_in_an_event_is_what_the_get_route_returns_at_that_moment():
    app = make_app()
    client = TestClient(app)  # no `with`: no lifespan, so the loop below stays ours

    async def scenario():
        hub, cache = app.state.hub, app.state.cache
        hub.attach(asyncio.get_running_loop())
        gen = Stream(hub)
        await gen.next()
        cache.set_success(server.WEATHER, weather(3.0))
        cache.set_partial(
            server.FINANCE,
            {"tickers": finance_result({"VOO": 601.5})["tickers"], "unavailable": {"SCHD": "no data"}},
            "SCHD: no data",
        )
        bodies = {}
        for _ in range(2):
            key, event = await gen.next()
            bodies[key] = event["body"]
        assert bodies["weather"] == await asyncio.to_thread(lambda: client.get("/api/weather").json())
        assert bodies["finance"] == await asyncio.to_thread(lambda: client.get("/api/finance").json())
        await gen.aclose()

    run(scenario())


def test_a_client_that_does_not_read_keeps_one_pending_item_per_key_and_ends_on_the_latest():
    async def scenario():
        hub, cache = start()
        gen = Stream(hub)
        await gen.next()  # connected, now it stops reading
        for index in range(100):
            cache.set_success(server.WEATHER, weather(float(index)))
        await asyncio.sleep(0)  # let the loop deliver the notifications
        key, event = await gen.next()
        assert (key, event["version"], event["body"]["temperature"]) == ("weather", 100, 99.0)
        await gen.quiet()  # the 99 versions in between were skipped, not queued
        for index in range(50):
            cache.set_success(server.WEATHER, weather(1000.0 + index))
        key, event = await gen.next()
        assert event["version"] == 150 and event["body"]["temperature"] == 1049.0
        await gen.aclose()

    run(scenario())


def test_versions_only_go_up_while_a_writer_thread_races_the_reader():
    async def scenario():
        hub, cache = start()
        gen = Stream(hub)
        await gen.next()
        writer = threading.Thread(
            target=lambda: [cache.set_success(server.WEATHER, weather(float(i))) for i in range(300)], daemon=True
        )
        writer.start()
        seen = []
        while not seen or seen[-1] < 300:
            seen.append((await gen.next())[1]["version"])
        writer.join(timeout=5)
        assert seen == sorted(set(seen)) and seen[-1] == 300
        await gen.aclose()

    run(scenario())


def test_two_clients_each_get_every_write():
    async def scenario():
        hub, cache = start()
        first, second = Stream(hub), Stream(hub)
        await first.next()
        await second.next()
        assert hub.subscribers == 2
        for temperature in (1.0, 2.0):
            cache.set_success(server.WEATHER, weather(temperature))
            for gen in (first, second):
                key, event = await gen.next()
                assert (key, event["body"]["temperature"]) == ("weather", temperature)
        await first.aclose()
        await second.aclose()

    run(scenario())


@pytest.mark.parametrize("how", ["closed", "cancelled"])
def test_a_client_that_goes_away_is_no_longer_counted(how):
    async def scenario():
        hub, _ = start()
        gen = Stream(hub)
        await gen.next()
        assert hub.subscribers == 1
        if how == "closed":
            await gen.aclose()
        else:
            waiting = asyncio.ensure_future(gen.gen.__anext__())
            await asyncio.sleep(0.05)  # it is now parked waiting for a change
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        assert hub.subscribers == 0

    run(scenario())


def test_closing_the_hub_ends_every_stream_and_nothing_is_published_afterwards():
    async def scenario():
        hub, cache = start()
        gen = Stream(hub)
        await gen.next()
        hub.close()
        hub.close()  # idempotent
        cache.set_success(server.WEATHER, weather(9.0))
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(gen.gen.__anext__(), 3)
        assert hub.subscribers == 0
        arriving_late = Stream(hub)  # a client arriving during shutdown gets an empty stream
        with pytest.raises(StopAsyncIteration):
            await arriving_late.gen.__anext__()

    run(scenario())


def test_a_ping_comment_is_sent_when_nothing_else_is():
    async def scenario():
        hub, cache = start(heartbeat_s=0.05)
        gen = Stream(hub)
        assert [(await gen.next())[0] for _ in range(3)] == ["retry", "ping", "ping"]
        cache.set_success(server.WEATHER, weather(1.0))
        seen = {(await gen.next())[0] for _ in range(2)}
        assert "weather" in seen
        await gen.aclose()

    run(scenario())


def test_a_change_notification_after_the_loop_closed_or_before_it_exists_is_ignored():
    loop = asyncio.new_event_loop()
    hub = StreamHub(60)
    hub.attach(loop)
    loop.close()
    hub.notify("weather", 1)  # must not raise
    StreamHub(60).notify("weather", 1)  # no loop attached yet


def test_a_timeout_failure_and_the_late_result_that_follows_both_reach_the_client():
    async def scenario():
        hub, cache = start()
        slow = Hang(WEATHER_OK)
        refresher = server.Refresher(cache, make_sources(Script(slow)), 0.1, lambda: T0)
        gen = Stream(hub)
        await gen.next()
        await refresher.refresh_weather()  # times out
        key, event = await gen.next()
        assert (key, event["available"]) == ("weather", False) and "timeout" in event["error"]
        slow.gate.set()  # the worker finishes late; its result is still stored, so it is pushed
        key, event = await gen.next()
        assert (key, event["available"], event["body"]["temperature"]) == ("weather", True, WEATHER_OK["temperature"])
        await refresher.aclose()
        await gen.aclose()

    run(scenario())


def test_once_the_hub_is_closed_the_stream_route_says_so_with_a_503_and_health_counts_subscribers():
    # (the 200 with its SSE headers is asserted against a real server in test_stream_process.py:
    # an endless stream cannot be read through TestClient)
    app = make_app()
    with TestClient(app) as client:
        assert client.get("/api/health").json()["stream"] == {"subscribers": 0}
        app.state.hub.close()
        response = client.get("/api/stream")
        assert app.state.hub.closed
    assert response.status_code == 503
    assert response.json() == {"detail": {"message": "stream closed", "error": None}}
    assert client.get("/api/health").json()["stream"] == {"subscribers": 0}


def test_exit_signals_end_the_streams_first_and_then_reach_the_previous_handler():
    """uvicorn waits for open streams before it runs lifespan shutdown, so the app hooks the exit signals."""
    sig = signal.SIGINT
    calls = []
    original = signal.getsignal(sig)
    signal.signal(sig, lambda signum, frame: calls.append(signum))  # stands in for uvicorn's handler
    standin = signal.getsignal(sig)
    try:
        app = make_app()

        async def scenario():
            async with app.router.lifespan_context(app):
                gen = Stream(app.state.hub)
                await gen.next()
                assert signal.getsignal(sig) is not standin
                signal.getsignal(sig)(sig, None)  # what Ctrl+C does, without killing pytest
                with pytest.raises(StopAsyncIteration):
                    await asyncio.wait_for(gen.gen.__anext__(), 3)
            assert signal.getsignal(sig) is standin  # restored on the way out

        run(scenario())
        assert calls == [sig]
    finally:
        signal.signal(sig, original)


def test_a_stream_stuck_in_a_send_that_never_returns_is_cancelled_after_the_grace_period():
    """A client that stops reading leaves its stream inside send(), where a wake-up cannot reach it."""

    async def scenario():
        hub, _ = start()
        hub.STRAGGLER_S = 0.1
        async def stuck_consumer():
            async for _chunk in hub.events():
                await asyncio.sleep(3600)  # "send()" never completes

        consumer = asyncio.ensure_future(stuck_consumer())
        await asyncio.sleep(0.05)
        assert hub.subscribers == 1
        hub.close()
        await asyncio.wait({consumer}, timeout=3)
        assert consumer.cancelled() and hub.subscribers == 0

    run(scenario())


def test_python_server_py_starts_uvicorn_on_loopback_with_the_graceful_shutdown_backstop(monkeypatch):
    calls = []
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.delenv("DASHBOARD_PORT", raising=False)
    monkeypatch.setattr("sys.argv", ["server.py"])  # (pytest's own arguments are not the server's)
    runpy.run_path(str(ROOT / "server.py"), run_name="__main__")
    ((args, kwargs),) = calls
    assert len(args) == 1 and hasattr(args[0], "router") and not isinstance(args[0], str)  # the app OBJECT, built once
    assert kwargs["host"] == "127.0.0.1" and kwargs["port"] == 8000
    assert kwargs["timeout_graceful_shutdown"] == 3
    app_loggers = kwargs["log_config"]["loggers"]  # the app's own logs are configured, not dropped
    assert all(app_loggers[name]["level"] == "INFO" and "app" in app_loggers[name]["handlers"] for name in ("server", "core"))


def test_leaving_the_lifespan_ends_open_streams():
    app = make_app()

    async def scenario():
        async with app.router.lifespan_context(app):
            gen = Stream(app.state.hub)
            await gen.next()
            assert app.state.hub.subscribers == 1
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(gen.gen.__anext__(), 3)
        assert app.state.hub.subscribers == 0

    run(scenario())


def test_a_host_that_installed_no_python_handler_still_gets_the_default_action_after_the_streams_end(monkeypatch):
    """Previous handler SIG_DFL: the signal must not be swallowed (the process would never exit)."""
    sig = signal.SIGINT
    original = signal.getsignal(sig)
    raised = []
    monkeypatch.setattr(signal, "raise_signal", raised.append)
    signal.signal(sig, signal.SIG_DFL)
    try:
        app = make_app()

        async def scenario():
            async with app.router.lifespan_context(app):
                gen = Stream(app.state.hub)
                await gen.next()
                signal.getsignal(sig)(sig, None)
                with pytest.raises(StopAsyncIteration):
                    await asyncio.wait_for(gen.gen.__anext__(), 3)

        run(scenario())
        assert raised == [sig] and signal.getsignal(sig) == signal.SIG_DFL
    finally:
        signal.signal(sig, original)


def test_health_does_not_block_the_event_loop_while_it_reads_the_deadlines_file(monkeypatch):
    def slow_read(path, now):
        time.sleep(0.4)  # stands in for PermissionError retries while V1 replaces the file
        return {"file_found": False}

    monkeypatch.setattr(server, "read_deadlines", slow_read)
    app = make_app()

    async def scenario():
        gaps, stop = [], asyncio.Event()

        async def ticker():
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        watcher = asyncio.ensure_future(ticker())
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/health")
        stop.set()
        await watcher
        assert response.status_code == 200
        assert max(gaps) < 0.25, f"the loop stalled for {max(gaps):.2f}s"

    run(scenario())


# --- step 7: every registered key streams, and the serialized text is built once per (key, version) -----------------

def write_all(cache, n=1):
    cache.set_success(server.WEATHER, weather(float(n)))
    cache.set_success(server.FINANCE, {"tickers": finance_result({"VOO": 600.0 + n})["tickers"], "unavailable": {}})
    cache.set_success(server.HN, HN_OK)
    cache.set_partial(server.NEWS, NEWS_OK, "half the feed")
    cache.set_success(server.SYSTEM, SYSTEM_OK)


def test_a_new_client_gets_a_snapshot_event_for_every_registered_key_that_has_data():
    async def scenario():
        hub, cache = start()
        write_all(cache)
        gen = Stream(hub)
        assert (await gen.next())[0] == "retry"
        seen = {}
        for _ in range(5):
            key, event = await gen.next()
            seen[key] = event
        assert set(seen) == {"weather", "finance", "hn", "news", "system"}
        assert seen["system"]["body"]["net"] == SYSTEM_OK["net"]
        assert seen["hn"]["body"] == {**HN_OK, "fetched_at": to_iso(cache.get(server.HN).fetched_at), "stale": False, "error": None}
        assert (seen["news"]["body"]["stale"], seen["news"]["body"]["error"]) == (True, "half the feed")
        await gen.quiet()
        cache.set_success(server.HN, {"stories": []})  # and a later write to a new key is pushed like any other
        key, event = await gen.next()
        assert (key, event["version"], event["body"]["stories"]) == ("hn", 2, [])
        await gen.aclose()

    run(scenario())


def counting_hub():
    """A hub whose weather body function counts its calls."""
    builds = []

    def body(entry):
        builds.append(entry.data["temperature"])
        return server._weather_body(entry)

    sources = [server.Source(server.WEATHER, Script(WEATHER_OK), 60, body), *make_sources()[1:]]
    hub = StreamHub(60.0)
    cache = Cache(on_change=hub.notify)
    hub.bind(cache, sources)
    hub.attach(asyncio.get_running_loop())
    return hub, cache, builds


def test_many_subscribers_share_one_body_build_per_key_and_version_and_a_new_version_rebuilds():
    async def scenario():
        hub, cache, builds = counting_hub()
        cache.set_success(server.WEATHER, weather(1.0))
        clients = [Stream(hub) for _ in range(5)]
        for client in clients:
            await client.next()  # retry
        texts = [(await client.next())[1] for client in clients]
        assert builds == [1.0] and {event["body"]["temperature"] for event in texts} == {1.0}  # 5 clients, 1 build
        cache.set_success(server.WEATHER, weather(2.0))
        texts = [(await client.next())[1] for client in clients]
        assert builds == [1.0, 2.0] and {event["version"] for event in texts} == {2}  # the new version, built once
        cache.set_success(server.WEATHER, weather(3.0))
        cache.set_success(server.WEATHER, weather(4.0))  # a slow client skips 3 and gets 4; 3 is built at most once
        for client in clients:
            assert (await client.latest())[1]["body"]["temperature"] == 4.0
        assert builds[:2] == [1.0, 2.0] and builds[-1] == 4.0 and len(builds) <= 4
        for client in clients:
            await client.aclose()

    run(scenario())


def test_the_text_cache_never_grows_past_one_entry_per_key_and_a_client_ends_on_the_latest_version():
    async def scenario():
        hub, cache = start()
        gen = Stream(hub)
        await gen.next()
        for index in range(200):
            write_all(cache, index)
            await asyncio.sleep(0)
        key, event = await gen.latest()
        assert event["version"] == 200
        # Private on purpose, and the only way: how many texts the hub keeps is not observable through its public
        # surface (the iterator only yields them). The behavior around it is covered by the spy tests above.
        assert len(hub._texts) <= len(make_sources()) and all(isinstance(v, tuple) for v in hub._texts.values())
        await gen.aclose()

    run(scenario())


def test_a_text_built_for_an_older_version_is_never_sent_for_a_newer_one():
    async def scenario():
        hub, cache, builds = counting_hub()
        cache.set_success(server.WEATHER, weather(1.0))
        first, second = Stream(hub), Stream(hub)
        await first.next()
        assert (await first.next())[1]["body"]["temperature"] == 1.0  # the text for version 1 is now cached
        cache.set_success(server.WEATHER, weather(2.0))
        await second.next()  # a client that connects after the write: it must see version 2, not the cached 1
        key, event = await second.next()
        assert (event["version"], event["body"]["temperature"]) == (2, 2.0)
        assert (await first.next())[1]["version"] == 2
        await first.aclose()
        await second.aclose()

    run(scenario())


def test_a_stream_client_gets_a_run_of_system_events_with_increasing_versions_and_the_get_body():
    n = {"calls": 0}

    def sampler():
        n["calls"] += 1
        return {**SYSTEM_OK, "cpu_pct": float(n["calls"] % 100)}

    app = make_app(system=sampler, start_refresher=True, system_interval_s=0.02)

    async def scenario():
        async with app.router.lifespan_context(app):
            gen = Stream(app.state.hub)
            versions = []
            while len(versions) < 6:
                key, event = await gen.next(timeout=5)
                if key == "system":
                    versions.append(event["version"])
                    assert event["available"] and event["body"]["net"] == SYSTEM_OK["net"]
            await gen.aclose()
            return versions

    versions = run(scenario())
    assert versions == sorted(set(versions)) and len(versions) == 6
