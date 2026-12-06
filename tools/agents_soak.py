r"""Real-agent soak check for the Agents tab (stage 3, A8 Part E; the user runs it in Part F). Attach-only.

    .venv\Scripts\python.exe tools\agents_soak.py --minutes 60 [--interval 2] [--out docs\briefs\stage-3-soak.json]
    .venv\Scripts\python.exe tools\agents_soak.py --demo --api http://127.0.0.1:8105 --minutes 1   (against the demo server)

It ATTACHES to the collector and server.py that are already running: it starts nothing, stops nothing and writes nothing
but its own summary (--out). Every INTERVAL seconds it:
  * GETs /api/agents/health, /live, /attention and /usage (and, less often, /launches) from server.py through the
    normal signed path the app uses (X-MC-Auth with the app secret, the answer's X-MC-Auth-Response checked; an answer without a valid proof counts as
    "unverified", never as data);
  * GETs the collector's own signed /health (the same secret, the channel's signing) for its pid and the hook-ingest counts;
  * samples the collector's CPU and RAM by that pid (GetProcessTimes, K32GetProcessMemoryInfo; or --pid).

Stage 4 (B9a Part E) adds, informational only (never in the checks or the exit code): /api/agents/launches about every
--launches-every-s seconds (its answers and times, launched runs by status, open launch requests), the live answer's run
tree as counts (nodes, edges per kind, pipelines, the cut: left_out and cycles), and the health's shadow_errors and
catch_up_give_ups.

The summary holds COUNTS AND TIMINGS ONLY: answers by state and their times, runs by status, attention items, open
alerts, ingest counts and rejections (by their fixed reason labels), CPU and RAM percentiles, and how long after a hook
arrived the board showed a status change. Never a project name, title, run id, path, model or any content: run ids and
statuses are only hashed in memory to notice that the board changed.

Latency: the collector reports how many seconds ago each hook kind last arrived (ingest.last_age_s), so a new arrival is
dated to (the time its answer came back - age), at most one per kind per tick. Only the kinds that move a status are timed
(STATUS_HOOKS: SessionStart, SessionEnd, Notification, Stop, StopFailure, PermissionRequest; tool hooks stream all the
time and seldom change anything). The first later board read that differs is the "appeared" time, matched to the latest
timed arrival before it; the figure is accurate to one interval. A timed hook with no board change within --settle-s
seconds is counted as "no visible change" (a Stop on a run already idle, say). Counters are summed reading to reading, so
a collector restart during the soak starts them again rather than making them negative; ticks a slow stretch ran over
are skipped and counted, never fired back to back.

The app secret is read from %LOCALAPPDATA%\MissionControl (or --secret-dir) with the same checks server.py uses, and is
never printed. --demo uses the demo server's published key instead (and the collector, which the demo does not run, is
reported as down). Standard library only. Exit 0 when every answer was verified and ok, the collector answered on every
tick and its RAM stayed under the budget; 1 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import api, channel  # noqa: E402

PATHS = ("/api/agents/health", "/api/agents/live", "/api/agents/attention", "/api/agents/usage")
LAUNCHES = "/api/agents/launches"  # stage 4 (B9a Part E): read less often than PATHS (--launches-every-s)
LAUNCHES_EVERY_S = 15.0
PRIVACY = "?privacy=full"  # the strictest view: the soak never needs a name
CPU_BUDGET_PCT = 1.0  # A7's idle budget, % of one core (reported; a working hour is not idle, so it does not fail the run)
RAM_BUDGET_MB = 80.0  # A7's budget (fails the run)
LABEL_RX = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,47}$")  # a fixed label (a hook kind, a reason): anything else is "other"
TIMEOUT_S = 10.0


# --- the two signed hops ------------------------------------------------------------------------------------------------
def api_get(base: str, key: bytes, path: str, *, timeout_s: float = TIMEOUT_S) -> tuple[str, dict | None, float]:
    """(state, body, ms): state is ok / error (a signed non-200) / unverified / down. The body only when ok."""
    host, _, port = base.removeprefix("http://").rstrip("/").partition(":")
    header = api.sign_api_request(key, "GET", path)
    began = time.perf_counter()
    conn = http.client.HTTPConnection(host, int(port or 80), timeout=timeout_s)
    try:
        conn.request("GET", path, headers={"X-MC-Auth": header})
        response = conn.getresponse()
        data = response.read(8 * 1024 * 1024)
        status, proof = response.status, response.getheader("X-MC-Auth-Response")
    except (OSError, http.client.HTTPException):
        return "down", None, (time.perf_counter() - began) * 1000
    finally:
        conn.close()
    ms = (time.perf_counter() - began) * 1000
    if not api.verify_api_response(key, header, status, data, proof):
        return "unverified", None, ms
    if status != 200:
        return "error", None, ms
    try:
        body = json.loads(data)
    except ValueError:
        return "unverified", None, ms
    return ("ok", body, ms) if isinstance(body, dict) else ("unverified", None, ms)


def collector_health(key: bytes, port: int) -> tuple[str, dict | None]:
    answer = api.CollectorClient(key, port, timeout_s=TIMEOUT_S).health()
    return answer.state, answer.body if answer.state == "ok" else None


# --- the process meter (by pid; Windows) -----------------------------------------------------------------------------------
class Meter:
    """CPU seconds and working set of one process by its pid. None on other systems or when the pid cannot be opened."""

    def __init__(self, pid: int):
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        *[(name, ctypes.c_size_t) for name in (
                            "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                            "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
                            "PrivateUsage")]]

        self._ctypes, self._wintypes, self._counters = ctypes, wintypes, Counters
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.OpenProcess.restype = wintypes.HANDLE
        self.k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        self.k.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        self.k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self.pid = pid
        self.handle = self.k.OpenProcess(0x1000 | 0x0010, False, pid)  # QUERY_LIMITED_INFORMATION | VM_READ
        if not self.handle:
            raise OSError("cannot open the process")

    def alive(self) -> bool:
        code = self._wintypes.DWORD()
        return bool(self.k.GetExitCodeProcess(self.handle, self._ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE

    def sample(self) -> tuple[float, float] | None:
        """(cpu seconds so far, working set MB), or None once the process is gone."""
        ctypes = self._ctypes
        times = [self._wintypes.FILETIME() for _ in range(4)]
        counters = self._counters()
        counters.cb = ctypes.sizeof(counters)
        if not self.alive() or not self.k.GetProcessTimes(self.handle, *[ctypes.byref(t) for t in times]) or \
                not self.k.K32GetProcessMemoryInfo(self.handle, ctypes.byref(counters), counters.cb):
            return None
        kernel, user = times[2], times[3]
        cpu = (((kernel.dwHighDateTime << 32) | kernel.dwLowDateTime) + ((user.dwHighDateTime << 32) | user.dwLowDateTime)) / 1e7
        return cpu, counters.WorkingSetSize / (1024 * 1024)

    def close(self) -> None:
        if self.handle:
            self.k.CloseHandle(self.handle)
            self.handle = None


def open_meter(pid) -> Meter | None:
    if os.name != "nt" or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        return Meter(pid)
    except OSError:
        return None


# --- pure helpers (tested directly) ---------------------------------------------------------------------------------------
def percentiles(values: list[float], digits: int = 1) -> dict | None:
    """n, p50, p95, max (nearest rank) of a list of numbers; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)

    def rank(p: float) -> float:
        return ordered[max(0, min(len(ordered) - 1, int(-(-len(ordered) * p // 100)) - 1))]  # nearest rank

    return {"n": len(ordered), "p50": round(rank(50), digits), "p95": round(rank(95), digits), "max": round(ordered[-1], digits)}


def _label(key) -> str:
    return key if isinstance(key, str) and LABEL_RX.fullmatch(key) else "other"


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 12 else 0


def label_counts(raw) -> dict[str, int]:
    """A {label: count} map from the collector, with only fixed-label keys kept (anything else folds into "other")."""
    out: dict[str, int] = {}
    if isinstance(raw, dict):
        for key, value in raw.items():
            out[_label(key)] = out.get(_label(key), 0) + _count(value)
    return out


def board_signature(live: dict | None, attention: dict | None) -> str | None:
    """A hash of every run's status on the board and every attention reason: equal hashes, same board. Ids stay in memory."""
    if live is None or attention is None:
        return None
    parts = []
    for group in live.get("groups") or []:
        for run in (group.get("runs") or []) if isinstance(group, dict) else []:
            if isinstance(run, dict):
                parts.append(f"r|{run.get('run_id')}|{run.get('status')}|{run.get('stale')}")
    for run in live.get("older") or []:
        if isinstance(run, dict):
            parts.append(f"o|{run.get('run_id')}|{run.get('status')}")
    for item in attention.get("items") or []:
        if isinstance(item, dict):
            parts.append(f"a|{item.get('run_id')}|{item.get('reason')}")
    return hashlib.sha256("\n".join(sorted(parts)).encode()).hexdigest()


def runs_by_status(live: dict | None) -> dict[str, int]:
    """Visible runs on the board by their status (fixed labels), stale parents left out like the board's own counts."""
    out: dict[str, int] = {}
    for group in (live or {}).get("groups") or []:
        for run in (group.get("runs") or []) if isinstance(group, dict) else []:
            if isinstance(run, dict) and not run.get("stale"):
                out[_label(run.get("status"))] = out.get(_label(run.get("status")), 0) + 1
    return out


def launches_by_status(launches: dict | None) -> dict[str, int]:
    """Stage 4: the Launched section's runs by their status (fixed labels: starting, running, stopping, ended)."""
    out: dict[str, int] = {}
    for item in (launches or {}).get("launches") or []:
        if isinstance(item, dict):
            out[_label(item.get("status"))] = out.get(_label(item.get("status")), 0) + 1
    return out


def requests_open(launches: dict | None) -> int | None:
    """Stage 4 (B8c): how many launch requests are open. None when the answer has no list."""
    items = (launches or {}).get("requests")
    return len(items) if isinstance(items, list) else None


def tree_counts(live: dict | None) -> dict | None:
    """Stage 4 (B6b): the live answer's run tree as counts only: nodes, edges (and per fixed kind), pipelines and the cut
    (`left_out`: runs past the node cap, `cycles`: links dropped as cycles). None when the answer has no tree."""
    tree = (live or {}).get("tree")
    if not isinstance(tree, dict):
        return None
    edges = [e for e in tree.get("edges") or [] if isinstance(e, dict)]
    kinds: dict[str, int] = {}
    for edge in edges:
        kinds[_label(edge.get("kind"))] = kinds.get(_label(edge.get("kind")), 0) + 1
    cut = tree.get("cut") if isinstance(tree.get("cut"), dict) else {}
    return {"nodes": len([n for n in tree.get("nodes") or [] if isinstance(n, dict)]), "edges": len(edges),
            "edges_by_kind": kinds, "pipelines": len([p for p in tree.get("pipelines") or [] if isinstance(p, dict)]),
            "left_out": _count(cut.get("left_out")), "cycles": _count(cut.get("cycles"))}


class Gauge:
    """A count read every tick: its first, last and max (None until read). Anything but a plain count is skipped."""

    def __init__(self):
        self.values: list[int] = []

    def add(self, value) -> None:
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10 ** 12:
            self.values.append(value)

    def summary(self) -> dict | None:
        return {"first": self.values[0], "last": self.values[-1], "max": max(self.values)} if self.values else None


class LabelGauge:
    """A {label: count} map read every tick: the last map and the max per label."""

    def __init__(self):
        self.last: dict[str, int] | None = None
        self.max: dict[str, int] = {}

    def add(self, counts: dict[str, int]) -> None:
        self.last = counts
        for key, value in counts.items():
            self.max[key] = max(self.max.get(key, 0), value)

    def summary(self) -> dict | None:
        return None if self.last is None else {"last": dict(sorted(self.last.items())), "max": dict(sorted(self.max.items()))}


# The hook kinds that move a run's status on the board (core/agents/hook_ingest.py): only these are timed. PreToolUse and
# PostToolUse arrive all the time while a run works and seldom change anything; timing from them would measure how long
# hooks kept streaming, not how fast the board reacts (review M3).
STATUS_HOOKS = frozenset({"SessionStart", "SessionEnd", "Notification", "Stop", "StopFailure", "PermissionRequest"})


def _age(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else None


class Latency:
    """A status-changing hook's arrival -> the first board read after it that differs. Each hook kind is dated by its own
    last_age_s (the collector reports the latest arrival per kind). A change is matched to the LATEST timed arrival before
    the board was read (the likeliest cause); the figure is accurate to one interval."""

    def __init__(self, settle_s: float):
        self.settle_s = settle_s
        self.last_arrival: dict[str, float] = {}
        self.pending: dict[str, float] = {}
        self.signature: str | None = None
        self.seconds: list[float] = []
        self.no_visible_change = 0
        self.changes_without_hook = 0
        self.hooks_seen = 0
        self.timed_hooks_seen = 0
        self.primed = False  # an ingest reading was made: any arrival from now on is new

    def observe(self, board_at: float, signature: str | None, *, hooks_at: float | None = None, ages=None,
                ingest_read: bool = True) -> None:
        """board_at: when the board (live + attention) was read; signature: its hash (None: not answered). hooks_at: when
        the collector's health answered; ages: its ingest.last_age_s ({kind: seconds}); ingest_read: it was read.
        Arrivals first (a hook that came before this tick's board read may be what that read shows), then the board:
        only arrivals at or before board_at can explain its change, later ones wait for the next read."""
        self._arrivals(hooks_at, ages)
        self.primed = self.primed or ingest_read
        if signature is not None:
            changed = self.signature is not None and signature != self.signature
            self.signature = signature
            if changed:
                before = [at for at in self.pending.values() if at <= board_at]
                if before:
                    self.seconds.append(board_at - max(before))
                    self.pending = {kind: at for kind, at in self.pending.items() if at > board_at}
                else:
                    self.changes_without_hook += 1  # a transcript- or registry-driven change
        for kind, at in list(self.pending.items()):
            if board_at - at > self.settle_s:
                self.no_visible_change += 1
                del self.pending[kind]

    def _arrivals(self, hooks_at: float | None, ages) -> None:
        if hooks_at is not None and isinstance(ages, dict):
            for kind, raw in ages.items():
                age = _age(raw)
                if age is None:
                    continue
                kind = _label(kind)
                arrival = hooks_at - age
                last = self.last_arrival.get(kind)
                if last is None or arrival > last + 0.5:  # ages are rounded to 0.1 s; the call's own time is ~ms
                    self.last_arrival[kind] = arrival
                    if self.primed:  # the very first reading dates hooks from before the soak: not counted
                        self.hooks_seen += 1
                        if kind in STATUS_HOOKS:
                            self.timed_hooks_seen += 1
                            self.pending[kind] = arrival

    def summary(self) -> dict:
        return {"hooks_seen": self.hooks_seen, "status_hooks_seen": self.timed_hooks_seen,
                "timed": percentiles(self.seconds, 2), "status_hooks_with_no_visible_change": self.no_visible_change,
                "board_changes_without_a_status_hook": self.changes_without_hook}


class Counters:
    """Groups of {label: count} from the collector, summed reading to reading. A count that went down, or any count after
    the collector restarted (another pid), starts again from 0: the new reading is all new."""

    def __init__(self):
        self.last: dict | None = None
        self.sums: dict[str, dict[str, int]] = {}

    def read(self, groups: dict, *, restarted: bool = False) -> None:
        if self.last is not None:
            for name, counts in groups.items():
                before = self.last.get(name, {})
                total = self.sums.setdefault(name, {})
                for key, value in counts.items():
                    step = value if restarted or value < before.get(key, 0) else value - before.get(key, 0)
                    if step:
                        total[key] = total.get(key, 0) + step
        self.last = groups

    def during(self, name: str) -> dict[str, int]:
        return dict(sorted(self.sums.get(name, {}).items()))


# --- the soak loop --------------------------------------------------------------------------------------------------------
class Soak:
    def __init__(self, *, base: str, key: bytes, collector_port: int, pid: int | None, settle_s: float,
                 launches_every: int = 1):
        self.base, self.key, self.collector_port, self.pid_override = base, key, collector_port, pid
        self.ticks = 0
        self.done_ticks = 0  # ticks that ran to the end (Ctrl+C mid-tick leaves one partial tick, judged by what it recorded)
        # stage 4 (B9a Part E): informational only, never part of the checks or the exit code
        self.launches_every = max(1, int(launches_every))  # ticks between /launches reads (the first tick reads it)
        self.launch_answers = {"ok": 0, "error": 0, "unverified": 0, "down": 0}
        self.launch_ms: list[float] = []
        self.launch_status = LabelGauge()
        self.requests = Gauge()
        self.tree = {name: Gauge() for name in ("nodes", "edges", "pipelines", "left_out", "cycles")}
        self.tree_edge_kinds = LabelGauge()
        self.health_counts = {name: Gauge() for name in ("shadow_errors", "catch_up_give_ups")}
        self.answers = {path: {"ok": 0, "error": 0, "unverified": 0, "down": 0} for path in PATHS}
        self.ms = {path: [] for path in PATHS}
        self.collector_states: dict[str, int] = {}
        self.api_collector_states: dict[str, int] = {}
        self.runs_last: dict[str, int] = {}
        self.runs_max: dict[str, int] = {}
        self.attention: list[int] = []
        self.alerts: list[int] = []
        # counters during the soak, summed reading to reading so a collector restart (its counters start again at 0)
        # never makes them negative (review L3)
        self.ingest = Counters()
        self.channel = Counters()
        self.collector_pid = None
        self.collector_restarts = 0
        self.missed_ticks = 0
        self.store_events: list[int] = []
        self.latency = Latency(settle_s)
        self.meter: Meter | None = None
        self.meter_pid: int | None = None
        self.pid_changes = 0
        self.cpu_pct: list[float] = []
        self.ram_mb: list[float] = []
        self._cpu_prev: tuple[float, float] | None = None
        self.cpu_total_s = 0.0
        self.cpu_wall_s = 0.0

    def tick(self) -> None:
        self.ticks += 1
        bodies = {}
        for path in PATHS:
            state, body, ms = api_get(self.base, self.key, path + PRIVACY)
            self.answers[path][state] += 1
            self.ms[path].append(ms)
            bodies[path] = body
        board_at = time.monotonic()
        health, live, attention = bodies["/api/agents/health"], bodies["/api/agents/live"], bodies["/api/agents/attention"]
        if health is not None:
            state = _label(health.get("collector"))
            self.api_collector_states[state] = self.api_collector_states.get(state, 0) + 1
            events = (health.get("store") or {}).get("events") if isinstance(health.get("store"), dict) else None
            if _count(events):
                self.store_events.append(_count(events))
        if health is not None:
            for name, gauge in self.health_counts.items():
                gauge.add(health.get(name))
        if live is not None:
            self.runs_last = runs_by_status(live)
            for status, n in self.runs_last.items():
                self.runs_max[status] = max(self.runs_max.get(status, 0), n)
            counts = tree_counts(live)
            if counts is not None:
                for name, gauge in self.tree.items():
                    gauge.add(counts[name])
                self.tree_edge_kinds.add(counts["edges_by_kind"])
        if attention is not None:
            self.attention.append(_count(attention.get("count")))
            self.alerts.append(len(attention.get("alerts") or []))
        c_state, c_body = collector_health(self.key, self.collector_port)
        hooks_at = time.monotonic()  # (review L1) last_age_s is computed when the collector answers: date arrivals from here
        self.collector_states[c_state] = self.collector_states.get(c_state, 0) + 1
        ages, ingest_read = None, False
        if c_body is not None:
            pid = c_body.get("pid")
            if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
                pid = None  # (fix round) an answer without a pid is unknown, not a restart: the last known pid stays
            restarted = pid is not None and self.collector_pid is not None and pid != self.collector_pid
            if restarted:
                self.collector_restarts += 1
            if pid is not None:
                self.collector_pid = pid
            ingest = c_body.get("ingest") if isinstance(c_body.get("ingest"), dict) else None
            if ingest is not None:
                ingest_read = True
                self.ingest.read({name: label_counts(ingest.get(name)) for name in ("accepted", "rejected", "claims")},
                                 restarted=restarted)
                ages = ingest.get("last_age_s") if isinstance(ingest.get("last_age_s"), dict) else None
            counters = c_body.get("channel") if isinstance(c_body.get("channel"), dict) else None
            if counters is not None:  # the channel's own refusals: a bad signature never reaches the ingest counts
                self.channel.read({"rejected": label_counts(counters.get("rejected")),
                                   "auth_failures": {"auth_failures": _count(counters.get("auth_failures"))}},
                                  restarted=restarted)
            self._sample(self.pid_override or self.collector_pid)  # the last known pid: an unknown one closes no meter
        elif self.pid_override:
            self._sample(self.pid_override)
        self.latency.observe(board_at, board_signature(live, attention), hooks_at=hooks_at if ingest_read else None,
                             ages=ages, ingest_read=ingest_read)
        # (B9a fix round L1) last: a /launches read between the board read and the collector's would date hook arrivals
        # later and skew status_change_after_hook_s
        if (self.ticks - 1) % self.launches_every == 0:
            self._launches()
        self.done_ticks += 1

    def _launches(self) -> None:
        """Stage 4: the Launched section and the open launch requests (counts only)."""
        state, body, ms = api_get(self.base, self.key, LAUNCHES + PRIVACY)
        self.launch_answers[state] += 1
        self.launch_ms.append(ms)
        if body is not None:
            self.launch_status.add(launches_by_status(body))
            self.requests.add(requests_open(body))

    def _sample(self, pid) -> None:
        if pid != self.meter_pid:
            if self.meter is not None:
                self.meter.close()
                self.pid_changes += 1
            self.meter, self.meter_pid, self._cpu_prev = open_meter(pid), pid, None
        if self.meter is None:
            return
        reading = self.meter.sample()
        if reading is None:
            return
        cpu, ram = reading
        wall = time.monotonic()
        self.ram_mb.append(ram)
        if self._cpu_prev is not None and wall > self._cpu_prev[1]:
            d_cpu, d_wall = cpu - self._cpu_prev[0], wall - self._cpu_prev[1]
            self.cpu_pct.append(100 * d_cpu / d_wall)
            self.cpu_total_s += d_cpu
            self.cpu_wall_s += d_wall
        self._cpu_prev = (cpu, wall)

    def close(self) -> None:
        if self.meter is not None:
            self.meter.close()
            self.meter = None

    def summary(self, minutes: float, interval: float) -> dict:
        answers = {path.rsplit("/", 1)[1]: {**self.answers[path], "ms": percentiles(self.ms[path])} for path in PATHS}
        cpu_avg = round(100 * self.cpu_total_s / self.cpu_wall_s, 3) if self.cpu_wall_s else None
        ram = percentiles(self.ram_mb)
        checks = {
            # a tick cut short by Ctrl+C records nothing after the cut (KeyboardInterrupt is never caught as a failure):
            # every finished tick must be ok, and nothing recorded may be anything but ok
            "every_answer_verified_and_ok": all(a["ok"] >= self.done_ticks and sum(a.values()) == a["ok"]
                                                for a in self.answers.values()),
            "collector_answered_every_tick": self.collector_states.get("ok", 0) >= self.done_ticks
                                             and sum(self.collector_states.values()) == self.collector_states.get("ok", 0),
            "ram_under_budget": ram is not None and ram["max"] < RAM_BUDGET_MB,
        }
        return {
            "minutes": minutes, "interval_s": interval, "ticks": self.ticks, "partial_ticks": self.ticks - self.done_ticks,
            "answers": answers,
            "collector": {"signed_health": dict(sorted(self.collector_states.items())),
                          "as_server_py_saw_it": dict(sorted(self.api_collector_states.items())),
                          "pid_sampled": self.meter_pid is not None and bool(self.ram_mb), "pid_changes": self.pid_changes,
                          "restarts": self.collector_restarts,
                          "cpu_pct_one_core": {"avg": cpu_avg, "per_interval": percentiles(self.cpu_pct, 3),
                                               "idle_budget": CPU_BUDGET_PCT},
                          "ram_mb": {**(ram or {}), "growth": round(self.ram_mb[-1] - self.ram_mb[0], 1) if self.ram_mb else None,
                                     "budget": RAM_BUDGET_MB}},
            "store_events": {"first": self.store_events[0], "last": self.store_events[-1]} if self.store_events else None,
            "runs_by_status": {"last": dict(sorted(self.runs_last.items())), "max": dict(sorted(self.runs_max.items()))},
            "attention_items": {"last": self.attention[-1], "max": max(self.attention)} if self.attention else None,
            "open_alerts": {"last": self.alerts[-1], "max": max(self.alerts)} if self.alerts else None,
            "ingest_during_soak": None if self.ingest.last is None else
            {"accepted": self.ingest.during("accepted"), "rejected": self.ingest.during("rejected"),
             "claims": self.ingest.during("claims"), "rejected_total_at_end": sum(self.ingest.last["rejected"].values())},
            "channel_during_soak": None if self.channel.last is None else
            {"auth_failures": self.channel.during("auth_failures").get("auth_failures", 0),
             "rejected": self.channel.during("rejected")},
            "missed_ticks": self.missed_ticks,
            "status_change_after_hook_s": self.latency.summary(),
            # stage 4 (B9a Part E): counts and timings only, informational (not in the checks)
            "stage4": {
                "launches": {"answers": {**self.launch_answers, "ms": percentiles(self.launch_ms)},
                             "every_ticks": self.launches_every, "by_status": self.launch_status.summary(),
                             "requests_open": self.requests.summary()},
                "tree": {**{name: gauge.summary() for name, gauge in self.tree.items()},
                         "edges_by_kind": self.tree_edge_kinds.summary()},
                "health": {name: gauge.summary() for name, gauge in self.health_counts.items()},
            },
            "checks": checks, "passed": all(checks.values()),
        }


def render(summary: dict) -> str:
    lines = [f"agents soak: {summary['ticks']} ticks over {summary['minutes']} min (every {summary['interval_s']} s)"]
    for name, a in summary["answers"].items():
        ms = a["ms"] or {}
        lines.append(f"  {name:10s} ok {a['ok']:5d}  error {a['error']}  unverified {a['unverified']}  down {a['down']}  "
                     f"ms p50 {ms.get('p50')} p95 {ms.get('p95')} max {ms.get('max')}")
    c = summary["collector"]
    lines.append(f"  collector  signed health {c['signed_health']}  server.py saw {c['as_server_py_saw_it']}  "
                 f"pid sampled {c['pid_sampled']} (changes {c['pid_changes']})")
    lines.append(f"  cpu        avg {c['cpu_pct_one_core']['avg']} % of one core  per interval {c['cpu_pct_one_core']['per_interval']}")
    lines.append(f"  ram        {c['ram_mb']}")
    lines.append(f"  runs       {summary['runs_by_status']}")
    lines.append(f"  attention  {summary['attention_items']}  alerts {summary['open_alerts']}  store events {summary['store_events']}")
    lines.append(f"  ingest     {summary['ingest_during_soak']}")
    lines.append(f"  channel    {summary['channel_during_soak']}")
    lines.append(f"  latency    {summary['status_change_after_hook_s']}")
    s4 = summary["stage4"]
    la = s4["launches"]["answers"]
    ms = la["ms"] or {}
    lines.append(f"  launches   ok {la['ok']}  error {la['error']}  unverified {la['unverified']}  down {la['down']}  "
                 f"ms p50 {ms.get('p50')} p95 {ms.get('p95')} max {ms.get('max')}  (every {s4['launches']['every_ticks']} ticks)")
    lines.append(f"  launched   {s4['launches']['by_status']}  requests open {s4['launches']['requests_open']}")
    lines.append(f"  tree       {s4['tree']}")
    lines.append(f"  view       {s4['health']}  (informational)")
    lines.append(f"  checks     {summary['checks']}  -> {'PASS' if summary['passed'] else 'FAIL'}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Attach-only soak check of the running collector and server.py (counts and timings only).")
    parser.add_argument("--minutes", type=float, default=60.0)
    parser.add_argument("--interval", type=float, default=2.0, help="seconds between ticks (default 2)")
    parser.add_argument("--api", default=f"http://127.0.0.1:{os.environ.get('DASHBOARD_PORT', '8000')}",
                        help="server.py's base URL (default http://127.0.0.1:8000 or DASHBOARD_PORT)")
    parser.add_argument("--collector-port", type=int, default=None, help="the collector's port (default MC_COLLECTOR_PORT or 8766)")
    parser.add_argument("--secret-dir", type=Path, default=None, help=r"the app secret's folder (default %%LOCALAPPDATA%%\MissionControl)")
    parser.add_argument("--demo", action="store_true", help="sign with the demo server's published key (for testing on the demo)")
    parser.add_argument("--pid", type=int, default=None, help="the collector's pid, when its health cannot give it")
    parser.add_argument("--settle-s", type=float, default=30.0, help="a hook with no board change after this long counts as no visible change")
    parser.add_argument("--out", type=Path, default=None, help="also write the summary as JSON here")
    parser.add_argument("--launches-every-s", type=float, default=LAUNCHES_EVERY_S,
                        help=f"read /api/agents/launches about this often (default {LAUNCHES_EVERY_S:g} s; at least every tick)")
    args = parser.parse_args(argv)
    if args.launches_every_s <= 0:
        parser.error("--launches-every-s must be positive")
    if not re.fullmatch(r"http://(127\.0\.0\.1|localhost):\d{1,5}/?", args.api):
        parser.error("--api must be http://127.0.0.1:<port> (the soak only talks to this machine)")
    if args.minutes <= 0 or args.interval <= 0:
        parser.error("--minutes and --interval must be positive")
    port = args.collector_port
    if port is None:
        raw = os.environ.get("MC_COLLECTOR_PORT", "")
        port = int(raw) if raw.isascii() and raw.isdigit() and 1024 <= int(raw) <= 65535 else channel.DEFAULT_PORT
    if args.demo:
        key = api.DEMO_KEY
    else:
        try:
            key = api.load_app_key(args.secret_dir or api.default_secret_dir())
        except api.SecretUnavailable as error:  # the check's name only, never a path or a value
            print(f"no app secret: {error}", file=sys.stderr)
            return 2
    soak = Soak(base=args.api, key=key, collector_port=port, pid=args.pid, settle_s=args.settle_s,
                launches_every=max(1, round(args.launches_every_s / args.interval)))
    began = time.monotonic()
    deadline, next_at = began + args.minutes * 60, began
    try:
        while True:
            soak.tick()
            now = time.monotonic()
            next_at += args.interval
            if next_at < now:  # (review L2) a slow tick: skip the slots it ran over, never fire ticks back to back
                missed = int((now - next_at) // args.interval) + 1
                soak.missed_ticks += missed
                next_at += missed * args.interval
            if now >= deadline or next_at >= deadline:
                break
            time.sleep(max(0.0, next_at - now))
    except KeyboardInterrupt:
        print("stopped early (Ctrl+C): the summary covers the ticks so far", file=sys.stderr)
    finally:
        soak.close()
    summary = soak.summary(round((time.monotonic() - began) / 60, 2), args.interval)
    print(render(summary))
    if args.out:
        args.out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
