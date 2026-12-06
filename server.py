"""V2 backend: FastAPI app for the Mission Control Dashboard.

Run with: python server.py   (uvicorn on 127.0.0.1, port 8000 or DASHBOARD_PORT, with a graceful-shutdown limit and
app logging; the host is fixed)

A background Refresher fetches weather, finance, Hacker News, the news ticker and system stats, each on its
own interval, into a cache; those GET routes only read the cache and never call an external API. /api/stream pushes
every cache write as Server-Sent Events. Widget settings (the Markets symbols, the Weather location) live in a small JSON file
(core/widget_settings.py) and are the DEFAULTS of a new card; each Markets and Weather card holds its own in the layouts
document (`items[].settings`), and the fetchers of those two sources fetch the bounded UNION of every card's choice
(core/union.py), recomputed on every layouts or settings save. A settings save invalidates and refreshes the source; a layouts
save adjusts the cached payload and refreshes in the background only what is missing. Not cached and not streamed: /api/deadlines and /api/deadlines/archive (read
from their files on each request) and /api/pipeline-log (a read-only tail of the telemetry log); the frontend polls
them. /api/projects lists the Hello-approved launch repos (ids and names only, never a path; core/projects_list.py).
/api/health reports the state of all of it. Every error response has the shape {detail: {message, error}}.
A request whose Host header is not a loopback name gets a 400 before any route (DNS rebinding), and one whose Origin
header is not an allowed origin (the Tauri app, plus dev servers from DASHBOARD_DEV_ORIGINS) gets a 403 (cross-site POST).
`python server.py --exit-on-stdin-eof` also shuts down gracefully when stdin closes (the Tauri sidecar's stop signal).
"""

import argparse
import asyncio
import contextlib
import hmac
import inspect
import itertools
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from core.agents import api as agents_api
from core.agents import autostart as agents_autostart  # A7: the collector's start-at-logon switch
from core.agents import presence as agents_presence_mod  # B1: the presence routes' shapes and served answers
from core.agents import stream_diag  # HC-lag: the change notices' counters
from core.agents import quiet as agents_quiet  # 5.2 SN/FO: the snooze and focus change shapes
from core.agents import desk as agents_desk  # 5.2 CM: the desk (5.2 AS: its pairing shape is hello_gate.pairing_action)
from core.agents import desk_reply as agents_desk_reply  # 5.2 RP: the app's side of a desk reply (shapes, answer check)
from core.agents import hello_gate as agents_hello  # 5.2 AS: Hello on the wipe, autostart off, desk pairing
from core.agents.store import CARRY_REFUSED, StoreError
from core.cache import Cache, CacheEntry, merge_finance, to_iso, utc_now
from core.deadlines import (
    DeadlinesBusy,
    DeadlinesUnreadable,
    DeadlinesUnwritable,
    InvalidTask,
    TaskNotEditable,
    TaskNotFound,
    TaskNotMarkable,
    add_task,
    edit_task,
    local_now,
    prune_expired,
    read_archive,
    read_deadlines,
    remove_task,
    set_task_completed,
)
from core.errors import SourceUnavailable
from core.finance import TickerUnavailable, fetch_ticker, get_finance, is_valid_symbol
from core.hn import get_hn
from core.news import get_news
from core.pipeline_log import PIPELINE_LOG_PATH, read_log
from core.projects_list import CollectorApproval, ProjectsCache
from core.projects_list import answer as projects_answer
from core.test_health import TestHealth  # wi-d
from core import git_status  # wi-c: the git and projects widget
from core.system import SystemSampler
from core.geocode import GeocodeUnavailable
from core.geocode import normalize as normalize_query
from core.geocode import search as geocode_search
from core.weather import find_station, get_weather
from core.union import MARKETS as UNION_MARKETS
from core.union import WEATHER as UNION_WEATHER
from core.union import UnionState, default_key_of, finance_union, key_of, weather_union
from core.layouts import LayoutsTooLarge, LayoutsUnwritable, LayoutStore
from core.layouts import MAX_BYTES as MAX_LAYOUTS_BODY
from core.layouts import error_field as layouts_error_field
from core.layouts import parse as parse_layouts
from core.layouts import validate as validate_layouts
from core.widget_settings import SettingsStore, SettingsUnwritable, error_field
from core.widget_settings import defaults as settings_defaults
from core.widget_settings import validate as validate_settings

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent
SETTINGS_FILE: Path | None = ROOT / "dashboard-settings.json"  # create_app's default settings file (tests/conftest.py sets it to None: memory only)
LAYOUTS_FILE: Path | None = ROOT / "dashboard-layouts.json"  # create_app's default layouts file (tests/conftest.py sets it to None: memory only)
_DEFAULT = object()  # "no settings_path / layouts_path given"

WEATHER = "weather"
FINANCE = "finance"
HN = "hn"
NEWS = "news"
SYSTEM = "system"
GIT = "git"  # wi-c: the git and projects widget's source (core/git_status.py)
WIDGET_SOURCES = {"markets": FINANCE, "weather": WEATHER}  # which source a widget's settings change
SETTINGS_REFRESH_WAIT_S = 10.0  # a settings PUT waits this long for the refresh it triggers, then answers anyway
MAX_SETTINGS_BODY = 16384
SETTINGS_REFETCHES = 3  # a fetch whose settings changed while it ran is redone (at most this many times)
WEATHER_PLACE_PREFIX = "weather:"  # the cache key of one place's reading: "weather:<location key>" (not streamed)
WEATHER_PLACES_BUDGET_S = 14.0  # all the places of one weather fetch, fetched side by side, must be done within this (two redos fit under the 30 s source timeout)
WEATHER_REFETCHES = 2  # a weather fetch whose union changed meanwhile is redone at most this many times
STATION_TTL_S = 900.0  # a station lookup that found nothing is tried again after this
STATION_CACHE_SIZE = 64
CATCH_UP_PASSES = 3  # after a layouts save, how many refreshes may be run to fetch what the new union needs
CATCH_UP_FOLLOW_UPS = 3  # ... and a catch-up that ends with something still missing starts at most this many follow-ups in a row
CATCH_UP_DEBOUNCE_S = 0.5  # ... which waits this long first, so a burst of saves is fetched once
CATCH_UP_MIN_GAP_S = 5.0  # ... and never starts sooner than this after the previous one of the same source (bounds the fetch volume)
LOOKUP_TTL_S = 60.0  # a looked-up symbol (GET /api/finance/{symbol} for a symbol that is not in the settings) is remembered this long
LOOKUP_SIZE = 64
# A news fetch: connect (10 s) + response headers (10 s) + the 20 s read deadline + one more read (10 s) is about 50 s.
NEWS_TIMEOUT_S = 60.0
SYSTEM_TIMEOUT_S = 5.0  # a 1 s source must show as stale within seconds, not after the 30 s default
STILL_RUNNING = "previous fetch still running"
GRACEFUL_SHUTDOWN_S = 3  # see the entry point at the bottom
DEFAULT_PORT = 8000
HOST = "127.0.0.1"  # fixed: the server is loopback-only (not configurable, on purpose)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})  # the only Host names a request may use (any port)
# The only Origins a browser request may carry (Tauri 2 on Windows / macOS and Linux). Dev servers are added by `python server.py`
# alone, from DASHBOARD_DEV_ORIGINS (dev_origins_from_env); create_app's default never includes them.
DEFAULT_ALLOWED_ORIGINS = frozenset({"http://tauri.localhost", "tauri://localhost"})
_DEV_ORIGIN = re.compile(r"http://(?:localhost|127\.0\.0\.1):([0-9]{1,5})")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")
Outcome = tuple[bool, object]  # (True, fetcher result) or (False, exception)


@dataclass(frozen=True)
class Source:
    """One cached key: how to fetch it, how often, how to store a result and how to show it.

    `store(cache, key, result, clock) -> bool` writes a fetched result to the cache and returns True when it
    counts as a success (the Refresher then bumps the key's generation); None means `_store_plain`.
    `body(entry)` builds the JSON body, shared by the GET route and the stream.
    """

    key: str
    fetcher: Callable[[], dict]
    interval_s: float
    body: Callable[[CacheEntry], dict]
    store: Callable[[Cache, str, dict, Callable[[], datetime]], bool] | None = None
    timeout_s: float | None = None  # this source's fetch timeout; None = the refresher's fetch_timeout_s

    def __post_init__(self):
        if not self.interval_s > 0:
            raise ValueError(f"{self.key}: interval_s must be positive")
        if self.timeout_s is not None and not self.timeout_s > 0:
            raise ValueError(f"{self.key}: timeout_s must be positive")


