"""S4 profile: where the agents routes spend their time, measured on a COPY of a store (counts and timings only).

    python tools/agents_profile.py stats --store PATH
    python tools/agents_profile.py load --store PATH [--seconds 60] [--rate 1] [--rewrite-at 0] [--collector-ms 0]
                                        [--cold] [--json OUT] [--keep]
    python tools/agents_profile.py cprofile --store PATH [--top 25]

`stats` opens the store read-only (`mode=ro&immutable=1`: no lock, no -shm, nothing written) and prints its size, event
count, the events per day of the last 14 days and the growth rate. No row content is printed.

`load` and `cprofile` never open the given store for writing: they copy it into a fresh temp folder first (the source is
only read, byte for byte) and work on the copy, which is deleted at the end unless --keep.

`load` reproduces the app's traffic in one process, the way server.py runs it: the same AgentsView with the real A6 pricers,
the route builders of core/agents/api.py run on a 40-thread pool (anyio's default for run_in_threadpool), and each answer
serialised and HMAC-signed like server.py's `signed()`. Around it:
  - a writer appends one synthetic event per 1/--rate s, shaped like a working Claude Code run (status, tool start/end,
    usage, approval), straight into the copy (no salt needed: the rows are synthetic);
  - the stream poll calls view.refresh() every 1 s (server.py's current_seq) and on a change sends a notice;
  - each notice refetches the mounted queries (--routes; default the Agents page with a run open: live, attention,
    health, run detail; `all` adds usage and projects), in parallel; a query still running is owed one more fetch when
    it ends (frontend noticeRefetcher), never aborted. Since S4-perf F3 a notice skips health and refetches usage and
    projects at most once per 10 s (with a trailing one); --old-notices refetches every mounted query instead;
  - the mounted queries' own polls (live and attention 15 s, health 10 s, usage 30 s, projects 60 s, detail 15 s);
  - --rewrite-at S bumps the store's rewrite_gen once at S seconds (a collector fill-in), which starts a shadow rebuild;
  - --collector-ms adds that much latency to the health route's collector call (the real one is a signed HTTP hop).
--cold (s4-fix2) skips the warm-up: the mounted queries fetch at once on a view that has read nothing, as right after
the app and its server start, and every fetch and poll of the first COLD_WINDOW_S seconds is also kept under `cold.*`,
with the time until the view first answered caught up (`cold_caught_up_s`).
The view's lock is wrapped to time every wait, and the refresh is split into its parts (settings files, open, the
deletion count check, the main and shadow advances, re-pricing). Output: per route count, p50, p95, max of the whole
fetch, the lock wait, the build, the JSON and signing, and the answer size; per refresh part the same; the notices.

`cprofile` warms a view on the copy, then profiles one incremental refresh, one step of a shadow rebuild, and each route
builder, printing the top functions by cumulative time (function names only).
"""

from __future__ import annotations

import argparse
import cProfile
import io
import json
import os
import pstats
import shutil
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import api  # noqa: E402
from core.agents.store import to_ts  # noqa: E402

PROFILE_KEY = bytes(range(32))  # a throwaway signing key for the measured proof (never a real secret)
ROUTES = ("live", "attention", "usage", "health", "projects", "run")
# The queries mounted on the Agents page with a run open: the attention widget (and the sidebar badge, the toasts), the
# board and Older (agents-live), the board's collector line (agents-health) and the detail. usage and projects are mounted
# only by the grid's usage widget and Settings; an inactive query is only marked stale by a notice, never fetched.
AGENTS_PAGE = ("live", "attention", "health", "run")
NOTICE_ROUTES = None  # a what-if may narrow what a notice refetches (None: every mounted query, as the frontend does)
# S4-perf F3, as the frontend's noticeRefetcher (frontend/src/api/useSource.ts) does it: a notice never refetches health
# (its 10 s poll stays), and refetches usage and projects at most once per 10 s, with one trailing refetch owed.
# --old-notices models the frontend before S4-perf (every mounted query on every notice).
NOTICE_SKIPPED = ("health",)
NOTICE_THROTTLED = ("usage", "projects")
NOTICE_THROTTLE_S = 10.0
POLL_MS = {"live": 15_000, "attention": 15_000, "health": 10_000, "usage": 30_000, "projects": 60_000, "run": 15_000}
WRITER_RUN_N = 0x5F0F11E  # the synthetic working run's number (far above any demo or real run number)
POOL_THREADS = 40
COLD_WINDOW_S = 30.0  # s4-fix2: --cold keeps the fetches and polls of this first stretch apart


