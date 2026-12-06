"""System stats for the V2 backend: CPU, RAM, disk usage and network / disk I/O rates.

Ported from main.py (update_fast_metrics and the priming in __init__). The rate state (the previous counter
readings and their times) lives in a SystemSampler, not in the cache. psutil and the clock are injected, so the
tests need neither the real machine nor the real time.
"""

import logging
import math
import os
import threading
import time
from pathlib import Path

import psutil

from core.errors import SourceUnavailable

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
MIN_ELAPSED_S = 0.1  # V1's floor, so two readings at the same instant cannot divide by zero


class SystemUnavailable(SourceUnavailable):
    """A sample could not be taken. str(exc) is "<what failed>: <ExceptionType>" and never the exception's text."""


class _BadReading(Exception):
    """Internal: a psutil value that is not usable (the sampler turns it into SystemUnavailable)."""


def default_disk_path() -> str:
    """The drive root of this project, e.g. "C:\\" (V1 uses the drive of the current directory; V2 fixes it)."""
    return os.path.splitdrive(str(ROOT))[0] + os.sep


def _number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _BadReading("not a number")
    number = float(value)  # OverflowError for an absurd int: reported like any other bad reading
    if not math.isfinite(number):
        raise _BadReading("not finite")
    return number


def _percent(value) -> float:
    return round(min(100.0, max(0.0, _number(value))), 1)


def _rate(current: float, previous: float, elapsed: float) -> float:
    """Bytes per second over `elapsed`; a counter that went down (reset or wrapped) gives 0.0."""
    delta = current - previous
    if not delta > 0:
        return 0.0
    rate = delta / elapsed
    if not math.isfinite(rate):
        raise OverflowError("rate is not finite")
    return round(rate, 1)


class SystemSampler:
    """`sample()` returns {cpu_pct, ram_pct, disk_pct, disk_path, net: {recv_bps, sent_bps}, disk_io: {read_bps,
    write_bps}} or raises SystemUnavailable.

    CPU is computed here from two cpu_times() readings, never with psutil.cpu_percent(interval=None): psutil 7 keeps
    that call's previous reading per thread, and the refresher runs each fetch on a new thread, so cpu_percent compared
    every reading with one taken microseconds earlier on the same thread and returned 0.0 or 100.0 (found 2026-11-14).
    The constructor primes it like V1 does: the first cpu_times() and counter readings with the clock reading, so the
    first sample() already has real rates and a real CPU figure.
    State only changes when a sample completes: after a failure the next rates simply cover the longer gap.
    sample() runs on a refresher daemon thread; a late one that finishes after a newer one is refused instead of
    moving the counters backwards (its clock reading is older than the stored one).
    """

    def __init__(self, psutil_module=psutil, clock=time.monotonic, path: str | None = None):
        self._psutil = psutil_module
        self._clock = clock
        self._path = path if path is not None else default_disk_path()
        self._lock = threading.Lock()
        self._net: tuple[float, float, float] | None = None  # (bytes_recv, bytes_sent, time) of the last reading
        self._disk: tuple[float, float, float] | None = None  # (read_bytes, write_bytes, time)
        self._cpu: tuple[float, float] | None = None  # (total, idle) CPU seconds of the last reading
        self._last_time = self._clock()
        self._last_reason: str | None = None
        try:  # priming is best effort: a failure here just means the first CPU figure is 0.0
            self._cpu = self._read_cpu()
        except Exception:  # noqa: BLE001
            logger.warning("system: priming cpu_times failed")
        self._net = self._read_pair("net_io_counters", "bytes_recv", "bytes_sent", self._last_time, quiet=True)
        self._disk = self._read_pair("disk_io_counters", "read_bytes", "write_bytes", self._last_time, quiet=True)

    def _read_pair(self, call: str, first: str, second: str, now: float, quiet: bool = False):
        """(first, second, now) from a psutil counters call, or None when psutil has no such counters."""
        try:
            counters = getattr(self._psutil, call)()
            if counters is None:
                return None
            return _number(getattr(counters, first)), _number(getattr(counters, second)), now
        except Exception as exc:  # noqa: BLE001
            if quiet:
                return None
            raise SystemUnavailable(f"{call}: {type(exc).__name__}") from None

    def _read_cpu(self) -> tuple[float, float]:
        """(total, idle) CPU seconds since boot, as psutil's own cpu_percent counts them: guest time is already inside
        user time on Linux, and iowait counts as idle."""
        fields = self._psutil.cpu_times()._asdict()
        values = {name: _number(value) for name, value in fields.items()}
        total = sum(value for name, value in values.items() if name not in ("guest", "guest_nice"))
        idle = values.get("idle", 0.0) + values.get("iowait", 0.0)
        return _number(total), _number(idle)

    @staticmethod
    def _cpu_percent(current: tuple[float, float], previous: tuple[float, float] | None) -> float:
        """Busy share of the CPU time between two readings; 0.0 with no previous reading or no time passed."""
        if previous is None:
            return 0.0
        total = current[0] - previous[0]
        if not total > 0:
            return 0.0
        busy = total - (current[1] - previous[1])
        try:
            return _percent(busy / total * 100.0)
        except (_BadReading, OverflowError):
            raise SystemUnavailable("cpu_times: OverflowError") from None

    def _step(self, what: str, fn):
        try:
            return fn()
        except SystemUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - never the exception's text: it can hold a path
            raise SystemUnavailable(f"{what}: {type(exc).__name__}") from None

    def sample(self) -> dict:
        try:
            result = self._sample()
        except SystemUnavailable as exc:
            reason = str(exc)
            if reason != self._last_reason:  # once per change of reason, not once per second
                logger.warning("system sample failed: %s", reason)
                self._last_reason = reason
            raise
        self._last_reason = None
        return result

    def _sample(self) -> dict:
        ps = self._psutil
        cpu_now = self._step("cpu_times", self._read_cpu)
        ram = self._step("virtual_memory", lambda: _percent(ps.virtual_memory().percent))
        disk = self._step("disk_usage", lambda: _percent(ps.disk_usage(self._path).percent))
        now = self._clock()
        net = self._read_pair("net_io_counters", "bytes_recv", "bytes_sent", now)
        disk_io = self._read_pair("disk_io_counters", "read_bytes", "write_bytes", now)
        with self._lock:  # compute from the stored readings and commit them together, or not at all
            if now < self._last_time:
                raise SystemUnavailable("sample: superseded by a newer one")
            cpu = self._cpu_percent(cpu_now, self._cpu)
            net_rates = self._rates(net, self._net)
            disk_rates = self._rates(disk_io, self._disk)
            self._last_time = now
            self._cpu = cpu_now
            if net is not None:  # no adapter: keep the old reading as it was
                self._net = net
            if disk_io is not None:
                self._disk = disk_io
        return {
            "cpu_pct": cpu,
            "ram_pct": ram,
            "disk_pct": disk,
            "disk_path": self._path,
            "net": {"recv_bps": net_rates[0], "sent_bps": net_rates[1]},
            "disk_io": {"read_bps": disk_rates[0], "write_bps": disk_rates[1]},
        }

    @staticmethod
    def _rates(current, previous) -> tuple[float, float]:
        if current is None or previous is None:
            return 0.0, 0.0
        try:
            elapsed = max(MIN_ELAPSED_S, current[2] - previous[2])
            return _rate(current[0], previous[0], elapsed), _rate(current[1], previous[1], elapsed)
        except (OverflowError, ZeroDivisionError):  # a counter so large its rate is not finite
            raise SystemUnavailable("rates: OverflowError") from None