class Refresher:
    """Fetches every registered source into the cache, each key on its own interval.

    Single-flight per key: while a refresh for a key is running, further callers wait
    for that same task and reuse its outcome instead of starting another fetch.

    Each fetch runs on its own daemon thread (not the default executor, whose threads
    are joined at exit), so a hung fetcher can never block process exit. The thread
    hands its outcome back to the loop with call_soon_threadsafe.

    Hung-thread guard: wait_for cannot stop a worker thread, so a hanging fetcher keeps
    its thread. A per-key flag, set on the loop before the thread starts and cleared in
    the thread's finally, says "worker still running"; while it is set no new thread is
    started and the cache records "previous fetch still running".

    Late results: a fetch that finishes after its timeout is still stored, unless a newer
    success for that key has been stored since it started (per-key generation counter).
    """

    def __init__(
        self,
        cache: Cache,
        sources: Sequence[Source],
        fetch_timeout_s: float,
        clock: Callable[[], datetime],
    ):
        self._cache = cache
        self._sources = {source.key: source for source in sources}
        self._timeout_s = fetch_timeout_s
        self._clock = clock
        self._inflight: dict[str, asyncio.Task] = {}
        self._worker_running = {key: threading.Event() for key in self._sources}
        self._generation = dict.fromkeys(self._sources, 0)  # bumped whenever a success is stored
        self._closed = False

    async def refresh(self, key: str) -> None:
        """Refresh one key now (single-flight with the background loop). KeyError for an unknown key."""
        if key not in self._sources:
            raise KeyError(key)
        await self._refresh(key)

    async def refresh_weather(self) -> None:
        await self.refresh(WEATHER)

    async def refresh_finance(self) -> None:
        await self.refresh(FINANCE)

    async def refresh_all(self) -> None:
        await asyncio.gather(*(self.refresh(key) for key in self._sources))

    async def _loop(self, source: Source) -> None:
        while True:
            try:
                await self.refresh(source.key)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("refresh cycle failed; will retry in %gs", source.interval_s)
            await asyncio.sleep(source.interval_s)

    async def run_forever(self) -> None:
        """Run one loop per source, each at its own interval; every first fetch starts at once.
        Cancelling this task cancels every loop."""
        loops = [asyncio.ensure_future(self._loop(source)) for source in self._sources.values()]
        try:
            await asyncio.gather(*loops)
        finally:
            for loop_task in loops:
                loop_task.cancel()
            await asyncio.gather(*loops, return_exceptions=True)

    def _fail(self, key: str, reason: str) -> None:
        """Record a failed refresh. For finance, every existing ticker is flagged stale with the
        same reason too, so a per-symbol reader never sees a hung source as fresh."""
        previous = self._cache.get(key)
        if reason.startswith(("timeout", STILL_RUNNING)) and (previous is None or previous.error != reason):
            logger.warning("%s refresh failed: %s", key, reason)  # once per change, not on every repeat
        if key == FINANCE and previous is not None and previous.data is not None:
            errors = dict.fromkeys(previous.data["tickers"], reason)
            flagged = merge_finance(previous.data, {"tickers": {}, "errors": errors}, self._clock())
            if flagged is not None:
                flagged["capped"] = list(previous.data.get("capped", []))
            self._cache.set_failure(key, reason, data=flagged)
            return
        self._cache.set_failure(key, reason)

    async def aclose(self) -> None:
        """Cancel and await any in-flight refresh tasks (used at shutdown). After this, a worker
        that finishes late writes nothing to the cache."""
        self._closed = True
        tasks = list(self._inflight.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._inflight.clear()

    async def _refresh(self, key: str) -> None:
        # No await between the lookup and the insert, so on the event loop this check-and-create
        # is atomic and cannot start two tasks for one key.
        task = self._inflight.get(key)
        if task is None or task.done():
            task = asyncio.ensure_future(self._run(key))
            self._inflight[key] = task
            task.add_done_callback(lambda t, k=key: self._forget(k, t))
        # shield: one waiter being cancelled (client disconnect) must not cancel the shared fetch.
        await asyncio.shield(task)

    def _forget(self, key: str, task: asyncio.Task) -> None:
        if self._inflight.get(key) is task:
            del self._inflight[key]

    def _worker(self, key: str, loop: asyncio.AbstractEventLoop, future: asyncio.Future, generation: int) -> None:
        """Runs on a daemon thread. Never raises; hands (ok, result-or-exception) to the loop."""
        try:
            outcome: Outcome = (True, self._sources[key].fetcher())
        except BaseException as exc:  # noqa: BLE001 - reported through the outcome
            outcome = (False, exc)
        finally:
            self._worker_running[key].clear()
        try:
            loop.call_soon_threadsafe(self._deliver, key, generation, future, outcome)
        except RuntimeError:  # the loop is closed (shutdown): nobody is waiting any more
            logger.debug("%s fetch finished after the event loop closed", key)

    def _deliver(self, key: str, generation: int, future: asyncio.Future, outcome: Outcome) -> None:
        """Runs on the loop. Wakes the waiting _run, or stores a late result if it gave up."""
        if self._closed:
            return
        if not future.done():
            future.set_result(outcome)
            return
        self._store_late(key, generation, outcome)

    def _store_late(self, key: str, generation: int, outcome: Outcome) -> None:
        ok, value = outcome
        if self._generation[key] != generation:
            logger.info("%s: late result ignored; a newer success was stored meanwhile", key)
            return
        if not ok:
            logger.info("%s: late fetch failed (%s); keeping the timeout error", key, type(value).__name__)
            return
        try:
            self._store(key, value)
        except Exception:
            logger.exception("%s late result could not be stored", key)
            return
        logger.info("%s: stored a result that arrived after its timeout", key)

    async def _run(self, key: str) -> None:
        running = self._worker_running[key]
        if running.is_set():
            previous = self._cache.get(key)
            last = previous.error if previous else None
            if last is None:
                reason = STILL_RUNNING
            elif last.startswith(STILL_RUNNING):  # do not nest the message on every refresh
                reason = last
            else:
                reason = f"{STILL_RUNNING} (last error: {last})"
            self._fail(key, reason)
            return
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        running.set()  # on the loop, before the thread exists: no window for a second thread
        try:
            threading.Thread(
                target=self._worker,
                args=(key, loop, future, self._generation[key]),
                name=f"fetch-{key}",
                daemon=True,
            ).start()
        except Exception as exc:  # e.g. "can't start new thread"
            running.clear()
            logger.exception("%s fetch thread could not be started", key)
            self._fail(key, f"unexpected error: {type(exc).__name__}")
            return
        timeout_s = self._sources[key].timeout_s or self._timeout_s  # (timeout_s is validated > 0 when given)
        try:
            ok, outcome = await asyncio.wait_for(future, timeout_s)
        except TimeoutError:
            self._fail(key, f"timeout after {timeout_s:g}s")
            return
        if not ok:
            if isinstance(outcome, SourceUnavailable):
                self._fail(key, str(outcome))
            else:
                logger.error("%s fetch raised an unexpected error", key, exc_info=outcome)
                self._fail(key, f"unexpected error: {type(outcome).__name__}")
            return
        try:
            self._store(key, outcome)
        except Exception as exc:
            logger.exception("%s result could not be stored", key)
            self._fail(key, f"unexpected error: {type(exc).__name__}")

    def _store(self, key: str, result: dict) -> None:
        if not isinstance(result, dict):
            raise TypeError(f"{key} fetcher returned {type(result).__name__}, not dict")
        store = self._sources[key].store or _store_plain
        if store(self._cache, key, result, self._clock):
            self._generation[key] += 1


def _store_plain(cache: Cache, key: str, result: dict, clock: Callable[[], datetime]) -> bool:
    cache.set_success(key, result)
    return True


def _store_partial(cache: Cache, key: str, result: dict, clock: Callable[[], datetime]) -> bool:
    """For a fetcher that may report "errors": a short message. The data is stored without it, and the
    entry is stale with that message as its error (set_partial); without it this is a plain success."""
    data = {name: value for name, value in result.items() if name != "errors"}
    cache.set_partial(key, data, result.get("errors"))
    return True


def _store_finance(cache: Cache, key: str, result: dict, clock: Callable[[], datetime], keep: set[str] | None = None,
                   capped: Sequence[str] = ()) -> bool:
    """`keep`: the symbols the union names now; anything else (a symbol dropped while a fetch was in flight) is left out of
    what is stored, so a removed symbol cannot come back through the merge. `capped`: the symbols the cap left out of the
    union; the payload lists them so a card can say it does not track them."""
    if keep is not None:
        result = {**result, "tickers": {s: t for s, t in result.get("tickers", {}).items() if s in keep},
                  "errors": {s: r for s, r in result.get("errors", {}).items() if s in keep}}
        previous = cache.get(FINANCE)
        if previous is not None and previous.data is not None and any(s not in keep for s in [*previous.data["tickers"], *previous.data["unavailable"]]):
            pruned = {"tickers": {s: t for s, t in previous.data["tickers"].items() if s in keep},
                      "unavailable": {s: r for s, r in previous.data["unavailable"].items() if s in keep}, "capped": list(capped)}
            cache.set_partial(FINANCE, pruned, previous.error) if pruned["tickers"] else cache.invalidate(FINANCE, "settings changed")
    errors = result.get("errors", {})
    if not result.get("tickers"):
        # No symbol succeeded this round: flag the old tickers stale but keep the top-level
        # fetched_at (the time of the last round in which a symbol succeeded).
        previous = cache.get(FINANCE)
        flagged = merge_finance(previous.data if previous else None, result, clock())
        if flagged is not None:
            flagged["capped"] = list(capped)
        reason = "; ".join(f"{s}: {r}" for s, r in errors.items()) or "no symbols fetched"
        cache.set_failure(FINANCE, reason, data=flagged)
        return False
    previous = cache.get(FINANCE)
    merged = merge_finance(previous.data if previous else None, result, clock())
    merged["capped"] = list(capped)
    problems = [f"{s}: {t['error']}" for s, t in merged["tickers"].items() if t["stale"]]
    problems += [f"{s}: {r}" for s, r in merged["unavailable"].items()]
    cache.set_partial(FINANCE, merged, "; ".join(problems) or None)
    return True


def _place_key(key: str) -> str:
    return WEATHER_PLACE_PREFIX + key


def _prune_places(cache: Cache, keep: Sequence[str]) -> None:
    """Forget the per-place entries of places the union no longer holds (nothing is fetched or kept for them)."""
    wanted = {_place_key(key) for key in keep}
    for name in cache.keys():
        if name.startswith(WEATHER_PLACE_PREFIX) and name not in wanted:
            cache.discard(name)


def _assemble_weather(cache: Cache, keys: Sequence[str], capped: Sequence[str], lead_key: str | None) -> tuple[dict | None, str | None]:
    """The weather payload from the per-place entries of `keys`: (data, error). The data carries the stage 1 shape at its
    top level (the reading of `lead_key`, else the first place that has one) so an old reader still works, plus
    `locations` {key: reading with its own fetched_at / stale / error}, `default` (the key the top level describes), `errors`
    {key: why a place has no reading} and `capped` (keys of places the cap left out). (None, first problem) when no place has
    a reading; `error` is the first problem otherwise (stale then)."""
    locations: dict[str, dict] = {}
    errors: dict[str, str] = {}
    problems: list[str] = []
    for key in keys:
        entry = cache.get(_place_key(key))
        if entry is None:  # not fetched yet
            continue
        if entry.data is None:
            errors[key] = entry.error or "not available"
            problems.append(errors[key])
            continue
        locations[key] = {**entry.data, "fetched_at": to_iso(entry.fetched_at), "stale": entry.stale, "error": entry.error}
        if entry.stale:
            problems.append(entry.error or "stale")
    error = problems[0] if problems else None
    if not locations:
        return None, error
    lead = lead_key if lead_key in locations else next(iter(locations))
    top = {name: value for name, value in locations[lead].items() if name not in ("fetched_at", "stale", "error")}
    return {**top, "locations": locations, "default": lead, "errors": errors, "capped": list(capped)}, error


def _store_weather(cache: Cache, key: str, result: dict, clock: Callable[[], datetime]) -> bool:
    """For the weather source's fetch result {"locations": {place key: {"payload": ...} | {"error": why}}, "capped": [...],
    "default": key}: each place's reading goes to its own entry (a place that failed keeps its last reading, stale), then the
    payload the routes and the stream carry is assembled from them."""
    keys = list(result["locations"])
    for place, outcome in result["locations"].items():
        if "payload" in outcome:
            cache.set_success(_place_key(place), outcome["payload"])
        else:
            cache.set_failure(_place_key(place), outcome["error"])
    _prune_places(cache, keys)
    data, error = _assemble_weather(cache, keys, result.get("capped", []), result.get("default"))
    if data is None:
        cache.set_failure(key, error or "no weather")
        return False
    cache.set_partial(key, data, error)
    return True


def _prune_finance(data: dict, symbols: Sequence[str], capped: Sequence[str]) -> dict:
    """The finance payload after the union changed: only the symbols that are still fetched, and the new `capped`."""
    wanted = set(symbols)
    return {**data, "tickers": {s: t for s, t in data["tickers"].items() if s in wanted},
            "unavailable": {s: r for s, r in data["unavailable"].items() if s in wanted}, "capped": list(capped)}


def _fetch_places(fetch_one: Callable[[dict], dict], locations: Sequence[dict], budget_s: float, busy: set[str] | None = None) -> dict:
    """The weather fetch of every place of the union: {"locations": {place key: {"payload": ...} | {"error": why}}}.
    One place is fetched right here and its exception (if any) propagates, exactly as before places existed. Several are
    fetched side by side on daemon threads (a hung one must not hold the process up) within `budget_s` in all; a place that
    fails or is late is reported with its reason, and when none succeeded the first failure is raised. `busy` holds the keys of
    places whose earlier fetch is still running (a hung one): such a place is not started again, only reported, so hung
    threads cannot pile up."""
    busy = set() if busy is None else busy
    if len(locations) == 1:
        place = locations[0]
        return {"locations": {key_of(place): {"payload": fetch_one(place)}}}
    outcomes: dict[str, Outcome] = {}

    def run(place: dict) -> None:
        try:
            outcomes[key_of(place)] = (True, fetch_one(place))
        except BaseException as exc:  # noqa: BLE001 - reported through the outcome
            outcomes[key_of(place)] = (False, exc)
        finally:
            busy.discard(key_of(place))

    threads = []
    for place in locations:
        if key_of(place) in busy:
            outcomes[key_of(place)] = (False, SourceUnavailable(STILL_RUNNING))
            continue
        busy.add(key_of(place))  # (on the calling thread, before the new one exists: no window for a second)
        threads.append(threading.Thread(target=run, args=(place,), name="fetch-weather-place", daemon=True))
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + budget_s
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    results: dict[str, dict] = {}
    first_failure: BaseException | None = None
    for place in locations:
        key = key_of(place)
        ok, value = outcomes.get(key, (False, SourceUnavailable(f"timeout after {budget_s:g}s")))
        if ok:
            results[key] = {"payload": value}
            continue
        if not isinstance(value, SourceUnavailable):
            logger.error("a weather fetch raised an unexpected error", exc_info=value)
        reason = str(value) if isinstance(value, SourceUnavailable) else f"unexpected error: {type(value).__name__}"
        results[key] = {"error": reason}
        first_failure = first_failure or value
    if all("error" in outcome for outcome in results.values()) and first_failure is not None:
        raise first_failure
    return {"locations": results}


def _weather_body(entry: CacheEntry) -> dict:
    return {**entry.data, "fetched_at": to_iso(entry.fetched_at), "stale": entry.stale, "error": entry.error}


_hn_body = _news_body = _system_body = _git_body = _weather_body  # the cached payload plus fetched_at / stale / error


def _finance_body(entry: CacheEntry) -> dict:
    return {
        "tickers": entry.data["tickers"],
        "unavailable": entry.data["unavailable"],
        "capped": entry.data.get("capped", []),
        "fetched_at": to_iso(entry.fetched_at),
        "stale": entry.stale,
        "error": entry.error,
    }


def _accepts_settings(fetcher: Callable) -> bool:
    """True when the fetcher takes a positional argument (the widget's settings); a zero-argument fetcher (the tests' fakes)
    is called as it is."""
    try:
        parameters = inspect.signature(fetcher).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL) for p in parameters)


def _with_settings(store: SettingsStore | UnionState, widget: str, fetcher: Callable, view: Callable[[dict], dict] | None = None) -> Callable[[], dict]:
    """A zero-argument fetcher that reads the widget's settings (or the union of the cards') at fetch time. If they change
    while it runs, the result belongs to the old ones, so it is fetched again (a result is never stored under settings it
    was not fetched with)."""
    if not _accepts_settings(fetcher):
        return fetcher

    def run() -> dict:
        for _ in range(SETTINGS_REFETCHES):
            revision, value = store.snapshot(widget)
            result = fetcher(value if view is None else view(value))
            if store.revision(widget) == revision:
                return result
        raise SourceUnavailable("settings changed while fetching")

    return run


def _weather_from_settings(value: dict) -> dict:
    return get_weather(value["location"])


def _finance_from_settings(value: dict) -> dict:
    return get_finance(value["symbols"])


def _not_available(label: str, entry: CacheEntry | None) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={"message": f"{label} not available yet", "error": entry.error if entry else None},
    )


class HostGuard:
    """Pure-ASGI middleware (not BaseHTTPMiddleware, which would sit in the way of the SSE stream): a request whose
    Host header is not one of `allowed` (compared case-insensitively, any port) gets a 400 in the app's error shape
    and never reaches a route. This is what stops DNS rebinding: a web page that rebinds its own domain to 127.0.0.1
    sends that domain as Host, and without this the browser could read every GET. Binding to loopback does not stop it.
    A missing, empty, repeated or malformed Host is refused too. Starlette's TrustedHostMiddleware answers in plain text.
    """

    def __init__(self, app, allowed):
        self.app = app
        self.allowed = frozenset(name.lower() for name in allowed)

    def _ok(self, headers) -> bool:
        values = [value for key, value in headers if key == b"host"]
        if len(values) != 1:
            return False
        value = values[0].decode("latin-1").strip().lower()
        if value.startswith("["):  # an IPv6 literal: [::1] or [::1]:8000
            end = value.find("]")
            name, rest = (value[: end + 1], value[end + 1 :]) if end > 0 else ("", "x")
            port = rest[1:] if rest.startswith(":") else ("" if rest == "" else None)
        else:
            name, separator, port = value.partition(":")
            port = port if separator else ""
        if port is None or (port != "" and not (port.isascii() and port.isdigit() and len(port) <= 5)):
            return False
        if value.endswith(":"):  # "host:" with an empty port
            return False
        return name in self.allowed

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and not self._ok(scope.get("headers", [])):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            response = JSONResponse({"detail": {"message": "host not allowed", "error": "bad host"}}, status_code=400)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class JsonCORSMiddleware(CORSMiddleware):
    """CORSMiddleware whose refused preflight (an allowed origin asking for a method or header that is not allowed) is a
    400 in the app's error shape instead of Starlette's plain text."""

    def preflight_response(self, request_headers):
        response = super().preflight_response(request_headers)
        if response.status_code == 200:
            return response
        return JSONResponse({"detail": {"message": "cors preflight refused", "error": "bad preflight"}}, status_code=400,
                            headers={key: value for key, value in response.headers.items() if key.lower().startswith("access-control-")})