# --- stats ---------------------------------------------------------------------------------------------------------------
def read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro&immutable=1", uri=True)


def store_stats(path: Path, today: str | None = None) -> dict:
    """Counts only. `today` (YYYY-MM-DD, UTC) is the newest day counted in the growth rate (default: the store's newest)."""
    path = Path(path)
    size = path.stat().st_size
    wal = Path(str(path) + "-wal")
    conn = read_only(path)
    try:
        events, first_ts, last_ts, max_seq = conn.execute(
            "SELECT COUNT(*), MIN(ts), MAX(ts), MAX(seq) FROM events").fetchone()
        runs = conn.execute("SELECT COUNT(DISTINCT run_id) FROM events").fetchone()[0]
        body_bytes = conn.execute("SELECT COALESCE(SUM(LENGTH(body)), 0) FROM events").fetchone()[0]
        days = conn.execute("SELECT SUBSTR(ts, 1, 10) AS d, COUNT(*), SUM(LENGTH(body)) FROM events GROUP BY d "
                            "ORDER BY d DESC LIMIT 14").fetchall()
        types = dict(conn.execute("SELECT type, COUNT(*) FROM events GROUP BY type").fetchall())
        kinds = dict(conn.execute("SELECT agent_kind, COUNT(*) FROM events GROUP BY agent_kind").fetchall())
        t0 = time.perf_counter()
        conn.execute("SELECT COUNT(*) FROM events WHERE seq <= ?", (max_seq or 0,)).fetchone()
        count_through_ms = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        conn.execute("SELECT COUNT(*) FROM events").fetchone()
        count_ms = (time.perf_counter() - t0) * 1000
    finally:
        conn.close()
    per_event = size / events if events else 0.0
    recent = [d for d in days if today is None or d[0] <= today][:7]
    per_day = statistics.mean(d[1] for d in recent) if recent else 0.0
    return {"bytes": size, "wal_bytes": wal.stat().st_size if wal.exists() else 0, "events": events, "runs": runs,
            "max_seq": max_seq or 0, "first_ts": first_ts, "last_ts": last_ts, "body_bytes": body_bytes,
            "file_bytes_per_event": round(per_event, 1), "events_per_day_7d": round(per_day, 1),
            "growth_mb_per_day_7d": round(per_day * per_event / 1e6, 2),
            "days": [[d, n, b] for d, n, b in days], "types": types, "kinds": kinds,
            "count_through_ms": round(count_through_ms, 1), "count_ms": round(count_ms, 1)}


# --- the copy and the writer -----------------------------------------------------------------------------------------------
def copy_store(source: Path, folder: Path) -> Path:
    """Byte copy of the store (plus its -wal if one is there, so nothing committed is lost). The source is only read."""
    target = folder / "events.sqlite3"
    shutil.copyfile(source, target)
    wal = Path(str(source) + "-wal")
    if wal.exists():
        shutil.copyfile(wal, Path(str(target) + "-wal"))
    return target


def working_events(n: int, now: datetime) -> list[dict]:
    """The writer's n-th event (0-based): a run.started first, then a working agent's cycle."""
    from tools import demo_agents as d
    run = d.run_id("claude-code", WRITER_RUN_N)
    ts = to_ts(now)
    if n == 0:
        return [d.started(run, ts, project="h:5f0f11e000000001")]
    step = (n - 1) % 6
    use = f"toolu_prof{n:06d}"
    if step == 0:
        return [d.status(run, ts, "working")]
    if step == 1:
        return [d.tool_started(run, ts, "Bash", use)]
    if step == 2:
        return [d.tool_ended(run, ts, f"toolu_prof{n - 1:06d}")]
    if step == 3:
        return [d.usage(run, ts, n)]
    if step == 4:
        return [d.decided(run, ts, "allow", "classifier")]
    return [d.usage(run, ts, n)]


