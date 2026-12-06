"""Shared fakes and helpers for the server and refresher tests (public API only)."""

import asyncio
import json
import os
import signal
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import server
from core.cache import Cache
from core.finance import TRACKED

ROOT = Path(__file__).resolve().parent.parent
NO_SUCH_DIR = ROOT / "tests" / "fixtures" / "no-such-dir"  # tests must never read the real deadline files
T0 = datetime(2026, 11, 12, 22, 40, tzinfo=timezone.utc)
T0_ISO = "2026-11-12T22:40:00Z"

WEATHER_OK = {
    "temperature": 47.9,
    "windspeed": 9.8,
    "condition_text": "PARTLY CLOUDY",
    "weathercode": 2,
    "source": "OPEN_METEO",
}
HN_OK = {"stories": [{
    "id": 1, "rank": 1, "title": "A story", "score": 10, "domain": "example.com", "comments": 3,
    "posted_at": "2026-11-12T20:00:00Z", "by": "someone", "description": "", "url": "https://example.com/a",
    "hn_url": "https://news.ycombinator.com/item?id=1",
}]}
NEWS_OK = {"headlines": [{"title": "A headline", "link": "https://example.com/n", "published_at": None}], "source": "BBC_WORLD"}
SYSTEM_OK = {"cpu_pct": 12.5, "ram_pct": 48.0, "disk_pct": 61.2, "disk_path": "C:\\",
             "net": {"recv_bps": 1000.0, "sent_bps": 500.0}, "disk_io": {"read_bps": 0.0, "write_bps": 2048.0}}
WEATHER_KEYS = set(WEATHER_OK) | {"fetched_at", "stale", "error", "locations", "default", "errors", "capped"}  # (the per-place map and its bookkeeping: G5)


class FakeClock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


def wait_until(predicate, timeout=3.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


async def async_wait_until(predicate, timeout=3.0, interval=0.005):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


def fetch_threads():
    """The refresher's worker threads that are still alive (they are named fetch-weather / fetch-finance)."""
    return [t for t in threading.enumerate() if t.name.startswith("fetch-") and t.is_alive()]


def fetch_threads_done():
    return not fetch_threads()


class Hang:
    """A script step that blocks the worker thread until `gate` is set, then returns or raises `result`."""

    def __init__(self, result=None):
        self.gate = threading.Event()
        self.started = threading.Event()
        self.result = result if result is not None else WEATHER_OK

    def run(self):
        self.started.set()
        self.gate.wait(timeout=10)  # bounded, so a failing test can never hang the suite
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class Script:
    """A fetcher that plays back steps: a value to return, an Exception to raise, or a Hang.

    The last step repeats. Thread-safe call counting.
    """

    def __init__(self, *steps):
        self.steps = list(steps) if steps else [WEATHER_OK]
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self):
        with self._lock:
            step = self.steps[min(self.calls, len(self.steps) - 1)]
            self.calls += 1
        if isinstance(step, Hang):
            return step.run()
        if isinstance(step, BaseException):
            raise step
        return step


def finance_result(ok=None, errors=None):
    ok = ok or {}
    return {
        "tickers": {
            s: {"symbol": s, "name": TRACKED[s], "price": price, "prev_close": price - 1.0, "change": 1.0,
                "change_pct": 0.5, "history": [price - 1.0, price], "history_times": [1_794_493_500, 1_794_493_800], "history_period": "1d",
                "session_high": price, "session_low": price - 1.0}
            for s, price in ok.items()
        },
        "errors": dict(errors or {}),
    }


def strict_json(response):
    def reject(name):
        raise AssertionError(f"non-strict JSON constant {name} in response body")

    return json.loads(response.text, parse_constant=reject)


def no_gh(args, cwd, env, timeout):
    from core.git_status import GhMissing

    raise GhMissing()


def no_such_ticker(symbol):
    from core.finance import TickerUnavailable

    raise TickerUnavailable("no data")


def make_app(weather=None, finance=None, hn=None, news=None, system=None, *, clock=None, **kwargs):
    kwargs.setdefault("start_refresher", False)
    kwargs.setdefault("deadlines_path", NO_SUCH_DIR / "deadlines.txt")
    kwargs.setdefault("archive_path", NO_SUCH_DIR / "deadlines_archive.txt")
    kwargs.setdefault("pipeline_log_path", NO_SUCH_DIR / "pipeline.log")  # tests never read the real log
    kwargs.setdefault("settings_path", None)  # settings in memory: no test reads or writes the real dashboard-settings.json
    kwargs.setdefault("ticker_fetcher", no_such_ticker)  # ... nor reaches Yahoo, a geocoder or a METAR lookup by accident
    kwargs.setdefault("geocoder", lambda query: [])
    kwargs.setdefault("station_finder", lambda latitude, longitude: None)
    kwargs.setdefault("gh_runner", no_gh)  # wi-c: the git widget never starts the real gh in a test
    # TestClient sends "Host: testserver" (and the async clients "test"): the TESTS allow those names on top of the
    # loopback ones. Production's default (server.LOOPBACK_HOSTS) never does; test_host_guard.py tests that default.
    kwargs.setdefault("allowed_hosts", {*server.LOOPBACK_HOSTS, "testserver", "test"})
    return server.create_app(
        weather_fetcher=weather or Script(WEATHER_OK),
        finance_fetcher=finance or Script(finance_result({"VOO": 600.0, "SCHD": 30.0})),
        hn_fetcher=hn or Script(HN_OK),  # never the real fetchers: no test reaches the internet by accident
        news_fetcher=news or Script(NEWS_OK),
        system_fetcher=system or Script(SYSTEM_OK),
        clock=clock or FakeClock(),
        **kwargs,
    )


