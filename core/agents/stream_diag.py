"""Stage 4 HC-lag: counters for the agents change notices (docs/briefs/s4-hc-lag-report.md).

The user's running app showed agents data fetched by the 15 s polls only, while the stream should have turned each store
change into a refetch within a second. These counters let ONE hand check say which hop drops the notices:

  * the server side, per /api/agents/stream connection (`StreamStats`): polls of the store, notices computed (the key
    changed) against notices written (the chunk was handed to the server and `send` returned), heartbeats, poll errors,
    how long a poll and a write took, and how late the loop woke up (a blocked event loop shows here);
  * the client side (`client_line`): the webview's own counts, posted by the app every 60 s to POST /api/agents/diag.

Both are logged as one `key=value` line per minute per side (tools/agents_stream_diag.py sums them). Counts, durations and
fixed labels only: never a run, a title, a path, an id from the store or a transcript byte.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

logger = logging.getLogger("server.agents.diag")

SUMMARY_EVERY_S = 60.0  # one summary line per open stream per minute, and one when it closes
SLOW_WRITE_S = 1.0  # a notice or ping whose send took longer than this is logged at once (the first per interval)
SLOW_POLL_S = 2.0  # likewise a store poll (threadpool wait + view lock + refresh)
LATE_WAKE_S = 1.0  # likewise a loop that woke up this much later than its sleep (a blocked event loop)
CLIENT_MIN_GAP_S = 20.0  # client reports closer than this are answered but not logged (several windows, a bug)

SERVER_PREFIX = "agents stream diag:"
CLIENT_PREFIX = "agents client diag:"

# The client's report: every field is a non-negative integer (bounded), and the set of fields is exact.
CLIENT_FIELDS = ("interval_s", "notices", "pings", "refetches", "deferred", "fetch_ok", "fetch_aborted", "fetch_failed",
                 "fetch_max_ms", "fetch_slow",
                 "opens", "errors", "tickets", "ticket_failures", "watchdog", "state")
CLIENT_MAX = 10**9
CLIENT_STATES = 4  # 0 connecting, 1 open, 2 closed, 3 no connection (between retries)


def client_line(value) -> str | None:
    """The log line for one client report, or None when the body is not exactly CLIENT_FIELDS of bounded integers."""
    if not isinstance(value, dict) or set(value) != set(CLIENT_FIELDS):
        return None
    for name in CLIENT_FIELDS:
        number = value[name]
        if type(number) is not int or not 0 <= number <= CLIENT_MAX:
            return None
    if value["state"] >= CLIENT_STATES:
        return None
    return CLIENT_PREFIX + " " + " ".join(f"{name}={value[name]}" for name in CLIENT_FIELDS)


def _s(seconds: float) -> str:
    return f"{seconds:.3f}"


class StreamStats:
    """One /api/agents/stream connection's counters. The per-interval counts and maxima start again after each summary;
    `open_s` and `conn` (a number counted per server start, never anything from the store) tie the lines together."""

    def __init__(self, conn: int, *, mono: Callable[[], float] = time.monotonic,
                 summary_every_s: float | None = None):
        self.conn = conn
        self.mono = mono
        self.summary_every_s = SUMMARY_EVERY_S if summary_every_s is None else summary_every_s
        self.opened = self.last_summary = mono()
        self.last_write: float | None = None
        self.totals = {"computed": 0, "written": 0}
        self._interval()

    def _interval(self) -> None:
        self.polls = self.computed = self.written = self.pings = self.errors = 0
        self.slow_writes = self.slow_polls = self.late_wakes = 0
        self.poll_max = self.write_max = self.late_max = 0.0

    # --- what the loop reports ------------------------------------------------------------------------------------------
    def opening(self) -> None:
        logger.info("%s conn=%d phase=open", SERVER_PREFIX, self.conn)

    def polled(self, seconds: float) -> None:
        self.polls += 1
        self.poll_max = max(self.poll_max, seconds)
        if seconds > SLOW_POLL_S:
            self.slow_polls += 1
            if self.slow_polls == 1:
                logger.warning("%s conn=%d slow poll %s s", SERVER_PREFIX, self.conn, _s(seconds))

    def poll_failed(self, exc: BaseException) -> None:
        self.errors += 1
        if self.errors == 1:  # the type only (an exception's text may hold a path)
            logger.warning("%s conn=%d poll failed (%s)", SERVER_PREFIX, self.conn, type(exc).__name__)

    def notice_due(self) -> None:
        self.computed += 1
        self.totals["computed"] += 1

    def wrote(self, seconds: float, *, notice: bool) -> None:
        if notice:
            self.written += 1
            self.totals["written"] += 1
        else:
            self.pings += 1
        self.last_write = self.mono()
        self.write_max = max(self.write_max, seconds)
        if seconds > SLOW_WRITE_S:
            self.slow_writes += 1
            if self.slow_writes == 1:
                logger.warning("%s conn=%d slow write %s s", SERVER_PREFIX, self.conn, _s(seconds))

    def woke(self, late_s: float) -> None:
        late_s = max(late_s, 0.0)
        self.late_max = max(self.late_max, late_s)
        if late_s > LATE_WAKE_S:
            self.late_wakes += 1
            if self.late_wakes == 1:
                logger.warning("%s conn=%d loop woke %s s late", SERVER_PREFIX, self.conn, _s(late_s))

    # --- the summary ----------------------------------------------------------------------------------------------------
    def line(self, phase: str) -> str:
        now = self.mono()
        ago = "none" if self.last_write is None else _s(now - self.last_write)
        return (f"{SERVER_PREFIX} conn={self.conn} phase={phase} open_s={now - self.opened:.0f} "
                f"interval_s={now - self.last_summary:.0f} polls={self.polls} poll_max_s={_s(self.poll_max)} "
                f"late_max_s={_s(self.late_max)} computed={self.computed} written={self.written} "
                f"write_max_s={_s(self.write_max)} slow_writes={self.slow_writes} pings={self.pings} "
                f"errors={self.errors} last_write_ago_s={ago} "
                f"total_computed={self.totals['computed']} total_written={self.totals['written']}")

    def maybe_summary(self) -> bool:
        if self.mono() - self.last_summary < self.summary_every_s:
            return False
        self.summary("periodic")
        return True

    def summary(self, phase: str) -> None:
        logger.info(self.line(phase))
        self.last_summary = self.mono()
        self._interval()