class OriginGuard:
    """Pure-ASGI middleware (like HostGuard, so /api/stream is covered and nothing is buffered). The Host check stops DNS
    rebinding, but any web page can still make the browser SEND a request to 127.0.0.1 with a valid Host, and CORS stops
    the page from reading the answer, not the request from running. Two cases:
    - A request WITH an Origin (every cross-origin fetch, every POST) that is not exactly one of `allowed` (compared
      exactly, as CORS does: browsers always send lower case; no path, no trailing slash) gets a 403 in the app's error
      shape and never reaches a route. A repeated, empty, `null` or non-ASCII Origin is refused too.
    - A request WITHOUT an Origin passes (curl, tests, other non-browser clients), EXCEPT when it carries a Fetch
      Metadata header showing a cross-site page made it: browsers send no Origin on a no-cors GET (`<img>`, `<script>`),
      so such a page could otherwise hit any GET route or hold a stream open. `Sec-Fetch-Site` must then be exactly one
      `same-origin` or `none` (typing the URL); `cross-site`, `same-site`, a repeated, empty, odd-case or unknown value
      is refused (fail closed). No Sec-Fetch headers at all passes. An allowed Origin passes whatever Sec-Fetch-Site says
      (the Tauri webview is cross-site to 127.0.0.1).
    The submitted value is never echoed or logged (a hostile page could flood the log).
    """

    def __init__(self, app, allowed):
        self.app = app
        self.allowed = frozenset(allowed)

    def _ok(self, headers) -> bool:
        values = [value for key, value in headers if key == b"origin"]
        if not values:
            fetch_site = [value for key, value in headers if key == b"sec-fetch-site"]
            return not fetch_site or (len(fetch_site) == 1 and fetch_site[0] in (b"same-origin", b"none"))
        if len(values) != 1 or not values[0].isascii():
            return False
        return values[0].decode("ascii") in self.allowed

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and not self._ok(scope.get("headers", [])):
            response = JSONResponse({"detail": {"message": "origin not allowed", "error": "bad origin"}}, status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class _Subscriber:
    def __init__(self, pending: set[str]):
        self.pending = pending
        self.wake = asyncio.Event()
        self.task: asyncio.Task | None = None  # the task serving this stream (it also does the sending)


class StreamHub:
    """Fans cache changes out to the open /api/stream connections.

    Each subscriber holds only the SET of keys that changed since it last looked, plus an asyncio.Event,
    so memory per client is bounded (at most one pending item per key) and a slow client skips
    intermediate versions but always ends on the latest. An event is built from the cache at send time,
    with the same body functions the GET routes use.

    `notify` is the cache's on_change callback: it may run on any thread, so it hands off to the loop
    with call_soon_threadsafe. `close` ends every stream and rejects new ones; it is idempotent.

    A client that stays connected but stops reading leaves its stream stuck inside `send()`, where a wake-up
    cannot reach it. So `close` also gives every stream STRAGGLER_S to end by itself, then cancels the task
    serving it.
    """

    STRAGGLER_S = 1.0

    def __init__(self, heartbeat_s: float):
        self._heartbeat_s = heartbeat_s
        self.heartbeat_s = heartbeat_s  # read by the agents stream (A3), which sends its own pings
        self._cache: Cache | None = None
        self._sources: dict[str, Source] = {}
        self._texts: dict[str, tuple[int, str]] = {}  # key -> (version, SSE text): one per key, so bounded
        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: set[_Subscriber] = set()
        self._closed = False

    def bind(self, cache: Cache, sources: Sequence[Source]) -> None:
        self._cache = cache
        self._sources = {source.key: source for source in sources}

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def subscribers(self) -> int:
        return len(self._subscribers)

    def notify(self, key: str, version: int) -> None:
        if self._closed or self._loop is None:
            return
        try:
            self._loop.call_soon_threadsafe(self._mark, key)
        except RuntimeError:  # the loop is closed (shutdown): nobody is listening
            logger.debug("%s changed after the event loop closed", key)

    def _mark(self, key: str) -> None:
        if self._closed or key not in self._sources:  # (the per-place weather entries are cached but not streamed)
            return
        for subscriber in self._subscribers:
            subscriber.pending.add(key)
            subscriber.wake.set()

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for subscriber in self._subscribers:
            subscriber.wake.set()
        if self._subscribers and self._loop is not None:
            try:
                self._loop.call_later(self.STRAGGLER_S, self._cancel_stragglers)
            except RuntimeError:  # the loop is closed: nothing left to cancel
                pass

    def close_threadsafe(self) -> None:
        """`close` from any thread (the stdin watcher). Before the loop is attached there is nothing to close."""
        if self._loop is None:
            return
        with contextlib.suppress(RuntimeError):  # the loop is already closed
            self._loop.call_soon_threadsafe(self.close)

    def _cancel_stragglers(self) -> None:
        for subscriber in list(self._subscribers):
            logger.info("stream did not end after close (client not reading?); cancelling it")
            self._subscribers.discard(subscriber)
            if subscriber.task is not None:
                subscriber.task.cancel()

    def _text(self, key: str) -> tuple[int, str] | None:
        """(version, SSE text) of this key's current state, or None if it has never been written. The text is built
        once per version and shared by every subscriber (it is not rebuilt, copied or serialized per client)."""
        version = self._cache.version(key)
        if version == 0:
            return None
        cached = self._texts.get(key)
        if cached is None or cached[0] < version:
            entry, version = self._cache.get_versioned(key)  # the entry and its version, read together
            available = entry.data is not None
            body = self._sources[key].body(entry) if available else None
            data = {"version": version, "available": available, "body": body, "error": None if available else entry.error}
            cached = (version, f"event: {key}\nid: {version}\ndata: {json.dumps(data, allow_nan=False)}\n\n")
            self._texts[key] = cached
        return cached

    def _event(self, key: str, sent: dict[str, int]) -> str | None:
        """The SSE text for this key's current state, or None if there is nothing new to send."""
        current = self._text(key)
        if current is None or current[0] <= sent.get(key, 0):
            return None
        sent[key] = current[0]
        return current[1]

    async def events(self):
        """Async iterator of SSE text chunks: a retry hint, the current state, then one event per change
        and a `: ping` comment whenever a heartbeat interval passes with nothing else to send.

        A Last-Event-ID header is ignored on purpose: a reconnecting client simply gets the snapshot again.
        """
        if self._closed:
            return
        subscriber = _Subscriber(pending=set(self._sources))  # registered before the snapshot: no change is missed
        self._subscribers.add(subscriber)
        subscriber.task = asyncio.current_task()
        sent: dict[str, int] = {}
        try:
            yield "retry: 5000\n\n"
            while not self._closed:
                subscriber.wake.clear()
                keys, subscriber.pending = sorted(subscriber.pending), set()
                for key in keys:
                    chunk = self._event(key, sent)
                    if chunk is not None:
                        yield chunk
                if subscriber.pending:
                    continue
                try:
                    await asyncio.wait_for(subscriber.wake.wait(), self._heartbeat_s)
                except TimeoutError:
                    if not self._closed:
                        yield ": ping\n\n"
        finally:
            # Starlette never aclose()s the body iterator, so this runs when the generator is finalized
            # (prompt under CPython refcounting) or when the serving task is cancelled.
            self._subscribers.discard(subscriber)


def _close_streams_on_signal(hub: StreamHub, loop: asyncio.AbstractEventLoop):
    """uvicorn waits for open connections to finish BEFORE it runs lifespan shutdown, and a stream never
    finishes by itself. So wrap the process's exit signal handlers (uvicorn installs its own before the
    lifespan starts): on Ctrl+C / Ctrl+Break / SIGTERM, end the streams first, then call uvicorn's handler.
    Returns a function that restores the previous handlers. Hooks nothing off the main thread (tests).

    Relies on uvicorn (pinned in requirements.txt): its signal handlers are installed before the lifespan
    startup runs, and open connections are awaited before lifespan shutdown. The real-process tests in
    tests/test_stream_process.py guard both; re-run them when upgrading uvicorn or Starlette."""
    hooked: dict[int, tuple[object, object]] = {}  # signal -> (previous handler, our wrapper)

    def make(prev):
        def handler(signum, frame):
            with contextlib.suppress(RuntimeError):  # the loop is already closed
                loop.call_soon_threadsafe(hub.close)
            if callable(prev):
                prev(signum, frame)
            elif prev == signal.SIG_DFL:  # the host installed no Python handler: do what the default does
                signal.signal(signum, signal.SIG_DFL)
                signal.raise_signal(signum)

        return handler

    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            prev = signal.getsignal(sig)
            wrapper = make(prev)
            signal.signal(sig, wrapper)
            hooked[sig] = (prev, wrapper)
        except ValueError:  # not the main thread
            logger.debug("stream: cannot hook %s off the main thread", name)

    def restore() -> None:
        for sig, (prev, wrapper) in hooked.items():
            with contextlib.suppress(ValueError, TypeError):
                if signal.getsignal(sig) is wrapper:
                    signal.signal(sig, prev)

    return restore


AGENTS_AUTH_HEADER = "X-MC-Auth"  # the same header names as the collector channel (core/agents/channel.py)
AGENTS_PROOF_HEADER = "X-MC-Auth-Response"
AGENTS_MAX_BODY = 1024
DEADLINES_MAX_BODY = 4096  # an add or edit body: four short fields (wi-b)
AGENTS_MAX_STREAMS = 4  # open /api/agents/stream connections at once (each needs its own ticket anyway)


def _agents_error(status: int, message: str, error: str) -> tuple[int, dict]:
    return status, {"detail": {"message": message, "error": error}}


def _add_agents_routes(app: FastAPI, config: "agents_api.AgentsConfig | None", hub: "StreamHub", clock,
                       autostart: "agents_autostart.Autostart | None" = None) -> None:
    """Stage 3 A3: the read-only agents API (docs/briefs/s3-a3-api-widgets.md, docs/v3-collector-channel.md section 3.4).

    Every /api/agents/* route except the stream needs the app principal: an X-MC-Auth signature over (time, nonce, method,
    raw path with its query, body hash), +-30 s, a nonce cache; no bearer secret. Every answer to a signed request carries
    X-MC-Auth-Response (the Rust side verifies it), errors after the signature included; a 401 has none (there is no
    request to bind it to). The stream (EventSource cannot send a header) needs a single-use ticket from a signed POST,
    bound to the stream path and valid 30 s, and it carries change notices only: the data is always read through the
    signed routes. The Host and Origin guards run first, as for every route. Read-only: the store is read per request with
    a StoreReader (mode=ro); a wipe goes to the collector, signed, and its answer is verified."""
    key = None
    if config is not None and config.key is not None:
        if config.demo or not hmac.compare_digest(config.key, agents_api.DEMO_KEY):
            key = config.key
        else:
            logger.warning("agents routes off: the demo key is accepted by the demo server only")
    live = {"auth": agents_api.AppAuth(key) if key is not None else None,  # replaced once, when a missing secret appears
            "collector": config.collector if config else None}
    # 5.2 CR: at a collector restart, is this process's code still the code on disk? (the health answer's server_code;
    # read from app.state per answer, so a test can hand in a watch over its own files)
    app.state.agents_code_watch = agents_api.CodeWatch()
    retry = config.retry if config is not None and key is None and not config.demo else None
    tickets = agents_api.TicketBook()
    view = agents_api.AgentsView(config.store_path if config else None, pricer=config.pricer if config else None,
                                 billing_for=config.billing_for if config else None,
                                 context_pricer=config.context_pricer if config else None,
                                 contexts=config.contexts if config else None,
                                 load_settings=config.load_settings if config else None,
                                 load_agents_settings=config.load_agents_settings if config else None,
                                 assumed=config.assumed if config else None,
                                 clock=clock, local_tz=config.local_tz if config else None)

    async def refresh_after_change(what: str) -> None:
        """b9b S6 (planner code review): the refresh after a change the collector already made (a launch that started,
        a saved setting). A failure here (a busy or locked store) must never turn that success into an unsigned 500:
        the next read refreshes anyway. The action word and the error's type only are logged."""
        try:
            await run_in_threadpool(lambda: view.refresh(force=True))
        except Exception as error:  # noqa: BLE001 - see above
            logger.warning("agents refresh after %s error %s", what, type(error).__name__)

    poll_s = config.stream_poll_s if config else 1.0
    open_streams = [0]
    app.state.agents_view = view
    app.state.agents_tickets = tickets
    app.state.agents_collector = lambda: live["collector"]  # wi-a F1: the projects list asks it whether the launch settings are approved
    unauthorized = (401, {"detail": {"message": "unauthorized", "error": "unauthorized"}})

    def plain(status: int, payload: dict) -> Response:
        return JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})

    def take_retry() -> None:
        """Review S7: a secret that was only missing at start is read again (throttled inside KeySource)."""
        got = retry.poll()
        if got is not None and live["auth"] is None:
            live["auth"], live["collector"] = agents_api.AppAuth(got[0]), got[1]
            logger.info("agents routes on: the app secret is there now")

    async def current_auth():
        if live["auth"] is None and retry is not None and not retry.final:
            await run_in_threadpool(take_retry)  # a file read and an ACL check: off the event loop
        return live["auth"]

    def signed(header: str, status: int, payload: dict) -> Response:
        body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        return Response(body, status_code=status, media_type="application/json",
                        headers={AGENTS_PROOF_HEADER: live["auth"].proof(header, status, body), "Cache-Control": "no-store"})

    def raw_target(request: Request) -> str:
        raw = request.scope.get("raw_path") or request.scope["path"].encode()
        query = request.scope.get("query_string") or b""
        return raw.decode("latin-1") + ("?" + query.decode("latin-1") if query else "")

    async def check(request: Request) -> tuple[str | None, bytes, Response | None]:
        """(header, body, None) for a request that passed, else (None, b"", the refusal)."""
        auth = await current_auth()
        if auth is None:
            return None, b"", plain(*_agents_error(503, "agents data is not available", "agents unavailable"))
        values = request.headers.getlist(AGENTS_AUTH_HEADER)
        length = request.headers.get("content-length")
        if length is not None and not (length.isascii() and length.isdigit() and len(length) <= 6
                                       and int(length) <= AGENTS_MAX_BODY):
            return None, b"", plain(*unauthorized)
        chunks, size = [], 0  # read at most AGENTS_MAX_BODY + 1 bytes, even without a Content-Length (review R4)
        async for chunk in request.stream():
            size += len(chunk)
            if size > AGENTS_MAX_BODY:
                return None, b"", plain(*unauthorized)
            chunks.append(chunk)
        body = b"".join(chunks)
        if len(values) != 1:  # exactly one X-MC-Auth header
            return None, b"", plain(*unauthorized)
        if not auth.verify(values[0], request.method, raw_target(request), body):
            if auth.busy:
                return None, b"", plain(*_agents_error(503, "busy", "busy"))
            return None, b"", plain(*unauthorized)
        return values[0], body, None

    def level_of(request: Request) -> str:
        values = request.query_params.getlist("privacy")
        return agents_api.privacy_level(values[0] if len(values) == 1 else None)

    def read_route(path: str, build):
        async def route(request: Request):
            header, _, refusal = await check(request)
            if refusal is not None:
                return refusal
            level = level_of(request)
            try:
                payload = await run_in_threadpool(build, level)
            except Exception as exc:  # the type only, and the answer is still signed
                logger.warning("agents route failed (%s)", type(exc).__name__)
                return signed(header, *_agents_error(500, "internal error", type(exc).__name__))
            return signed(header, 200, payload)

        app.add_api_route(path, route, methods=["GET"], include_in_schema=False)

    read_route("/api/agents/live", lambda level: agents_api.live(view, level))
    read_route("/api/agents/attention", lambda level: agents_api.attention(view, level))
    read_route("/api/agents/usage", lambda level: agents_api.usage(view, level))
    read_route("/api/agents/health", lambda level: agents_api.health(view, live["collector"],
                                                                     watch=app.state.agents_code_watch))
    def project_suggestions() -> dict:
        """A3c: the collector's in-memory folder-name suggestions, verified (agents_api.projects asks for them at privacy
        off only, and checks every one again). The collector down or unverified: none. Never logged, never stored."""
        collector = live["collector"]
        if collector is None or not hasattr(collector, "suggestions"):
            return {}
        answer = collector.suggestions()
        if answer.state != "ok" or not isinstance(answer.body, dict):
            return {}
        offered = answer.body.get("suggestions")
        return offered if isinstance(offered, dict) else {}

    # A3b: names at privacy off only; A3c: with the suggestions merged in here (one signed answer, see the A3c report)
    read_route("/api/agents/projects",
               lambda level: agents_api.projects(view, level, suggestions=project_suggestions))

    # B6a: one run's detail for the Agents page (docs/briefs/s4-b5-b6a-agents-page.md). `id` is exactly one run id (a
    # UUID): a malformed id and a run the store does not know get the same fixed, signed "not found" (an answer never says
    # which). Masked like /live by the signed privacy level; bounded and content-free (agents_api.run_detail).
    not_found = _agents_error(404, "no such run", "not found")

    async def agents_run(request: Request):
        header, _, refusal = await check(request)
        if refusal is not None:
            return refusal
        ids = request.query_params.getlist("id")
        run_id = agents_api.valid_run_id(ids[0]) if len(ids) == 1 else None
        if run_id is None:
            return signed(header, *not_found)
        try:
            payload = await run_in_threadpool(agents_api.run_detail, view, run_id, level_of(request))
        except Exception as exc:  # the type only, and the answer is still signed
            logger.warning("agents route failed (%s)", type(exc).__name__)
            return signed(header, *_agents_error(500, "internal error", type(exc).__name__))
        return signed(header, *not_found) if payload is None else signed(header, 200, payload)

    app.add_api_route("/api/agents/run", agents_run, methods=["GET"], include_in_schema=False)

    def json_object(body: bytes) -> dict | None:
        try:
            value = json.loads(body.decode("utf-8")) if body else None
        except (ValueError, UnicodeDecodeError):
            return None
        return value if isinstance(value, dict) else None

    # --- 5.2 AS: Windows Hello on the wipe, turning autostart off and desk pairing (core/agents/hello_gate.py). The collector
    # holds the challenges and checks every proof (its channel takes the app key, which an agent can read, so it must);
    # server.py checks the shapes, refuses a gated request with no proof at all before anything else, and maps the
    # collector's verified refusals to fixed words (never its text).
    gate_messages = {"hello required": "This change needs Windows Hello.",
                     "proof refused": "The Windows Hello proof was not accepted.",
                     "unknown change": "That approval was not prepared, or was already used.",
                     "expired": "That approval expired: try again.",
                     "presence unavailable": "Windows Hello is not available to the dashboard yet.",
                     "too many pending": "Too many changes are waiting for Windows Hello. Try again later.",
                     "invalid request": "invalid request"}

    def gate_error(word: str) -> tuple[int, dict]:
        return _agents_error(agents_hello.WORDS[word], gate_messages[word], word)

    def gate_refused(answer) -> tuple[int, dict] | None:
        """A verified refusal from the collector's gate, as served; None for any other answer."""
        word = answer.body.get("error") if answer.state == "error" and isinstance(answer.body, dict) else None
        if isinstance(word, str) and word in gate_messages and agents_hello.WORDS[word] == answer.status:
            return gate_error(word)
        return None

    def gate_proof(value: dict) -> tuple[dict | None, tuple[int, dict] | None]:
        """(the shaped proof, None) or (None, the refusal): none at all is "hello required", a malformed one invalid."""
        if "hello" not in value:
            return None, gate_error("hello required")
        proof = agents_hello.proof_shape(value["hello"])
        return (proof, None) if proof is not None else (None, _agents_error(400, "invalid request", "invalid body"))

    @app.post("/api/agents/wipe", include_in_schema=False)
    async def agents_wipe(request: Request):
        header, body, refusal = await check(request)
        if refusal is not None:
            return refusal
        value = json_object(body)
        if value is None or set(value) - {"include_salt", "hello"} \
                or not isinstance(value.get("include_salt", False), bool):
            return signed(header, *_agents_error(400, "invalid request", "invalid body"))
        include_salt = bool(value.get("include_salt", False))
        proof, refused = gate_proof(value)  # 5.2 AS: every wipe needs Hello (the salt reset is its own approval)
        if refused is not None:
            return signed(header, *refused)
        collector = live["collector"]
        if collector is None:
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        answer = await run_in_threadpool(collector.wipe, include_salt, proof)
        if answer.state == "down":
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        if (refused := gate_refused(answer)) is not None:  # 5.2 AS: nothing was wiped
            return signed(header, *refused)
        if answer.state == "error" and answer.status == 409 and isinstance(answer.body, dict)                 and answer.body.get("error") == "carry failed":  # 5.2 DF-A: a verified refusal; nothing was wiped
            return signed(header, *_agents_error(409, CARRY_REFUSED, "carry failed"))
        if answer.state != "ok" or answer.body.get("ok") is not True:  # an unverified answer is no answer (a squatter)
            return signed(header, *_agents_error(502, "the collector's answer could not be verified", "collector unverified"))
        view.reset("wipe")
        before = answer.body.get("events_before")
        logger.info("agents store wiped (salt reset: %s)", include_salt)
        return signed(header, 200, {"ok": True, "salt_reset": include_salt,
                                    "events_before": before if type(before) is int and before >= 0 else None})

    def settings_change(value) -> dict | None:
        """A3b: exactly one change, the collector's own shapes: a label set or cleared, or the titles switch. The label's
        text is checked again by the collector (the only writer of the file); here only the shape."""
        if not isinstance(value, dict):
            return None
        if set(value) == {"titles"} and isinstance(value["titles"], bool):
            return {"titles": value["titles"]}
        if set(value) == {"project_hash", "label"} and isinstance(value["project_hash"], str) \
                and (value["label"] is None or isinstance(value["label"], str)):
            return {"project_hash": value["project_hash"], "label": value["label"]}
        if set(value) == {"project_hash", "hidden"} and isinstance(value["project_hash"], str) \
                and isinstance(value["hidden"], bool):  # A3c: hide or show one project in the Settings list
            return {"project_hash": value["project_hash"], "hidden": value["hidden"]}
        if set(value) == {"run_id", "turn_ended_at"} and isinstance(value["run_id"], str) \
                and isinstance(value["turn_ended_at"], str):  # B4: mark a run's turn end seen (values: the collector's)
            return {"run_id": value["run_id"], "turn_ended_at": value["turn_ended_at"]}
        if set(value) == {"side_sessions"} and isinstance(value["side_sessions"], bool):  # CS: the Your turn switch
            return {"side_sessions": value["side_sessions"]}
        if set(value) == {"run_id", "hidden"} and isinstance(value["run_id"], str) \
                and isinstance(value["hidden"], bool):  # HR: hide a run from the board, or show it again
            return {"run_id": value["run_id"], "hidden": value["hidden"]}
        if set(value) == {"run_id", "finished"} and isinstance(value["run_id"], str) and isinstance(
                value["finished"], bool):  # 5.3 E2b item 7: Mark finished (or undo it)
            return {"run_id": value["run_id"], "finished": value["finished"]}
        if agents_desk_reply.is_app_change(value):  # 5.2 RP: view, open (the tap) or cancel a pending desk reply
            return agents_desk_reply.normalize_app_change(value)
        return agents_quiet.normalize(value)  # 5.2 SN/FO: snooze a row, wake it, focus mode (None: not one of them)

    @app.post("/api/agents/settings", include_in_schema=False)
    async def agents_settings_route(request: Request):
        """A3b: forwards one settings change to the collector (signed), and verifies its answer. server.py never writes the
        file: the collector does, atomically. Turning titles off makes the collector purge every stored title."""
        header, body, refusal = await check(request)
        if refusal is not None:
            return refusal
        value = json_object(body)
        prepare = agents_hello.prepare_shape(value)  # 5.2 AS: a Hello approval asked for (no new route: no app rebuild)
        if prepare is not None:
            return await hello_prepare(header, prepare["action"])
        if agents_hello.pairing_action(value) is not None:  # 5.2 CM: pair or unpair the desk; 5.2 AS: with Hello
            proof, refused = gate_proof(value)
            if refused is not None:
                return signed(header, *refused)
            change = {"desk": value["desk"], "hello": proof}
        else:
            change = settings_change(value)
        if change is None:
            return signed(header, *_agents_error(400, "invalid request", "invalid body"))
        collector = live["collector"]
        if collector is None:
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        answer = await run_in_threadpool(collector.settings, change)
        if answer.state == "down":
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        if "hello" in change and (refused := gate_refused(answer)) is not None:  # 5.2 AS: nothing was paired
            return signed(header, *refused)
        refused = answer.body.get("error") if answer.state == "error" and isinstance(answer.body, dict) else None
        if answer.state == "error" and answer.status == 400 and refused == "invalid label":  # the collector's label rules
            return signed(header, *_agents_error(400, "the name is not allowed", "invalid label"))
        if answer.state == "error" and answer.status == 400 and refused == "too many hidden":  # A3c
            return signed(header, *_agents_error(400, "too many hidden projects", "too many hidden"))
        if answer.state == "error" and answer.status == 400 and refused == "unknown run":  # HR: not on the board
            return signed(header, *_agents_error(400, "that run is not on the board", "unknown run"))
        if answer.state == "error" and answer.status == 400 and refused == "run busy":  # 5.3 E2b item 7: not idle
            return signed(header, *_agents_error(400, "that run is working or waiting", "run busy"))
        if answer.state == "error" and answer.status == 400 and refused == "not marked":  # 5.3 E2b item 7: undo
            return signed(header, *_agents_error(400, "that run is not marked finished", "not marked"))
        if answer.state == "error" and answer.status == 400:  # (fix round 6) a change the collector did not understand
            return signed(header, *_agents_error(400, "the change was not understood", "invalid request"))
        if answer.state == "error" and answer.status == 503 and refused == "settings unreadable":  # (fix round 2)
            return signed(header, *_agents_error(503, "the agents settings file could not be read", "settings unreadable"))
        if answer.state == "error":  # a verified answer that is not a success: nothing was changed
            return signed(header, *_agents_error(502, "the collector could not save the change", "collector refused"))
        if answer.state != "ok" or answer.body.get("ok") is not True:
            return signed(header, *_agents_error(502, "the collector's answer could not be verified", "collector unverified"))
        if "desk_reply" in change:  # 5.2 RP: the reply's own answer (its words go to the app only, never to a log)
            served = agents_desk_reply.served_app_answer(answer.body)
            if served is None:
                return signed(header, *_agents_error(502, "the collector's answer could not be verified",
                                                     "collector unverified"))
            if change["desk_reply"] != "view":
                await refresh_after_change("settings")  # the desk file's marker went: the next answers read it
            return signed(header, 200, served)
        await refresh_after_change("settings")  # the next answers read the new file at once
        body_out = answer.body
        titles, labels, purged = body_out.get("titles"), body_out.get("labels"), body_out.get("purged")
        hidden = body_out.get("hidden")
        return signed(header, 200, {"ok": True, "titles": titles if isinstance(titles, bool) else None,
                                    "labels": labels if type(labels) is int and labels >= 0 else None,
                                    "hidden": hidden if type(hidden) is int and hidden >= 0 else None,
                                    "purged": purged if type(purged) is int and purged >= 0 else None})

    async def hello_prepare(header: str, action: str) -> Response:
        """5.2 AS: the collector's challenge and summary for one gated move, each field checked again."""
        collector = live["collector"]
        if collector is None or not hasattr(collector, "hello_prepare"):
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        answer = await run_in_threadpool(collector.hello_prepare, action)
        if answer.state == "down":
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        if (refused := gate_refused(answer)) is not None:
            return signed(header, *refused)
        served = agents_hello.served_prepare(answer.body, action) if answer.state == "ok" else None
        if served is None:
            return signed(header, *_agents_error(502, "the collector's answer could not be verified", "collector unverified"))
        return signed(header, 200, served)

    # --- B1: the presence proof (docs/briefs/s4-b1-presence.md). server.py checks shapes and forwards; the collector holds
    # the key, the challenges and the rules, and verifies every Hello signature. Answers are re-checked field by field
    # (agents_presence.served*), and an unverified collector answer is no answer (a squatter could fake one).
    presence_errors = {
        400: {"invalid key": "the key is not an RSA-2048 public key", "demo key": "the demo key is refused here",
              "invalid request": "the request was not understood"},
        403: {"proof refused": "the Hello signature was not accepted"},
        409: {"key exists": "a Hello key is already enrolled",
              "reset needed": "no accepted Hello key can confirm this one: delete both presence files by hand",
              "key changed": "the Hello key changed during the request"},
        503: {"busy": "too many open requests, try again"},
    }

    async def presence_forward(header: str, body: bytes, shape, call, served, *, proof_route: bool = False):
        """One forwarded presence call, after the app's signature passed: the body's shape (`shape(value)`: the collector's
        body, or False), the collector's verified answer, mapped to a fixed set of errors."""
        forward = shape(json_object(body) if body else None)
        if forward is False:
            return signed(header, *_agents_error(400, "invalid request", "invalid request"))
        collector = live["collector"]
        if collector is None or not hasattr(collector, "presence_status"):
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        answer = await run_in_threadpool(call, collector, forward)
        if answer.state == "down":
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        if proof_route and answer.state == "unverified" and answer.status == 401:
            # the PRESENCE principal refused the proof (a 401 carries no answer proof: faking one only fakes a refusal)
            return signed(header, *_agents_error(403, presence_errors[403]["proof refused"], "proof refused"))
        if answer.state == "error" and isinstance(answer.body, dict):
            word = answer.body.get("error")
            known = presence_errors.get(answer.status, {})
            if isinstance(word, str) and word in known:
                return signed(header, *_agents_error(answer.status, known[word], word))
            return signed(header, *_agents_error(502, "the collector refused the request", "collector refused"))
        out = served(answer.body) if answer.state == "ok" and answer.body.get("ok") is True else None
        if out is None:
            return signed(header, *_agents_error(502, "the collector's answer could not be verified", "collector unverified"))
        return signed(header, 200, out)

    async def agents_presence(request: Request):
        header, body, refusal = await check(request)
        if refusal is not None:
            return refusal
        return await presence_forward(header, body, agents_presence_mod.status_shape,
                                      lambda c, _: c.presence_status(), agents_presence_mod.served_status)

    async def agents_presence_challenge(request: Request):
        header, body, refusal = await check(request)
        if refusal is not None:
            return refusal
        return await presence_forward(header, body, agents_presence_mod.challenge_shape,
                                      lambda c, value: c.presence_challenge(value["purpose"], value["bind"]),
                                      agents_presence_mod.served_challenge)

    async def agents_presence_enrol(request: Request):
        header, body, refusal = await check(request)
        if refusal is not None:
            return refusal
        return await presence_forward(header, body, agents_presence_mod.enrol_shape,
                                      lambda c, value: c.presence_enrol(value), agents_presence_mod.served_enrolled)

    async def agents_presence_remove(request: Request):
        header, body, refusal = await check(request)
        if refusal is not None:
            return refusal
        return await presence_forward(header, body, agents_presence_mod.remove_shape,
                                      lambda c, value: c.presence_remove(value), agents_presence_mod.served_removed,
                                      proof_route=True)

    app.add_api_route("/api/agents/presence", agents_presence, methods=["GET"], include_in_schema=False)
    app.add_api_route("/api/agents/presence/challenge", agents_presence_challenge, methods=["POST"],
                      include_in_schema=False)
    app.add_api_route("/api/agents/presence/enrol", agents_presence_enrol, methods=["POST"], include_in_schema=False)
    app.add_api_route("/api/agents/presence/remove", agents_presence_remove, methods=["POST"], include_in_schema=False)

    @app.post("/api/agents/stream-ticket", include_in_schema=False)
    async def agents_ticket(request: Request):
        header, body, refusal = await check(request)
        if refusal is not None:
            return refusal
        if json_object(body) != {}:
            return signed(header, *_agents_error(400, "invalid request", "invalid body"))
        ticket = tickets.issue(agents_api.STREAM_PATH)
        if ticket is None:
            return signed(header, *_agents_error(503, "busy", "busy"))
        return signed(header, 200, {"ticket": ticket, "expires_in_s": agents_api.TICKET_TTL_S,
                                    "path": agents_api.STREAM_PATH})

    last_diag = [-1e9]

    @app.post("/api/agents/diag", include_in_schema=False)
    async def agents_diag(request: Request):
        """HC-lag: the webview's change-notice counters (counts only, exactly stream_diag.CLIENT_FIELDS), logged as one line
        next to the stream's own (docs/briefs/s4-hc-lag-report.md). Signed like every agents route; at most one line per
        CLIENT_MIN_GAP_S (a closer report is answered, not logged)."""
        header, body, refusal = await check(request)
        if refusal is not None:
            return refusal
        line = stream_diag.client_line(json_object(body))
        if line is None:
            return signed(header, *_agents_error(400, "invalid request", "invalid body"))
        now = time.monotonic()
        logged = now - last_diag[0] >= stream_diag.CLIENT_MIN_GAP_S
        if logged:
            last_diag[0] = now
            stream_diag.logger.info(line)
        return signed(header, 200, {"ok": True, "logged": logged})

    # B8b: the datasets the kept scores name, with their counts (docs/briefs/s4-b8b-scores.md L4). Signed like every agents
    # route; dataset ids are served at privacy off only (masked from semi up).
    read_route("/api/agents/datasets", lambda level: agents_api.datasets(view, level))

    def store_seq() -> tuple[int, int, int]:
        """The view's seq, the store's rewrite generation (a rewrite in place keeps seq) and the view's shadow swaps
        (HC-app: a rebuild swapped in can bring a fill-in with seq and generation unchanged)."""
        status = view.refresh()
        return (status["seq"], status["rewrite_gen"], view.swaps) if status["present"] else (-1, -1, -1)

    def current_seq() -> tuple:
        """What the notices compare: store_seq, and wi-m's warm-up state (the answers go from "loading" to the rows
        when the first catch-up is priced, or to "late" at the time cap, with seq unmoved). O(1) after the refresh."""
        return (*store_seq(), view.warmup())

    stream_numbers = itertools.count(1)  # HC-lag: a per-start connection number for the diagnostics lines (nothing else)

    async def notices():
        """HC-lag (docs/briefs/s4-hc-lag-report.md): counts what it computes and writes (stream_diag.StreamStats, one line
        a minute and one at the end). A poll that raises a store error (sqlite, OS, StoreError) is counted and logged (its
        type only) and the stream goes on: it used to end the stream, and the client then waited for its reconnect. Any
        other exception (a bug) still ends the stream. The heartbeat is an `event: ping` (not a
        `: ping` comment, which an EventSource never shows to its page), so the client can tell a frozen connection
        from a quiet store (its watchdog, frontend/src/api/agents.ts)."""
        stats = stream_diag.StreamStats(next(stream_numbers))
        stats.opening()
        version, last, quiet_since = 0, None, time.monotonic()
        phase = "closed"
        try:
            yield "retry: 5000\n\n"
            while not hub.closed:
                began = time.monotonic()
                try:
                    seq = await run_in_threadpool(current_seq)
                except (sqlite3.Error, OSError, StoreError) as exc:  # a locked or busy store: the next poll tries again
                    stats.poll_failed(exc)
                    seq = last
                stats.polled(time.monotonic() - began)
                if seq != last:
                    last, version = seq, version + 1
                    stats.notice_due()
                    began = time.monotonic()
                    yield f"event: agents\nid: {version}\ndata: {json.dumps({'version': version})}\n\n"
                    stats.wrote(time.monotonic() - began, notice=True)  # resumed: Starlette's send() returned
                    quiet_since = time.monotonic()
                elif time.monotonic() - quiet_since >= hub.heartbeat_s:  # time, not loop turns (slow polls)
                    began = time.monotonic()
                    yield "event: ping\ndata: {}\n\n"
                    stats.wrote(time.monotonic() - began, notice=False)
                    quiet_since = time.monotonic()
                stats.maybe_summary()
                began = time.monotonic()
                await asyncio.sleep(poll_s)
                stats.woke(time.monotonic() - began - poll_s)
            phase = "server_closing"
        except asyncio.CancelledError:
            phase = "cancelled"  # the client went away (or the shutdown cancelled a straggler)
            raise
        except GeneratorExit:
            phase = "client_gone"
            raise
        except Exception as exc:
            phase = "error_" + type(exc).__name__
            raise
        finally:
            stats.summary(phase)

    class StreamSlot(StreamingResponse):
        """A8 (review): a stream's place under AGENTS_MAX_STREAMS is taken in the route, in the same step as the check (no
        await between them, so concurrent opens cannot all pass it), and given back when the response ends, however it
        ends (a client gone before the first chunk never starts the generator, so the generator cannot give it back)."""

        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                open_streams[0] -= 1

    @app.get(agents_api.STREAM_PATH, include_in_schema=False)
    async def agents_stream(request: Request):
        if await current_auth() is None:
            return plain(*_agents_error(503, "agents data is not available", "agents unavailable"))
        values = request.query_params.getlist("ticket")
        if set(request.query_params) != {"ticket"} or len(values) != 1 or \
                not tickets.valid(values[0], request.scope["path"]):
            return plain(*unauthorized)
        # A8 (review): full is checked BEFORE the ticket is redeemed, so a busy answer leaves the ticket usable for a retry
        if hub.closed or open_streams[0] >= AGENTS_MAX_STREAMS:
            return plain(*_agents_error(503, "busy", "busy"))
        if not tickets.redeem(values[0], request.scope["path"]):
            return plain(*unauthorized)
        open_streams[0] += 1
        return StreamSlot(notices(), media_type="text/event-stream",
                          headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    # --- A7: the autostart switch (docs/briefs/s3-a7-autostart.md, report: who runs the switch) ----------------------------
    # server.py runs it (not the collector, which may not be running when the switch is turned on). Signed like the wipe;
    # the body is one action word, never a command: the task always runs THIS checkout's collector with the base pythonw,
    # computed by core/agents/autostart.py. The collector's health and its signed /shutdown go through the same client as
    # the wipe (live["collector"]).
    if autostart is not None:
        if autostart.health is None:
            autostart.health = lambda: live["collector"].health() if live["collector"] is not None else None
        if autostart.shutdown is None:
            autostart.shutdown = lambda: (agents_autostart.shutdown_collector(live["collector"])
                                          if live["collector"] is not None else None)
    autostart_errors = {
        agents_autostart.ACCESS_DENIED: (502, "Windows refused the change (access denied). Nothing was changed.",
                                         "autostart denied"),
        agents_autostart.NOT_OURS: (409, "A task with this name was not made by the dashboard. Nothing was changed.",
                                    "autostart not ours"),
        "autostart off": (409, "Turn the switch on first.", "autostart off"),
        "autostart stale": (409, "The registered command is out of date. Repair it first.", "autostart stale"),
        "registered task does not match": (502, "The new task did not read back as expected and was removed again.",
                                           "autostart mismatch"),
        agents_autostart.REFUSED_IN_TESTS: (503, "The autostart switch is not available here.", "autostart unavailable"),
    }

    @app.get("/api/agents/autostart", include_in_schema=False)
    async def agents_autostart_status(request: Request):
        header, _, refusal = await check(request)
        if refusal is not None:
            return refusal
        if autostart is None:
            return signed(header, *_agents_error(503, "The autostart switch is not available here.",
                                                 "autostart unavailable"))
        status = await run_in_threadpool(autostart.status)
        return signed(header, 200, {"ok": True, **status.as_json()})

    @app.post("/api/agents/autostart", include_in_schema=False)
    async def agents_autostart_change(request: Request):
        header, body, refusal = await check(request)
        if refusal is not None:
            return refusal
        value = json_object(body)
        action = value.get("action") if value is not None and set(value) - {"hello"} == {"action"} else None
        if action not in ("enable", "disable", "repair", "start") or (action != "disable" and "hello" in value):
            return signed(header, *_agents_error(400, "invalid request", "invalid body"))
        if autostart is None:
            return signed(header, *_agents_error(503, "The autostart switch is not available here.",
                                                 "autostart unavailable"))
        if action == "disable":  # 5.2 AS: turning it OFF needs Hello (on, repair and start stay app-key only)
            proof, refused = gate_proof(value)
            if refused is not None:
                return signed(header, *refused)
            collector = live["collector"]  # the collector checks the proof: down, nothing is turned off
            if collector is None or not hasattr(collector, "hello_check"):
                return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
            answer = await run_in_threadpool(collector.hello_check, "autostart_off", proof)
            if answer.state == "down":
                return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
            if (refused := gate_refused(answer)) is not None:
                return signed(header, *refused)
            if answer.state != "ok" or answer.body.get("ok") is not True or answer.body.get("action") != "autostart_off":
                return signed(header, *_agents_error(502, "the collector's answer could not be verified",
                                                     "collector unverified"))
        outcome = await run_in_threadpool(getattr(autostart, action))
        if not outcome.ok:
            status, message, error = autostart_errors.get(
                outcome.error, (502, "The Task Scheduler could not be reached. Nothing was changed.", "autostart failed"))
            code, body = _agents_error(status, message, error)
            if outcome.changed:  # e.g. disable stopped the collector, then the delete failed: say what did happen
                body["detail"]["message"] = "Part of the change was made; check the status."
                body["detail"]["changed"] = True
            return signed(header, code, body)
        logger.info("agents autostart %s: %s", action, outcome.note or "done")  # fixed labels only
        return signed(header, 200, {"ok": True, "action": action, "changed": outcome.changed, "note": outcome.note,
                                    "status": outcome.status.as_json() if outcome.status is not None else None})

    # --- B7: the launcher (docs/briefs/s4-b7-launcher.md). server.py forwards; the collector's launcher checks every value
    # and is the only code that starts or stops a run. A commit carries B1's Hello proof, verified in the collector. -----
    view.load_launch_settings = config.load_launch_settings if config is not None else None

    def launches_answer(level: str) -> dict:
        collector = live["collector"]
        answer = collector.launches() if collector is not None and hasattr(collector, "launches") else None
        return agents_api.launches(view, level, answer)

    read_route("/api/agents/launches", launches_answer)

    async def launch_forward(checked: tuple, action: str) -> Response:
        header, body, refusal = checked
        if refusal is not None:
            return refusal
        payload = agents_api.launch_request(action, json_object(body))
        if payload is None:
            return signed(header, *_agents_error(400, "invalid request", "invalid body"))
        collector = live["collector"]
        if collector is None or not hasattr(collector, "launch"):
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        answer = await run_in_threadpool(collector.launch, action, payload)
        status, reply = agents_api.launch_reply(answer, action)
        if status == 200:
            if action not in ("options", "settings_prepare"):  # B8a: a read and a prepare change nothing on the board
                await refresh_after_change("launch")
            logger.info("agents launch %s", action)  # the action word only
        return signed(header, status, reply)

    @app.post("/api/agents/launch/prepare", include_in_schema=False)
    async def agents_launch_prepare(request: Request):
        return await launch_forward(await check(request), "prepare")

    @app.post("/api/agents/launch/commit", include_in_schema=False)
    async def agents_launch_commit(request: Request):
        return await launch_forward(await check(request), "commit")

    @app.post("/api/agents/launch/stop", include_in_schema=False)
    async def agents_launch_stop(request: Request):
        return await launch_forward(await check(request), "stop")

    @app.post("/api/agents/launch/settings", include_in_schema=False)
    async def agents_launch_settings(request: Request):
        return await launch_forward(await check(request), "settings")

    # --- B8a: pipelines (docs/briefs/s4-b8-templates.md): the dialog's options, and a Hello-approved settings change
    @app.post("/api/agents/launch/options", include_in_schema=False)
    async def agents_launch_options(request: Request):
        return await launch_forward(await check(request), "options")

    @app.post("/api/agents/launch/settings/prepare", include_in_schema=False)
    async def agents_launch_settings_prepare(request: Request):
        return await launch_forward(await check(request), "settings_prepare")

    @app.post("/api/agents/launch/settings/commit", include_in_schema=False)
    async def agents_launch_settings_commit(request: Request):
        return await launch_forward(await check(request), "settings_commit")

    # --- B8c: launch requests (docs/briefs/s4-b8c-requests.md): dismiss one open request, or all of them
    @app.post("/api/agents/launch/requests/dismiss", include_in_schema=False)
    async def agents_launch_requests_dismiss(request: Request):
        return await launch_forward(await check(request), "requests_dismiss")

    # --- C5b: the improvement loops (docs/briefs/s5-c5b-report.md "API"): signed like every agents route; server.py only
    # forwards (the collector's loop wiring checks every value and starts, decides and stops)
    async def loop_forward(header: str, action: str, body) -> Response:
        payload = agents_api.loop_request(action, body)
        if payload is None:
            return signed(header, *_agents_error(400, "invalid request", "invalid body"))
        collector = live["collector"]
        if collector is None or not hasattr(collector, "loop"):
            return signed(header, *_agents_error(503, "the collector is not running", "collector down"))
        answer = await run_in_threadpool(collector.loop, action, payload)
        status, reply = agents_api.loop_reply(answer, action)
        if status == 200 and action in ("commit", "card_commit", "stop", "promote_commit", "shadow_stop", "ab_commit",
                                        "ab_stop"):
            await refresh_after_change("launch")
            logger.info("agents loop %s", action)  # the action word only
        return signed(header, status, reply)

    @app.get("/api/agents/loops", include_in_schema=False)
    async def agents_loops(request: Request):
        header, _, refusal = await check(request)
        if refusal is not None:
            return refusal
        return await loop_forward(header, "list", {"privacy": level_of(request)})

    @app.get("/api/agents/loops/{run_id}", include_in_schema=False)
    async def agents_loop_detail(request: Request, run_id: str):
        header, _, refusal = await check(request)
        if refusal is not None:
            return refusal
        return await loop_forward(header, "detail", {"run_id": run_id, "privacy": level_of(request)})

    def loop_post(path: str, action: str):
        async def route(request: Request):
            header, body, refusal = await check(request)
            if refusal is not None:
                return refusal
            return await loop_forward(header, action, json_object(body))

        app.add_api_route(path, route, methods=["POST"], include_in_schema=False)

    for _path, _action in (("options", "options"), ("pin", "pin"), ("prepare", "prepare"), ("commit", "commit"),
                           ("card/prepare", "card_prepare"), ("card/commit", "card_commit"), ("stop", "stop"),
                           ("lineage", "lineage"), ("timeline", "timeline"),  # 5.2 D1: the two read routes
                           # 5.2 D3: the promotion moves (each its own Hello purpose) and ending a shadow early
                           ("promote/prepare", "promote_prepare"), ("promote/commit", "promote_commit"),
                           ("shadow/stop", "shadow_stop"),
                           ("next-action", "next_action"),  # 5.2 D4: what the user did next (a fixed word, no Hello)
                           # 5.2 D5: an A/B of two versions (Hello, its own purpose) and ending one early
                           ("ab/prepare", "ab_prepare"), ("ab/commit", "ab_commit"), ("ab/stop", "ab_stop")):
        loop_post(f"/api/agents/loops/{_path}", _action)


def create_app(
    *,
    weather_fetcher: Callable[..., dict] = _weather_from_settings,  # a fetcher with one positional parameter gets the widget's
    finance_fetcher: Callable[..., dict] = _finance_from_settings,  # settings; a zero-argument one (the tests' fakes) none
    hn_fetcher: Callable[[], dict] = get_hn,
    news_fetcher: Callable[[], dict] = get_news,
    system_fetcher: Callable[[], dict] | None = None,  # None: a SystemSampler().sample
    refresh_interval_s: float = 60.0,
    hn_interval_s: float = 60.0,
    news_interval_s: float = 900.0,
    system_interval_s: float = 1.0,
    fetch_timeout_s: float = 30.0,
    start_refresher: bool = True,
    clock: Callable[[], datetime] = utc_now,
    deadlines_path: Path = ROOT / "deadlines.txt",
    archive_path: Path = ROOT / "deadlines_archive.txt",
    pipeline_log_path: Path = PIPELINE_LOG_PATH,  # read-only; never taken from a request
    local_clock: Callable[[], datetime] = local_now,
    prune_enabled: bool | None = None,
    allowed_hosts=LOOPBACK_HOSTS,  # production: loopback names only. Tests pass more (e.g. "testserver"); never the default
    stream_heartbeat_s: float = 15.0,
    allowed_origins=DEFAULT_ALLOWED_ORIGINS,  # browser Origins that may call the API (Tauri); a request without Origin always passes
    settings_path: Path | None | object = _DEFAULT,  # the file for the widget settings (default SETTINGS_FILE); None: kept in memory only
    layouts_path: Path | None | object = _DEFAULT,  # the file for the dashboard layouts (default LAYOUTS_FILE); None: kept in memory only
    geocoder: Callable[[str], list[dict]] = geocode_search,
    station_finder: Callable[[float, float], str | None] = find_station,
    ticker_fetcher: Callable[[str], dict] = fetch_ticker,  # one symbol, for GET /api/finance/{symbol} on a symbol the user is considering
    agents: agents_api.AgentsConfig | None = None,  # None: the agents routes answer 503 (only `python server.py` reads the real secret)
    autostart: agents_autostart.Autostart | None = None,  # A7: None: the switch answers 503 (only `python server.py` builds the real one)
    projects_loader: Callable[[], object] | None | object = _DEFAULT,  # P0: default: the agents' launch settings (None without agents)
    projects_verify: Callable[[], bool | None] | None | object = _DEFAULT,  # F1: default: the collector's settings_approved
    git_interval_s: float = git_status.REFRESH_S,  # wi-c: the git source's interval
    gh_runner: Callable[[list, str, dict, float], bytes] | None = None,  # wi-c: None: gh itself (the demo and tests pass a fake)
    git_agents: Callable[[object, Sequence[str]], dict] | None = None,  # wi-c: None: git_status.agents_by_repo on the agents view
) -> FastAPI:
    if prune_enabled is None:  # read once; pruning stays off unless explicitly enabled
        prune_enabled = os.environ.get("DASHBOARD_V2_PRUNE") == "1"
    hub = StreamHub(stream_heartbeat_s)
    cache = Cache(clock, on_change=hub.notify)
    settings_store = SettingsStore(SETTINGS_FILE if settings_path is _DEFAULT else settings_path)  # type: ignore[arg-type]
    union = UnionState()
    stations: dict[str, tuple[float, str | None]] = {}  # place key -> (monotonic time, nearest METAR station or None)
    stations_lock = threading.Lock()

    def lookup_station(place: dict) -> str | None:
        """The METAR station of a place the user chose for a card (the server picks it, never the client). Remembered, a
        miss for STATION_TTL_S; runs on a fetch thread."""
        key = key_of(place)
        with stations_lock:
            hit = stations.get(key)
            if hit is not None and (hit[1] is not None or time.monotonic() - hit[0] < STATION_TTL_S):
                return hit[1]
        try:
            station = station_finder(place["latitude"], place["longitude"])
        except Exception:
            logger.warning("station lookup raised unexpectedly")
            station = None
        with stations_lock:
            stations[key] = (time.monotonic(), station)
            while len(stations) > STATION_CACHE_SIZE:
                stations.pop(next(iter(stations)))
        return station

    def fetch_place(place: dict) -> dict:
        """One place's reading, through the weather fetcher (which gets {"location": place}; a zero-argument fake gets nothing)."""
        located = place if place.get("station") else {**place, "station": lookup_station(place)}
        return weather_fetcher({"location": located}) if _accepts_settings(weather_fetcher) else weather_fetcher()

    busy_places: set[str] = set()

    def fetch_weather() -> dict:
        """Every place of the union (a fetch whose union changed meanwhile is redone, as `_with_settings` does)."""
        for _ in range(WEATHER_REFETCHES):
            revision, value = union.snapshot(UNION_WEATHER)
            result = _fetch_places(fetch_place, value["locations"], WEATHER_PLACES_BUDGET_S, busy_places)
            if union.revision(UNION_WEATHER) == revision:
                return {**result, "capped": value["capped"], "default": value["default"]}
        raise SourceUnavailable("settings changed while fetching")

    def weather_store(cache: Cache, key: str, result: dict, clock: Callable[[], datetime]) -> bool:
        """Only the places the union holds NOW are stored (a fetch that was overtaken by a layouts save must not bring a
        removed place back), with the union's capped list and default."""
        current = union.get(UNION_WEATHER)
        wanted = {key_of(place) for place in current["locations"]}
        kept = {place: outcome for place, outcome in result["locations"].items() if place in wanted}
        if not kept:
            return False
        return _store_weather(cache, key, {"locations": kept, "capped": current["capped"], "default": current["default"]}, clock)

    def finance_store(cache: Cache, key: str, result: dict, clock: Callable[[], datetime]) -> bool:
        current = union.get(UNION_MARKETS)
        return _store_finance(cache, key, result, clock, keep=set(current["symbols"]), capped=current["capped"])
    layout_store = LayoutStore(LAYOUTS_FILE if layouts_path is _DEFAULT else layouts_path)  # type: ignore[arg-type]
    sources = [
        Source(WEATHER, fetch_weather, refresh_interval_s, _weather_body, store=weather_store),
        Source(FINANCE, _with_settings(union, UNION_MARKETS, finance_fetcher, view=lambda value: {"symbols": value["symbols"]}), refresh_interval_s, _finance_body, store=finance_store),
        Source(HN, hn_fetcher, hn_interval_s, _hn_body, store=_store_partial),
        Source(NEWS, news_fetcher, news_interval_s, _news_body, timeout_s=NEWS_TIMEOUT_S),
        Source(SYSTEM, system_fetcher or SystemSampler().sample, system_interval_s, _system_body, timeout_s=SYSTEM_TIMEOUT_S),
    ]
    # --- wi-c: the git and projects source (core/git_status.py): only the projects P0 serves, never a path in the body ---
    count_agents = git_agents or git_status.agents_by_repo
    git_monitor = git_status.GitMonitor(
        lambda: app.state.projects.get(),  # (app and its projects list exist before the refresher's first fetch)
        lambda ids: count_agents(app.state.agents_view if agents is not None else None, ids),
        runner=gh_runner or git_status.run_gh)
    sources.append(Source(GIT, git_monitor.fetch, git_interval_s, _git_body, timeout_s=git_status.SOURCE_TIMEOUT_S))
    # --- end wi-c ---
    hub.bind(cache, sources)
    refresher = Refresher(cache, sources, fetch_timeout_s, clock)

    # --- the union of the cards' settings: what the refresher fetches (core/union.py) ---------------------------------------
    layouts_lock = threading.Lock()
    saved_counter = itertools.count(1)
    saved_at: dict[str, int] = {}  # layout id -> when it was last saved (a counter): the weather cap prefers the recent ones

    def save_layouts(value: dict) -> dict:
        """Saves the document and notes which layouts changed (runs in a worker thread, one at a time)."""
        with layouts_lock:
            before = {layout["id"]: layout for layout in layout_store.get()["layouts"]}
            saved = layout_store.set(value)
            ids = {layout["id"] for layout in saved["layouts"]}
            for layout in saved["layouts"]:
                if before.get(layout["id"]) != layout:
                    saved_at[layout["id"]] = next(saved_counter)
            for gone in set(saved_at) - ids:
                del saved_at[gone]
            return saved

    def recompute(log: bool = True) -> set[str]:
        """Works out the union from the saved layouts and the type-level defaults. Returns the widgets ("markets", "weather")
        whose union changed. Logs counts only."""
        document = layout_store.get()
        with layouts_lock:
            recency = dict(saved_at)
        symbols, capped_symbols = finance_union(document, settings_store.get("markets")["symbols"])
        default_location = settings_store.get("weather")["location"]
        locations, capped_places = weather_union(document, default_location, recency)
        changed = set()
        if union.set(UNION_MARKETS, {"symbols": symbols, "capped": capped_symbols}):
            changed.add(UNION_MARKETS)
        if union.set(UNION_WEATHER, {"locations": locations, "capped": capped_places, "default": default_key_of(locations, default_location)}):
            changed.add(UNION_WEATHER)
        if changed and log:
            logger.info("fetch union: %d symbols (%d capped), %d places (%d capped)", len(symbols), len(capped_symbols), len(locations), len(capped_places))
        return changed

    recompute(log=False)  # from the files, before anything is fetched

    def finance_missing() -> bool:
        entry = cache.get(FINANCE)
        wanted = union.get(UNION_MARKETS)["symbols"]
        if entry is None or entry.data is None:
            return bool(wanted)
        return any(symbol not in entry.data["tickers"] and symbol not in entry.data["unavailable"] for symbol in wanted)

    def weather_missing() -> bool:
        wanted = [key_of(place) for place in union.get(UNION_WEATHER)["locations"]]
        return any(cache.get(_place_key(key)) is None for key in wanted)

    catching_up: set[str] = set()
    last_catch_up: dict[str, float] = {}  # source key -> monotonic time its last catch-up refresh ended
    background: set[asyncio.Task] = set()

    async def catch_up(key: str, missing: Callable[[], bool], chain: int = 0) -> None:
        """Refreshes `key` until the union is covered (a refresh already in flight may have been fetched for the previous
        union, so look again afterwards), at most CATCH_UP_PASSES times. Each pass waits CATCH_UP_DEBOUNCE_S (a burst of
        saves ends in one fetch) and at least CATCH_UP_MIN_GAP_S after the previous catch-up of this source ended, so the
        fetch volume is bounded however fast the saves come."""
        exhausted = False
        try:
            for attempt in range(CATCH_UP_PASSES):
                exhausted = attempt == CATCH_UP_PASSES - 1
                wait = max(CATCH_UP_DEBOUNCE_S, last_catch_up.get(key, float("-inf")) + CATCH_UP_MIN_GAP_S - time.monotonic())
                await asyncio.sleep(wait)
                if not missing():
                    return
                await refresher.refresh(key)
                last_catch_up[key] = time.monotonic()
            exhausted = exhausted and missing()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("%s catch-up refresh failed", key)
        finally:
            catching_up.discard(key)
            if exhausted and chain < CATCH_UP_FOLLOW_UPS:  # still something missing after every pass (saves kept interrupting)
                kick(key, missing, chain + 1)

    def kick(key: str, missing: Callable[[], bool], chain: int = 0) -> None:
        """Starts a background refresh of `key` when the union needs data it does not have (one at a time per key: the one
        running looks again before it ends, so a burst of saves costs a few fetches, never one per save)."""
        if key in catching_up or not missing():
            return
        catching_up.add(key)
        task = asyncio.ensure_future(catch_up(key, missing, chain))
        background.add(task)
        task.add_done_callback(background.discard)

    def apply_union(changed: set[str]) -> None:
        """After a layouts save: the cached payloads drop what is no longer fetched and list the new `capped`, then whatever is
        missing is fetched in the background. Nothing is invalidated, so cards keep their data meanwhile."""
        if UNION_MARKETS in changed:
            current = union.get(UNION_MARKETS)
            cache.update_data(FINANCE, lambda data: _prune_finance(data, current["symbols"], current["capped"]))
            kick(FINANCE, finance_missing)
        if UNION_WEATHER in changed:
            current = union.get(UNION_WEATHER)
            keys = [key_of(place) for place in current["locations"]]
            _prune_places(cache, keys)
            data, _ = _assemble_weather(cache, keys, current["capped"], current["default"])
            if data is not None:
                cache.update_data(WEATHER, lambda _old: data)
            kick(WEATHER, weather_missing)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        loop = asyncio.get_running_loop()
        hub.attach(loop)
        restore_signals = _close_streams_on_signal(hub, loop)
        if start_refresher:  # not awaited: startup must not wait on the network
            task = asyncio.create_task(refresher.run_forever())
            app.state.refresher_task = task
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for pending in list(background):
                pending.cancel()
            await asyncio.gather(*background, return_exceptions=True)
            await refresher.aclose()
            hub.close()
            await asyncio.to_thread(git_monitor.close)  # wi-c: no git left running in a project folder after shutdown
            restore_signals()

    app = FastAPI(title="Mission Control Dashboard API", lifespan=lifespan)
    # add_middleware puts the LAST one added outermost, so a request meets HostGuard (400), then OriginGuard (403), then CORS.
    # No GZip or other buffering middleware: it would hold back /api/stream events.
    app.add_middleware(
        JsonCORSMiddleware,
        allow_origins=sorted(allowed_origins),
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        # EventSource adds Last-Event-ID on a reconnect (the stream has `id:` lines); X-MC-Auth is the agents routes' signature
        allow_headers=["Content-Type", "Last-Event-ID", AGENTS_AUTH_HEADER],
        expose_headers=[AGENTS_PROOF_HEADER],  # the webview hands the answer's proof to the Rust side to verify
        allow_credentials=False,
        max_age=600,
    )
    app.add_middleware(OriginGuard, allowed=allowed_origins)
    app.add_middleware(HostGuard, allowed=allowed_hosts)

    # One error shape everywhere: {detail: {message, error}}. Our own errors already have it and pass through unchanged
    # (byte-identical); the framework's (404, 405, 422, ...) are converted.
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if exc.status_code < 200 or exc.status_code in (204, 205, 304):  # statuses that carry no body
            return Response(status_code=exc.status_code, headers=exc.headers)
        detail = exc.detail
        if isinstance(detail, dict) and "message" in detail and "error" in detail:
            body = {"detail": detail}
        else:
            code = {404: "not found", 405: "method not allowed"}.get(exc.status_code, f"http {exc.status_code}")
            body = {"detail": {"message": detail if isinstance(detail, str) else "error", "error": code}}
        return JSONResponse(body, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception):
        # An unhandled exception is a 500 in the same shape, with the exception TYPE only: its text can hold a path or
        # a value. (Starlette still re-raises it after this response is sent, so uvicorn logs the traceback once.)
        return JSONResponse({"detail": {"message": "internal error", "error": type(exc).__name__}}, status_code=500)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        # Only the parameter's place and name, never the submitted value (it can be anything a client sent), and
        # only a name that looks like an identifier (a body key would be client text).
        location = exc.errors()[0].get("loc", ()) if exc.errors() else ()
        where = str(location[0]) if location and str(location[0]) in ("query", "path", "header", "cookie", "body") else "request"
        name = str(location[1]) if len(location) > 1 and _IDENTIFIER.match(str(location[1])) else ""
        return JSONResponse({"detail": {"message": "invalid request", "error": f"invalid {where}.{name}" if name else f"invalid {where}"}},
                            status_code=422)
    app.state.cache = cache
    app.state.refresher = refresher
    app.state.refresher_task = None
    app.state.hub = hub
    app.state.settings = settings_store
    app.state.layouts = layout_store
    app.state.union = union
    app.state.started_monotonic = time.monotonic()
    app.state.prune_enabled = prune_enabled
    _add_agents_routes(app, agents, hub, clock, autostart)

    # --- P0: the projects list (core/projects_list.py): the Hello-approved launch repos, ids and names only ----------------
    if projects_loader is _DEFAULT:
        projects_loader = agents.load_launch_settings if agents is not None else None
    if projects_verify is _DEFAULT:  # wi-a F1: the collector's verified settings_approved, asked at most every 30 s
        projects_verify = CollectorApproval(app.state.agents_collector)
    projects = ProjectsCache(projects_loader, verify=projects_verify)  # type: ignore[arg-type]
    app.state.projects = projects  # later widget modules read the paths through this (never served)

    @app.get("/api/projects")
    def get_projects_route():  # plain def: the loader reads a file, so it runs in the thread pool
        return projects_answer(projects.get())

    # --- wi-e (W4): stage progress (core/stage_progress.py): each project's stage and step from its own docs, 60 s cache --
    from core.stage_progress import StageProgressCache  # imported here so this step's lines stay in one block

    stage_progress = StageProgressCache(projects)
    app.state.stage_progress = stage_progress

    @app.get("/api/stage-progress")
    def get_stage_progress_route():  # plain def: it reads files and runs git, so it runs in the thread pool
        return stage_progress.get()

    # --- wi-d: build and test health (core/test_health.py): each project's .mc/test-runs.jsonl, ids and names only ----
    test_health = TestHealth(projects.get, clock=clock)
    app.state.test_health = test_health

    @app.get("/api/test-health")
    def get_test_health_route():  # plain def: it reads files and asks git, so it runs in the thread pool
        return test_health.get()
    # --- wi-c: the git and projects widget (core/git_status.py): the cached body, and a refresh -------------------------
    app.state.git_monitor = git_monitor

    def read_git(request: Request) -> dict:
        entry = request.app.state.cache.get(GIT)
        if entry is None or entry.data is None:
            raise _not_available("git", entry)
        return _git_body(entry)

    @app.get("/api/git")
    async def get_git_route(request: Request):
        return read_git(request)

    @app.post("/api/git/refresh")
    async def refresh_git_route(request: Request):
        """Run a git refresh (the PR list keeps its own 5 min cache), then return the cache state with 200 (see
        refresh_weather_route)."""
        await request.app.state.refresher.refresh(GIT)
        return read_git(request)
    # --- end wi-c ---

    @app.get("/api/health")
    def health(request: Request):  # plain def: Starlette runs it in its thread pool, so the file IO below never blocks the loop
        state = request.app.state
        caches = {}
        for source in sources:
            key = source.key
            entry = state.cache.get(key)
            if entry is None:
                caches[key] = {"has_data": False, "fetched_at": None, "stale": True, "error": "not fetched yet"}
            else:
                caches[key] = {
                    "has_data": entry.data is not None,
                    "fetched_at": to_iso(entry.fetched_at),
                    "stale": entry.stale,
                    "error": entry.error,
                }
        deadlines = {"file_found": False, "prune_enabled": prune_enabled, "error": None}
        try:  # health must never fail because of the deadlines file
            deadlines["file_found"] = read_deadlines(deadlines_path, local_clock())["file_found"]
        except DeadlinesUnreadable as exc:
            deadlines["error"] = str(exc)
        except Exception as exc:  # anything else: report the type, never fail the health check
            logger.exception("health: deadlines check failed")
            deadlines["error"] = type(exc).__name__
        return {
            "status": "ok",
            "uptime_s": time.monotonic() - state.started_monotonic,
            "caches": caches,
            "deadlines": deadlines,
            "stream": {"subscribers": state.hub.subscribers},
        }

    def read_weather(request: Request) -> dict:
        entry = request.app.state.cache.get(WEATHER)
        if entry is None or entry.data is None:
            raise _not_available("weather", entry)
        return _weather_body(entry)

    def read_finance(request: Request) -> dict:
        entry = request.app.state.cache.get(FINANCE)
        if entry is None or entry.data is None:
            raise _not_available("finance", entry)
        return _finance_body(entry)

    @app.get("/api/weather")
    async def get_weather_route(request: Request):
        return read_weather(request)

    @app.post("/api/weather/refresh")
    async def refresh_weather_route(request: Request):
        """Run a refresh, then return the cache state with 200.

        The status is 200 even if the refresh failed; `stale` / `error` in the body say how it
        went. 503 only when there is still no data at all.
        """
        await request.app.state.refresher.refresh_weather()
        return read_weather(request)

    @app.get("/api/finance")
    async def get_finance_route(request: Request):
        return read_finance(request)

    @app.post("/api/finance/refresh")
    async def refresh_finance_route(request: Request):
        """Run a refresh, then return the cache state with 200 (see refresh_weather_route)."""
        await request.app.state.refresher.refresh_finance()
        return read_finance(request)

    def read_hn(request: Request) -> dict:
        entry = request.app.state.cache.get(HN)
        if entry is None or entry.data is None:
            raise _not_available("hacker news", entry)
        return _hn_body(entry)

    def read_news(request: Request) -> dict:
        entry = request.app.state.cache.get(NEWS)
        if entry is None or entry.data is None:
            raise _not_available("news", entry)
        return _news_body(entry)

    @app.get("/api/hn")
    async def get_hn_route(request: Request):
        return read_hn(request)

    @app.post("/api/hn/refresh")
    async def refresh_hn_route(request: Request):
        """Run a refresh, then return the cache state with 200 (see refresh_weather_route)."""
        await request.app.state.refresher.refresh(HN)
        return read_hn(request)

    @app.get("/api/news")
    async def get_news_route(request: Request):
        return read_news(request)

    @app.post("/api/news/refresh")
    async def refresh_news_route(request: Request):
        """Run a refresh, then return the cache state with 200 (see refresh_weather_route)."""
        await request.app.state.refresher.refresh(NEWS)
        return read_news(request)

    @app.get("/api/system")
    async def get_system_route(request: Request):
        """The latest sample (no refresh route: the source re-samples every second)."""
        entry = request.app.state.cache.get(SYSTEM)
        if entry is None or entry.data is None:
            raise _not_available("system stats", entry)
        return _system_body(entry)

    lookups: dict[str, tuple[float, dict | None]] = {}  # symbol -> (monotonic time, payload or None for "not found")
    lookups_lock = threading.Lock()

    def lookup_symbol(symbol: str) -> dict | None:
        """One symbol that is not in the settings, fetched live (runs in the thread pool). Remembered briefly, a miss too,
        so typing the same thing again does not call Yahoo again."""
        with lookups_lock:
            hit = lookups.get(symbol)
            if hit is not None and time.monotonic() - hit[0] < LOOKUP_TTL_S:
                return hit[1]
        try:
            payload = {**ticker_fetcher(symbol), "stale": False, "fetched_at": to_iso(clock()), "error": None}
        except (TickerUnavailable, ValueError):
            payload = None
        except Exception:
            logger.exception("symbol lookup failed unexpectedly")
            payload = None
        with lookups_lock:
            lookups[symbol] = (time.monotonic(), payload)
            while len(lookups) > LOOKUP_SIZE:
                lookups.pop(next(iter(lookups)))
        return payload

    @app.get("/api/finance/{symbol}")
    async def get_ticker_route(symbol: str, request: Request):
        """One symbol. A symbol in the Markets settings comes from the cache; any other valid symbol is looked up live
        (this is how the settings dialog checks a symbol before it is added); anything else is a 404."""
        wanted = symbol.upper()
        if not is_valid_symbol(wanted):
            raise HTTPException(status_code=404, detail={"message": "unknown symbol", "error": None})
        if wanted not in union.get(UNION_MARKETS)["symbols"]:
            found = await asyncio.to_thread(lookup_symbol, wanted)
            if found is None:
                raise HTTPException(status_code=404, detail={"message": f"unknown symbol: {wanted}", "error": None})
            return found
        entry = request.app.state.cache.get(FINANCE)
        ticker = entry.data["tickers"].get(wanted) if entry is not None and entry.data is not None else None
        if ticker is None:
            if entry is None or entry.data is None:
                raise _not_available("finance", entry)
            reason = entry.data["unavailable"].get(wanted)
            raise HTTPException(status_code=503, detail={"message": f"{wanted} not available yet", "error": reason})
        return ticker

    @app.get("/api/stream")
    async def stream(request: Request):
        """Server-Sent Events: the current state of every cached key, then one event per cache write.
        Deadlines are not streamed: they are read from the file on each request, so the client polls them."""
        if request.app.state.hub.closed:  # after shutdown began: not an empty 200 the client would take as "no events"
            raise HTTPException(status_code=503, detail={"message": "stream closed", "error": None})
        return StreamingResponse(
            request.app.state.hub.events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/api/pipeline-log")
    def get_pipeline_log(limit: int = 100):  # plain def: the file read runs in Starlette's thread pool, not on the loop
        """The last `limit` (clamped to 1-500) entries of the telemetry log, oldest first. Always 200: a missing or
        unreadable file is a normal state, described in the body. Not cached, not streamed."""
        return read_log(pipeline_log_path, limit)

    # Deadline routes are plain `def`: Starlette runs them in its thread pool, so file IO never blocks
    # the event loop. They own no threads or tasks, so lifespan shutdown needs nothing for them.
    def unreadable(exc: DeadlinesUnreadable) -> HTTPException:
        return HTTPException(status_code=503, detail={"message": "deadlines unreadable", "error": str(exc)})

    @app.get("/api/deadlines")
    def get_deadlines():
        now = local_clock()
        if prune_enabled:
            try:
                result = prune_expired(deadlines_path, archive_path, now)
                logger.log(logging.INFO if result.get("pruned") or result.get("aborted") else logging.DEBUG, "deadlines prune: %s", result)
            except Exception:  # pruning must never fail the request
                logger.exception("deadlines prune failed")
        try:
            result = read_deadlines(deadlines_path, now)
        except DeadlinesUnreadable as exc:
            raise unreadable(exc) from exc
        return {**result, "generated_at": now.astimezone().isoformat()}

    def require_origin(request: Request) -> None:
        """The file-changing routes below: an Origin header is REQUIRED and must be an allowed one. OriginGuard lets a
        request without Origin through (curl, tests); a route that writes a file must not. Not echoed: the value is the
        caller's."""
        values = request.headers.getlist("origin")
        if not values:
            raise HTTPException(status_code=403, detail={"message": "origin required", "error": "no origin"})
        if len(values) != 1 or values[0] not in allowed_origins:
            raise HTTPException(status_code=403, detail={"message": "origin not allowed", "error": "bad origin"})

    def mark_task(task_id: str, completed: bool):
        now = local_clock()
        try:
            changed = set_task_completed(deadlines_path, task_id, completed, now)
            result = read_deadlines(deadlines_path, now)
        except TaskNotFound as exc:
            raise HTTPException(status_code=404, detail={"message": "unknown task", "error": None}) from exc
        except TaskNotMarkable as exc:
            raise HTTPException(status_code=409, detail={"message": "task has its own status text", "error": "status column in use"}) from exc
        except DeadlinesBusy as exc:
            raise HTTPException(status_code=409, detail={"message": "deadlines file busy", "error": "file changed"}) from exc
        except DeadlinesUnwritable as exc:
            raise HTTPException(status_code=503, detail={"message": "deadlines not writable", "error": str(exc)}) from exc
        except DeadlinesUnreadable as exc:
            raise unreadable(exc) from exc
        logger.info("deadlines: a task marked %s (%s)", "complete" if completed else "not complete", "written" if changed else "no change")
        return {**result, "generated_at": now.astimezone().isoformat()}

    @app.post("/api/deadlines/{task_id}/complete", dependencies=[Depends(require_origin)])
    def complete_deadline(task_id: str):
        """Mark a task COMPLETED in deadlines.txt (the 5th column). Answers with the same body as GET /api/deadlines. An
        Origin header is required; 404 for an unknown id; already complete is a 200 with nothing written."""
        return mark_task(task_id, True)

    @app.post("/api/deadlines/{task_id}/uncomplete", dependencies=[Depends(require_origin)])
    def uncomplete_deadline(task_id: str):
        """Take the completed flag off a task (undo). Same rules as the route above; a task that is not complete is a 200
        with nothing written."""
        return mark_task(task_id, False)

    async def task_fields(request: Request):
        """The JSON body of an add or edit: at most DEADLINES_MAX_BODY bytes, `application/json`, an object. 422
        "invalid task" naming only "body" or "too large" otherwise; the fields themselves are checked by core.deadlines."""
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > DEADLINES_MAX_BODY:  # refused before the body is read into memory
            raise HTTPException(status_code=422, detail={"message": "invalid task", "error": "too large"})
        raw = b""
        async for piece in request.stream():  # a chunked body declares no length: stop reading once it is too big
            raw += piece
            if len(raw) > DEADLINES_MAX_BODY:
                raise HTTPException(status_code=422, detail={"message": "invalid task", "error": "too large"})
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            raise HTTPException(status_code=422, detail={"message": "invalid task", "error": "invalid body"})
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError) as exc:  # not JSON (nor valid UTF-8)
            raise HTTPException(status_code=422, detail={"message": "invalid task", "error": "invalid body"}) from exc
        return value

    def change_error(exc: Exception) -> HTTPException:
        """The answer to a failed add, edit or remove: the same codes and words as marking a task, plus 422 for a refused
        field (named, never its value)."""
        if isinstance(exc, TaskNotFound):
            return HTTPException(404, {"message": "unknown task", "error": None})
        if isinstance(exc, InvalidTask):
            return HTTPException(422, {"message": "invalid task", "error": str(exc)})
        if isinstance(exc, DeadlinesBusy):
            return HTTPException(409, {"message": "deadlines file busy", "error": "file changed"})
        if isinstance(exc, TaskNotEditable):  # the line is not UTF-8: editing it would rewrite its name
            return HTTPException(409, {"message": "task line is not UTF-8", "error": "encoding"})
        if isinstance(exc, DeadlinesUnwritable):
            return HTTPException(503, {"message": "deadlines not writable", "error": str(exc)})
        return unreadable(exc)

    def change_task(what: str, change) -> dict:
        """Run one add, edit or remove (`change(now)` returns the task's id, or None), then answer with the GET body,
        plus `id` when there is one. Logs only that a task was changed: never a name, an alias, a date or an id."""
        now = local_clock()
        try:
            new_id = change(now)
            result = read_deadlines(deadlines_path, now)
        except (TaskNotFound, TaskNotEditable, InvalidTask, DeadlinesBusy, DeadlinesUnwritable, DeadlinesUnreadable) as exc:
            raise change_error(exc) from exc
        logger.info("deadlines: a task %s", what)
        body = {**result, "generated_at": datetime.astimezone(now).isoformat()}  # as GET /api/deadlines gives it
        return body if new_id is None else {**body, "id": new_id}

    @app.post("/api/deadlines", status_code=201, dependencies=[Depends(require_origin)])
    async def add_deadline(request: Request):
        """Add a task: a JSON body {name, alias, start, deadline} (dates as `YYYY-MM-DDTHH:MM`, local time). Answers 201
        with the GET /api/deadlines body plus the new task's `id`. An Origin header is required; 422 "invalid task" names
        the refused field, never its value; 409 busy, 503 not writable (also when the backup cannot be made)."""
        fields = await task_fields(request)
        return await asyncio.to_thread(change_task, "added", lambda now: add_task(deadlines_path, fields, now))

    @app.put("/api/deadlines/{task_id}", dependencies=[Depends(require_origin)])
    async def edit_deadline(task_id: str, request: Request):
        """Replace a task's name, alias, start and deadline (its status column is kept). Same body and rules as the add;
        answers 200 with the GET body plus the task's new `id` (it changes with the fields); 404 for an unknown id."""
        fields = await task_fields(request)
        return await asyncio.to_thread(change_task, "edited", lambda now: edit_task(deadlines_path, task_id, fields, now))

    @app.delete("/api/deadlines/{task_id}", dependencies=[Depends(require_origin)])
    def remove_deadline(task_id: str):
        """Remove a task's line from deadlines.txt (not archived; deadlines.txt.bak is the safety net). Answers 200 with the
        GET body; 404 for an unknown id."""
        return change_task("removed", lambda now: remove_task(deadlines_path, task_id, now))

    @app.get("/api/layouts")
    def get_layouts():
        """The saved dashboard layouts: {version: 2, active, layouts: [...]}; the empty document when nothing is saved."""
        return layout_store.get()

    @app.put("/api/layouts", dependencies=[Depends(require_origin)])
    async def put_layouts(request: Request):
        """Replace the whole layouts document. An Origin header is required. Answers with what was saved. 422 for a body
        that is not valid or is over 256 KB (the error names a field, never a value; nothing changes, in memory or in the
        file), 503 when the file cannot be written."""
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_LAYOUTS_BODY:  # refused before the body is read into memory
            raise HTTPException(status_code=422, detail={"message": "invalid layouts", "error": "too large"})
        raw = await request.body()
        if len(raw) > MAX_LAYOUTS_BODY:
            raise HTTPException(status_code=422, detail={"message": "invalid layouts", "error": "too large"})
        try:
            value = validate_layouts(parse_layouts(raw))
        except ValidationError as exc:
            name = ".".join(part for part in layouts_error_field(exc).split(".") if _IDENTIFIER.match(part)) or "body"
            raise HTTPException(status_code=422, detail={"message": "invalid layouts", "error": f"invalid {name}"}) from exc
        except LayoutsTooLarge as exc:
            raise HTTPException(status_code=422, detail={"message": "invalid layouts", "error": "too large"}) from exc
        except (ValueError, RecursionError) as exc:  # not JSON (nor valid UTF-8), or nested too deeply
            raise HTTPException(status_code=422, detail={"message": "invalid layouts", "error": "invalid body"}) from exc
        try:
            saved = await asyncio.to_thread(save_layouts, value)
        except LayoutsUnwritable as exc:
            raise HTTPException(status_code=503, detail={"message": "layouts not writable", "error": str(exc)}) from exc
        apply_union(recompute())
        logger.info("layouts saved")
        return saved

    @app.get("/api/widget-settings")
    def get_widget_settings():
        """Every widget's settings and its defaults: {settings: {id: value}, defaults: {id: value}}."""
        return {"settings": settings_store.get_all(), "defaults": settings_defaults()}

    async def station_for(location: dict) -> str | None:
        """The METAR station for a weather location: the current one when the place did not change, else the nearest
        within 30 km (None when there is none or the lookup failed: Open-Meteo only). Whatever the client sent is ignored."""
        current = settings_store.get("weather")["location"]
        if (location["latitude"], location["longitude"]) == (current["latitude"], current["longitude"]):
            return current["station"]
        try:
            return await asyncio.to_thread(station_finder, location["latitude"], location["longitude"])
        except Exception:
            logger.warning("station lookup raised unexpectedly")
            return None

    @app.put("/api/widget-settings/{widget}", dependencies=[Depends(require_origin)])
    async def put_widget_settings(widget: str, request: Request):
        """Validate and save one widget's settings, then invalidate and refresh the source they change (the answer waits
        a few seconds for that, so the card is usually updated when the PUT returns). Answers with the saved value. An
        Origin header is required. 404 for a widget without settings, 422 for a body that is not valid (nothing changes,
        in memory or in the file), 503 when the file cannot be written."""
        if widget not in WIDGET_SOURCES:
            raise HTTPException(status_code=404, detail={"message": "unknown widget", "error": None})
        raw = await request.body()
        if len(raw) > MAX_SETTINGS_BODY:
            raise HTTPException(status_code=422, detail={"message": "invalid settings", "error": "too large"})
        try:
            value = validate_settings(widget, json.loads(raw))
        except ValidationError as exc:
            name = ".".join(part for part in error_field(exc).split(".") if _IDENTIFIER.match(part)) or "body"
            raise HTTPException(status_code=422, detail={"message": "invalid settings", "error": f"invalid {name}"}) from exc
        except ValueError as exc:  # not JSON (nor valid UTF-8)
            raise HTTPException(status_code=422, detail={"message": "invalid settings", "error": "invalid body"}) from exc
        if widget == "weather":
            value["location"]["station"] = await station_for(value["location"])
        try:
            saved = await asyncio.to_thread(settings_store.set, widget, value)
        except SettingsUnwritable as exc:
            raise HTTPException(status_code=503, detail={"message": "settings not writable", "error": str(exc)}) from exc
        source = WIDGET_SOURCES[widget]
        recompute()  # the default is part of the union
        request.app.state.cache.invalidate(source, "settings changed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(request.app.state.refresher.refresh(source), SETTINGS_REFRESH_WAIT_S)
        logger.info("widget settings saved: %s", widget)
        return saved

    @app.get("/api/geocode")
    async def geocode(q: str = ""):
        """Places matching a search ([{name, admin1, country, latitude, longitude}], at most 8). q needs 2 to 100 characters.
        503 when the geocoding service is down. The query is never logged."""
        if normalize_query(q) is None:
            raise HTTPException(status_code=422, detail={"message": "invalid request", "error": "invalid query.q"})
        try:
            return await asyncio.to_thread(geocoder, q)
        except GeocodeUnavailable as exc:
            raise HTTPException(status_code=503, detail={"message": "geocoding not available", "error": str(exc)}) from exc

    @app.get("/api/deadlines/archive")
    def get_deadlines_archive():
        try:
            return read_archive(archive_path)
        except DeadlinesUnreadable as exc:
            raise unreadable(exc) from exc

    return app


def log_config() -> dict:
    """uvicorn's own logging plus a handler for the app's loggers (server, core.*): time, level, logger name.
    Without it, INFO from the app is dropped and a WARNING prints bare."""
    from copy import deepcopy

    from uvicorn.config import LOGGING_CONFIG

    config = deepcopy(LOGGING_CONFIG)
    config["formatters"]["app"] = {"format": "%(asctime)s %(levelname)-8s %(name)s: %(message)s"}
    config["handlers"]["app"] = {"class": "logging.StreamHandler", "formatter": "app", "stream": "ext://sys.stderr"}
    config["filters"] = {"redact_geocode": {"()": "core.geocode.RedactAccessLog"}}  # the access log must not hold a typed place name
    config["handlers"]["access"]["filters"] = ["redact_geocode"]
    for name in ("server", "core", "__main__"):  # "__main__": the module's own logger under `python server.py`
        config["loggers"][name] = {"handlers": ["app"], "level": "INFO", "propagate": False}
    return config


def port_from_env(default: int = DEFAULT_PORT) -> int:
    """DASHBOARD_PORT (an integer from 1 to 65535), default 8000 (`default`: tools/demo_server.py uses 8100). An invalid
    value exits with a clear message and no traceback. (The host is not configurable.)"""
    raw = os.environ.get("DASHBOARD_PORT")
    if raw is None:
        return default
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 5 and 1 <= int(raw) <= 65535):  # (len: int() of 5000 digits raises)
        sys.exit("invalid DASHBOARD_PORT: it must be an integer from 1 to 65535")
    return int(raw)


def dev_origins_from_env() -> frozenset[str]:
    """DASHBOARD_DEV_ORIGINS: a comma-separated list of dev-server origins (the Vite dev server) to add to the allowed
    Origins. Each entry (spaces around it are ignored) must be exactly `http://localhost:<port>` or
    `http://127.0.0.1:<port>`, port 1-65535; anything else (including an empty entry, `*`, https, a path, another host)
    exits with a clear message and no traceback, and the bad value is not echoed. Unset or empty: no dev origins."""
    raw = os.environ.get("DASHBOARD_DEV_ORIGINS")
    if raw is None or raw.strip() == "":
        return frozenset()
    origins = set()
    for entry in raw.split(","):
        entry = entry.strip()
        match = _DEV_ORIGIN.fullmatch(entry)
        if match is None or not 1 <= int(match.group(1)) <= 65535:
            sys.exit("invalid DASHBOARD_DEV_ORIGINS: each entry must be http://localhost:<port> or http://127.0.0.1:<port> (port 1-65535)")
        origins.add(entry)
    return frozenset(origins)


# Only `python server.py` adds the dev origins; importing the module (tests, `uvicorn server:app`) never reads the environment here.
app = create_app(
    allowed_origins=DEFAULT_ALLOWED_ORIGINS | dev_origins_from_env() if __name__ == "__main__" else DEFAULT_ALLOWED_ORIGINS,
    settings_path=Path(os.environ["DASHBOARD_SETTINGS_PATH"]) if os.environ.get("DASHBOARD_SETTINGS_PATH") else ROOT / "dashboard-settings.json",
    layouts_path=Path(os.environ["DASHBOARD_LAYOUTS_PATH"]) if os.environ.get("DASHBOARD_LAYOUTS_PATH") else ROOT / "dashboard-layouts.json",
    # the app secret and the agents store are read at start by `python server.py` only (importing never reads them)
    agents=agents_api.config_from_environment() if __name__ == "__main__" else None,
    # A7: the real Task Scheduler switch for THIS checkout (its runner refuses under pytest without an explicit opt-in)
    autostart=agents_autostart.Autostart(ROOT) if __name__ == "__main__" else None,
)

# A named logger under "server" (configured by log_config()) whatever the module is called (`__main__` or `server`).
stdin_logger = logging.getLogger("server.stdin")


def watch_stdin(uvicorn_server, on_eof: Callable[[], None] | None = None, fd: int | None = None) -> threading.Thread:
    """Start a daemon thread that reads the process's stdin until EOF, ignoring what it reads, then asks `uvicorn_server`
    to exit (should_exit: the same path as Ctrl+C, so the lifespan and the graceful-shutdown backstop run). The Tauri
    sidecar cannot send a signal on Windows (kill() is TerminateProcess, which skips the lifespan); closing the child's
    stdin is a clean signal that also fires when the parent crashes. Fail closed: if stdin is missing, closed or not
    readable the server shuts down at once, so a sidecar whose pipe is gone does not live on.

    Reads with os.read on the descriptor, not sys.stdin.buffer: a daemon thread blocked inside a BufferedReader holds its
    lock, and Python aborts at interpreter exit when it cannot take it (the Ctrl+C path). Fixed 64 KiB reads, nothing kept.
    """

    def run() -> None:
        try:
            descriptor = sys.stdin.fileno() if fd is None else fd
            while os.read(descriptor, 65536):
                pass
        except (OSError, ValueError, AttributeError):  # EOF as an error (broken pipe), a closed or missing stdin
            pass
        stdin_logger.info("stdin closed: shutting down")
        uvicorn_server.should_exit = True
        if on_eof is not None:
            on_eof()

    thread = threading.Thread(target=run, name="stdin-watch", daemon=True)
    thread.start()
    return thread


def serve(application: FastAPI, port: int, *, exit_on_stdin_eof: bool = False) -> None:
    """Run `application` on the loopback host until it is stopped (also used by tools/demo_server.py). uvicorn waits for
    open connections before it runs lifespan shutdown, and a client that stays connected but stops reading never lets its
    connection finish (transport.close() waits to flush bytes it will not read). The graceful-shutdown timeout makes
    uvicorn stop waiting after GRACEFUL_SHUTDOWN_S, so the exit is bounded; a bare `uvicorn server:app` has no such limit.
    The app OBJECT is passed, never the string "server:app": the string makes uvicorn import the module a second time
    (this file is `__main__` under `python server.py`), which builds a second app with its own sampler and refresher."""
    import uvicorn

    if not exit_on_stdin_eof:
        uvicorn.run(application, host=HOST, port=port, timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S, log_config=log_config())
        return
    config = uvicorn.Config(application, host=HOST, port=port, timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S, log_config=log_config())
    uvicorn_server = uvicorn.Server(config)
    watch_stdin(uvicorn_server, on_eof=application.state.hub.close_threadsafe)  # ends open streams first, like Ctrl+C does
    uvicorn_server.run()


def parse_args(argv: Sequence[str]):
    parser = argparse.ArgumentParser(prog="server.py", description="Mission Control Dashboard API (loopback only; port from DASHBOARD_PORT).")
    parser.add_argument("--exit-on-stdin-eof", action="store_true",
                        help="shut down gracefully when stdin reaches EOF (for a parent process that owns the pipe, e.g. the Tauri sidecar)")
    return parser.parse_args(argv)


if __name__ == "__main__":
    # `python server.py` is the supported launch (and the one the Tauri sidecar uses): see serve().
    arguments = parse_args(sys.argv[1:])
    serve(app, port_from_env(), exit_on_stdin_eof=arguments.exit_on_stdin_eof)