def insert(conn: sqlite3.Connection, events: list[dict]) -> int:
    rows = [(e["event_id"], e["ts"], e["type"], e["run_id"], e["root_run_id"], e["agent"]["kind"], e["schema"],
             json.dumps(e, separators=(",", ":"), sort_keys=True, ensure_ascii=True)) for e in events]
    conn.execute("BEGIN IMMEDIATE")
    added = sum(conn.execute("INSERT OR IGNORE INTO events(event_id, ts, type, run_id, root_run_id, agent_kind, "
                             "schema_v, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", row).rowcount for row in rows)
    conn.execute("COMMIT")
    return added


def bump_rewrite_gen(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES ('rewrite_gen', '1') ON CONFLICT(key) DO UPDATE SET "
                 "value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)")


def open_writer(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=5, isolation_level=None, check_same_thread=False)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


# --- the instrumented view -------------------------------------------------------------------------------------------------
class Samples:
    def __init__(self):
        self._lock = threading.Lock()
        self.values: dict[str, list[float]] = {}

    def add(self, name: str, value: float) -> None:
        with self._lock:
            self.values.setdefault(name, []).append(value)

    def summary(self) -> dict:
        out = {}
        for name, vals in sorted(self.values.items()):
            ordered = sorted(vals)
            out[name] = {"n": len(vals), "p50": round(ordered[len(ordered) // 2], 2),
                         "p95": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 2),
                         "max": round(ordered[-1], 2), "sum": round(sum(vals), 1)}
        return out


_route = threading.local()


class TimedLock:
    """An RLock that records how long each outermost acquire waited, under the current route's name."""

    def __init__(self, samples: Samples):
        self._lock = threading.RLock()
        self._depth = threading.local()
        self.samples = samples

    def __enter__(self):
        depth = getattr(self._depth, "n", 0)
        began = time.perf_counter()
        self._lock.acquire()
        if depth == 0:
            self.samples.add("lockwait." + getattr(_route, "name", "other"), (time.perf_counter() - began) * 1000)
            self._depth.held = time.perf_counter()
        self._depth.n = depth + 1
        return self

    def __exit__(self, *exc):
        self._depth.n -= 1
        if self._depth.n == 0:
            self.samples.add("lockheld." + getattr(_route, "name", "other"),
                             (time.perf_counter() - self._depth.held) * 1000)
        self._lock.release()
        return False


def profiled_view(store: Path, samples: Samples, folder: Path) -> api.AgentsView:
    """The server's AgentsView (real A6 pricers, billing.json from the temp folder: absent, the defaults), with its lock
    timed and its refresh split into parts. Only this instance is changed; core/agents/api.py is untouched."""

    class View(api.AgentsView):
        def refresh(self, *, force=False):
            began = time.perf_counter()
            before = self._last_refresh
            result = super().refresh(force=force)
            if self._last_refresh != before:  # a real refresh, not the REFRESH_MIN_S short cut
                samples.add("refresh.total", (time.perf_counter() - began) * 1000)
            return result

        def _load_agent_settings(self):
            began = time.perf_counter()
            try:
                return super()._load_agent_settings()
            finally:
                samples.add("refresh.settings_files", (time.perf_counter() - began) * 1000)

        def _count_through(self, reader, seq):
            began = time.perf_counter()
            try:
                return api.AgentsView._count_through(reader, seq)
            finally:
                samples.add("refresh.count_through", (time.perf_counter() - began) * 1000)

        def _advance(self, reader, state, max_seq, deadline, budget):
            began = time.perf_counter()
            fed = state.fed
            try:
                return super()._advance(reader, state, max_seq, deadline, budget)
            finally:
                part = "main" if state is self._state else "shadow"
                samples.add(f"refresh.advance_{part}", (time.perf_counter() - began) * 1000)
                samples.add(f"refresh.events_{part}", state.fed - fed)

        def _reprice(self, state, deadline=float("inf")):
            began = time.perf_counter()
            try:
                return super()._reprice(state, deadline)
            finally:
                samples.add("refresh.reprice", (time.perf_counter() - began) * 1000)

    view = View(store, **api.a6_pricing(billing_path=folder / "billing.json"))
    view._lock = TimedLock(samples)
    return view


class SlowCollector:
    def __init__(self, delay_s: float):
        self.delay_s = delay_s

    def health(self):
        time.sleep(self.delay_s)
        return api.CollectorAnswer("down")


def builders(view, collector) -> dict:
    from tools import demo_agents as d
    run = d.run_id("claude-code", WRITER_RUN_N)
    return {"live": lambda: api.live(view, "off"), "attention": lambda: api.attention(view, "off"),
            "usage": lambda: api.usage(view, "off"), "health": lambda: api.health(view, collector),
            "projects": lambda: api.projects(view, "off"),
            "run": lambda: api.run_detail(view, run, "off") or {"none": True}}


def fetch(name: str, build, samples: Samples, auth: api.AppAuth, header: str, cold_until: float = 0.0) -> None:
    """One route as server.py serves it: the builder on a pool thread, then json.dumps and the HMAC proof (`signed`).
    A fetch that starts before `cold_until` (perf_counter) is also kept as `cold.fetch.<route>`."""
    _route.name = name
    began = time.perf_counter()
    payload = build()
    built = time.perf_counter()
    body = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
    auth.proof(header, 200, body)
    done = time.perf_counter()
    samples.add("fetch." + name, (done - began) * 1000)
    if began < cold_until:
        samples.add("cold.fetch." + name, (done - began) * 1000)
    samples.add("build." + name, (built - began) * 1000)
    samples.add("sign." + name, (done - built) * 1000)
    samples.add("bytes." + name, len(body))
    _route.name = "other"


# --- the load run ------------------------------------------------------------------------------------------------------------
def run_load(source: Path, *, seconds: float, rate: float, rewrite_at: float = 0.0, collector_ms: float = 0.0,
             routes: tuple = AGENTS_PAGE, keep: bool = False, warm_timeout_s: float = 120.0, old_notices: bool = False,
             cold: bool = False, out=print) -> dict:
    ROUTES = tuple(routes)  # noqa: N806 (shadows the module list: only the mounted queries fetch)
    skipped = () if old_notices else NOTICE_SKIPPED
    throttled = () if old_notices else NOTICE_THROTTLED
    notice_routes = tuple(r for r in (NOTICE_ROUTES or ROUTES) if r in ROUTES and r not in skipped)
    folder = Path(tempfile.mkdtemp(prefix="mc-s4prof-"))
    try:
        store = copy_store(source, folder)
        writer = open_writer(store)
        samples = Samples()
        view = profiled_view(store, samples, folder)
        collector = SlowCollector(collector_ms / 1000)
        build = builders(view, collector)
        auth = api.AppAuth(PROFILE_KEY)
        header = api.sign_api_request(PROFILE_KEY, "GET", "/api/agents/live")

        warm_began = time.perf_counter()  # the first answers after a start: the view reads the store from seq 0
        refreshes = 0
        while not cold:
            status = view.refresh(force=True)
            refreshes += 1
            if not status["partial"] or time.perf_counter() - warm_began > warm_timeout_s:
                break
        warm_s = time.perf_counter() - warm_began
        warm = {"s": round(warm_s, 2), "refreshes": refreshes, "partial": None if cold else status["partial"]}
        samples.values.clear()
        cold_began = time.perf_counter()
        cold_until = cold_began + COLD_WINDOW_S if cold else 0.0
        caught_up: list[float] = []  # --cold: when a refresh first answered caught up

        stop = threading.Event()
        pool = ThreadPoolExecutor(POOL_THREADS)
        running: dict[str, bool] = {r: False for r in ROUTES}
        owed: dict[str, bool] = {r: False for r in ROUTES}
        last_fetch: dict[str, float] = {r: 0.0 for r in ROUTES}
        state_lock = threading.Lock()
        counts = {"notices": 0, "fetches": 0, "deferred": 0, "written": 0, "rewrites": 0}

        def start(route: str) -> None:
            with state_lock:
                if running[route]:
                    if not owed[route]:
                        owed[route] = True
                        counts["deferred"] += 1
                    return
                running[route] = True
                counts["fetches"] += 1
                last_fetch[route] = time.monotonic()
            pool.submit(one, route)

        def one(route: str) -> None:
            try:
                fetch(route, build[route], samples, auth, header, cold_until)
            finally:
                with state_lock:
                    running[route] = False
                    again = owed[route]
                    owed[route] = False
                if again and not stop.is_set():
                    start(route)

        def write_loop() -> None:
            n = 0
            began = time.monotonic()
            while not stop.is_set():
                if rate <= 0:  # idle: nothing is written
                    stop.wait(0.5)
                    continue
                counts["written"] += insert(writer, working_events(n, datetime.now(timezone.utc)))
                n += 1
                if rewrite_at and counts["rewrites"] == 0 and time.monotonic() - began >= rewrite_at:
                    bump_rewrite_gen(writer)
                    counts["rewrites"] += 1
                stop.wait(max(0.0, began + n / rate - time.monotonic()))

        last_notice: dict[str, float] = {r: -1e9 for r in ROUTES}
        trailing: dict[str, float | None] = {r: None for r in ROUTES}

        def on_notice(route: str, now: float) -> None:
            if route not in throttled:
                start(route)
            elif trailing[route] is None:
                if now - last_notice[route] >= NOTICE_THROTTLE_S:
                    last_notice[route] = now
                    start(route)
                else:  # owed at the end of the window, so the last change lands
                    trailing[route] = last_notice[route] + NOTICE_THROTTLE_S

        def poll_loop() -> None:
            last = None
            while not stop.is_set():
                began = time.perf_counter()
                _route.name = "poll"
                status = pool.submit(lambda: (setattr(_route, "name", "poll"), view.refresh())[1]).result()
                samples.add("poll", (time.perf_counter() - began) * 1000)
                if began < cold_until:
                    samples.add("cold.poll", (time.perf_counter() - began) * 1000)
                if cold and not caught_up and not status["partial"]:
                    caught_up.append(time.perf_counter() - cold_began)
                key = (status["seq"], status["rewrite_gen"], view.swaps)
                if key != last:
                    last = key
                    counts["notices"] += 1
                    for route in notice_routes:
                        on_notice(route, time.monotonic())
                now = time.monotonic()
                for route in throttled:
                    due = trailing.get(route)
                    if due is not None and now >= due:
                        trailing[route], last_notice[route] = None, now
                        start(route)
                for route in ROUTES:
                    if now - last_fetch[route] >= POLL_MS[route] / 1000:
                        start(route)
                stop.wait(1.0)

        threads = [threading.Thread(target=write_loop, daemon=True), threading.Thread(target=poll_loop, daemon=True)]
        cpu0, wall0 = time.process_time(), time.perf_counter()
        if cold:  # the app mounts its queries at once, before the first poll
            for route in ROUTES:
                start(route)
        for t in threads:
            t.start()
        time.sleep(seconds)
        stop.set()
        for t in threads:
            t.join(10)
        pool.shutdown(wait=True)
        cpu_pct = (time.process_time() - cpu0) / (time.perf_counter() - wall0) * 100
        writer.close()
        result = {"seconds": seconds, "rate": rate, "rewrite_at": rewrite_at, "collector_ms": collector_ms,
                  "routes": list(ROUTES), "notice_routes": list(notice_routes),
                  "warm": warm, "cold": cold, "cold_caught_up_s": round(caught_up[0], 2) if caught_up else None,
                  "counts": counts, "rebuilds": dict(view.rebuilds), "swaps": view.swaps,
                  "process_cpu_pct_of_one_core": round(cpu_pct, 1), "samples": samples.summary()}
        return result
    finally:
        if keep:
            out(f"kept: {folder}")
        else:
            shutil.rmtree(folder, ignore_errors=True)


def format_load(result: dict) -> str:
    lines = [f"load: {result['seconds']} s, writer {result['rate']}/s, rewrite at {result['rewrite_at']} s, "
             f"collector {result['collector_ms']} ms; mounted {','.join(result['routes'])}; "
             f"a notice refetches {','.join(result['notice_routes'])}",
             (f"cold start: no warm-up; first caught-up answer after {result['cold_caught_up_s']} s"
              if result.get("cold") else
              f"warm-up (read from seq 0): {result['warm']['s']} s in {result['warm']['refreshes']} refreshes"),
             "counts: " + ", ".join(f"{k}={v}" for k, v in result["counts"].items())
             + f", rebuilds={result['rebuilds']}, swaps={result['swaps']}, "
               f"cpu={result['process_cpu_pct_of_one_core']}% of one core",
             f"{'metric':32} {'n':>5} {'p50':>9} {'p95':>9} {'max':>9}"]
    for name, s in result["samples"].items():
        lines.append(f"{name:32} {s['n']:>5} {s['p50']:>9} {s['p95']:>9} {s['max']:>9}")
    return "\n".join(lines)


# --- cProfile -----------------------------------------------------------------------------------------------------------------
def run_cprofile(source: Path, *, top: int = 25, out=print) -> dict:
    folder = Path(tempfile.mkdtemp(prefix="mc-s4prof-"))
    try:
        store = copy_store(source, folder)
        writer = open_writer(store)
        view = api.AgentsView(store, **api.a6_pricing(billing_path=folder / "billing.json"))
        while view.refresh(force=True)["partial"]:
            pass
        results = {}

        def profile(name, fn):
            prof = cProfile.Profile()
            began = time.perf_counter()
            prof.enable()
            fn()
            prof.disable()
            took = (time.perf_counter() - began) * 1000
            text = io.StringIO()
            pstats.Stats(prof, stream=text).sort_stats("cumulative").print_stats(top)
            rows = [line for line in text.getvalue().splitlines() if line.strip() and "(" in line
                    and not line.lstrip().startswith(("ncalls", "Ordered", "List"))]
            results[name] = round(took, 1)
            out(f"== {name}: {took:.1f} ms (under cProfile)")
            for line in rows[:top]:
                cols = line.split(None, 5)
                if len(cols) == 6:
                    out(f"   cum {cols[3]:>8} s  calls {cols[0]:>9}  {cols[5][-90:]}")

        for n in range(3):
            insert(writer, working_events(n, datetime.now(timezone.utc)))
        profile("refresh_incremental", lambda: view.refresh(force=True))
        for name, fn in builders(view, None).items():
            profile("route_" + name, fn)
        bump_rewrite_gen(writer)
        insert(writer, working_events(3, datetime.now(timezone.utc)))
        profile("refresh_with_shadow_step", lambda: view.refresh(force=True))
        writer.close()
        return results
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("stats", "load", "cprofile"):
        p = sub.add_parser(name)
        p.add_argument("--store", required=True, help="the store to measure (load/cprofile work on a temp copy of it)")
        p.add_argument("--json", help="also write the result as JSON here")
    load = sub.choices["load"]
    load.add_argument("--seconds", type=float, default=60.0)
    load.add_argument("--rate", type=float, default=1.0, help="writer events per second")
    load.add_argument("--rewrite-at", type=float, default=0.0, help="bump rewrite_gen once at this second (0: never)")
    load.add_argument("--collector-ms", type=float, default=0.0, help="latency of the health route's collector call")
    load.add_argument("--routes", default=",".join(AGENTS_PAGE),
                      help=f"the mounted queries (default: the Agents page with a run open; all: {','.join(ROUTES)})")
    load.add_argument("--keep", action="store_true")
    load.add_argument("--cold", action="store_true",
                      help="no warm-up: the queries fetch at once on a view that has read nothing (s4-fix2)")
    load.add_argument("--old-notices", action="store_true",
                      help="a notice refetches every mounted query (the frontend before S4-perf F3)")
    sub.choices["cprofile"].add_argument("--top", type=int, default=25)
    args = parser.parse_args(argv)
    source = Path(args.store)
    if not source.is_file():
        print("no store at the given path")
        return 2
    if args.cmd == "stats":
        result = store_stats(source)
        days = result.pop("days")
        print(json.dumps({k: v for k, v in result.items() if k not in ("types", "kinds")}, indent=1))
        print("types:", json.dumps(result["types"]))
        print("kinds:", json.dumps(result["kinds"]))
        print("last 14 days (day, events, body bytes):")
        for row in days:
            print("  ", *row)
        result["days"] = days
    elif args.cmd == "load":
        result = run_load(source, seconds=args.seconds, rate=args.rate, rewrite_at=args.rewrite_at,
                          collector_ms=args.collector_ms, keep=args.keep, old_notices=args.old_notices, cold=args.cold,
                          routes=tuple(r for r in args.routes.split(",") if r in ROUTES) or AGENTS_PAGE)
        print(format_load(result))
    else:
        result = run_cprofile(source, top=args.top)
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONHASHSEED", "0")
    raise SystemExit(main())