def make_sources(weather=None, finance=None, hn=None, news=None, interval_s=60.0, system=None, timeouts=None):
    """The five sources, as create_app registers them, with fake fetchers. `interval_s` may be a number or {key: seconds}."""
    def every(key):
        return interval_s.get(key, 60.0) if isinstance(interval_s, dict) else interval_s

    return [
        server.Source(server.WEATHER, weather or Script(WEATHER_OK), every("weather"), server._weather_body),
        server.Source(server.FINANCE, finance or Script(finance_result({"VOO": 600.0})), every("finance"),
                      server._finance_body, store=server._store_finance),
        server.Source(server.HN, hn or Script(HN_OK), every("hn"), server._hn_body, store=server._store_partial),
        server.Source(server.NEWS, news or Script(NEWS_OK), every("news"), server._news_body),
        server.Source(server.SYSTEM, system or Script(SYSTEM_OK), every("system"), server._system_body,
                      timeout_s=(timeouts or {}).get("system")),
    ]


def make_refresher(weather=None, finance=None, timeout_s=1.0, clock=None, hn=None, news=None, interval_s=60.0, system=None, timeouts=None):
    clock = clock or FakeClock()
    cache = Cache(clock)
    refresher = server.Refresher(cache, make_sources(weather, finance, hn, news, interval_s, system, timeouts), timeout_s, clock)
    return cache, refresher, clock


# --- fake HTTP for the core/ fetchers (requests.get is replaced; the socket guard stays on) ---------------------

class FakeResponse:
    """Just enough of requests.Response: status, headers, .json(), .iter_content(), .close()."""

    def __init__(self, status=200, *, body=None, content=b"", headers=None):
        self.status_code = status
        self._body = body
        self.content = content
        self.headers = dict(headers or {})
        self.closed = False

    def json(self):
        if isinstance(self._body, BaseException):
            raise self._body
        return self._body

    def iter_content(self, chunk_size=1):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]

    def close(self):
        self.closed = True


class FakeWeb:
    """A requests.get stand-in: `routes` maps an exact URL to a FakeResponse, an exception to raise, or a callable.
    Every call is recorded as (url, kwargs). An unknown URL raises ConnectionError."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []
        self._lock = threading.Lock()

    def __call__(self, url, **kwargs):
        with self._lock:
            self.calls.append((url, kwargs))
        route = self.routes.get(url)
        if callable(route):
            route = route()
        if isinstance(route, BaseException):
            raise route
        if route is None:
            raise ConnectionError(f"no route for {url}")
        return route

    def urls(self):
        with self._lock:
            return [url for url, _ in self.calls]


def patch_http(monkeypatch, fake):
    """Route requests.get AND Session.get (safe_get uses its own proxy-free Session) to `fake`."""
    import requests

    monkeypatch.setattr(requests, "get", fake)
    monkeypatch.setattr(requests.Session, "get", lambda self, url, **kwargs: fake(url, **kwargs))


class TrickleServer:
    """A loopback HTTP server that answers 200 and then sends ONE byte every `gap_s` seconds, for a long time.
    `connections` counts the clients that connected. Real sockets (the test network guard allows loopback)."""

    def __init__(self, gap_s=0.05, body=b"x", status_line=b"HTTP/1.1 200 OK\r\nContent-Length: 10000000\r\n\r\n"):
        import socket

        self.connections = 0
        self._stop = threading.Event()
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.1)
        self.port = self._sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/"
        self._gap, self._body, self._head = gap_s, body, status_line
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        import socket

        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except (socket.timeout, TimeoutError):
                continue
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._talk, args=(conn,), daemon=True).start()

    def _talk(self, conn):
        try:
            conn.settimeout(2)
            conn.recv(65536)
            conn.sendall(self._head)
            while not self._stop.is_set():
                conn.sendall(self._body)
                time.sleep(self._gap)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self._stop.set()
        self._sock.close()


def kill_tree(proc, wait=10):
    """Kill a test's child process AND everything it started, by PID only. On Windows the venv's python.exe is a
    launcher that starts the real interpreter as a child: killing only the launcher (proc.kill()) leaves the real
    server running, orphaned, after the test (found in step 11: such children held ports and CPU for hours)."""
    import psutil

    try:
        family = psutil.Process(proc.pid).children(recursive=True)
    except psutil.Error:
        family = []
    for child in family:
        try:
            child.kill()
        except psutil.Error:
            pass
    if proc.poll() is None:
        proc.kill()
    proc.wait(timeout=wait)
    psutil.wait_procs(family, timeout=wait)


CTRL_BREAK_EXIT_CODE = 3 if os.name == "nt" else -signal.SIGINT  # what a server child exits with after CTRL_BREAK / SIGINT
