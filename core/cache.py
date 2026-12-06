"""Thread-safe cache for the V2 backend, plus the pure merge for finance results.

Framework-free: no FastAPI, no asyncio. server.py's Refresher writes to it from the
event loop while worker threads and request handlers may read it.
"""

import copy
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone


logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class CacheEntry:
    data: dict | None  # last good data (None = never succeeded)
    fetched_at: datetime | None  # UTC, time of the last successful fetch
    stale: bool
    error: str | None  # reason for the most recent failure; None after a success


def to_iso(dt: datetime | None) -> str | None:
    """ISO-8601 UTC with a trailing "Z", e.g. "2026-11-12T22:40:00Z". Naive datetimes are rejected."""
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("to_iso needs a timezone-aware datetime")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class Cache:
    """Thread-safe store. Every write (success, partial, failure) bumps that key's version, and then
    calls `on_change(key, version)` after the lock is released, so a callback may read the cache.
    The callback may run on any thread; an exception in it is logged and never breaks the write."""

    def __init__(
        self,
        clock: Callable[[], datetime] = utc_now,
        on_change: Callable[[str, int], None] | None = None,
    ):
        self._clock = clock
        self._on_change = on_change
        self._lock = threading.Lock()
        self._entries: dict[str, CacheEntry] = {}
        self._versions: dict[str, int] = {}

    def version(self, key: str) -> int:
        """How many writes this key has had (0 = never written)."""
        with self._lock:
            return self._versions.get(key, 0)

    def get_versioned(self, key: str) -> tuple[CacheEntry | None, int]:
        """The entry (a deep copy) and the version it was written at, read together."""
        with self._lock:
            entry = self._entries.get(key)
            return (copy.deepcopy(entry) if entry is not None else None), self._versions.get(key, 0)

    def _write(self, key: str, build: Callable[[CacheEntry | None], CacheEntry | None]) -> CacheEntry | None:
        """Build the new entry from the previous one, store it and bump the version, all under the
        lock; then notify with the lock released. `build` may return None: nothing is written."""
        with self._lock:
            entry = build(self._entries.get(key))
            if entry is None:
                return None
            self._entries[key] = entry
            version = self._versions.get(key, 0) + 1
            self._versions[key] = version
            result = copy.deepcopy(entry)
        if self._on_change is not None:
            try:
                self._on_change(key, version)
            except Exception:
                logger.exception("cache change callback failed for %s", key)
        return result

    def get(self, key: str) -> CacheEntry | None:
        """Return a deep copy of the entry, so callers cannot change what is cached."""
        with self._lock:
            entry = self._entries.get(key)
            return copy.deepcopy(entry) if entry is not None else None

    def set_success(self, key: str, data: dict) -> CacheEntry:
        return self.set_partial(key, data, None)

    def set_partial(self, key: str, data: dict, error: str | None) -> CacheEntry:
        """Store new data. stale is True exactly when error is given (some part is stale)."""
        return self._write(
            key,
            lambda previous: CacheEntry(
                data=copy.deepcopy(data), fetched_at=self._clock(), stale=error is not None, error=error
            ),
        )

    def set_failure(self, key: str, error: str, data: dict | None = None) -> CacheEntry:
        """Mark stale and record the error. Keeps the last good fetched_at, and the last good
        data unless `data` is given (e.g. the same data with its tickers flagged stale)."""

        def build(previous: CacheEntry | None) -> CacheEntry:
            if data is not None:
                kept = copy.deepcopy(data)
            else:
                kept = previous.data if previous else None
            return CacheEntry(
                data=kept, fetched_at=previous.fetched_at if previous else None, stale=True, error=error
            )

        return self._write(key, build)

    def invalidate(self, key: str, error: str) -> bool:
        """Forget the data of a key that exists (its settings changed, so what is cached belongs to the old ones): no data,
        no fetched_at, stale with `error`. The version is bumped, so a stream tells its clients. False if there was no entry."""
        with self._lock:
            if key not in self._entries:
                return False
        self._write(key, lambda previous: CacheEntry(data=None, fetched_at=None, stale=True, error=error))
        return True

    def update_data(self, key: str, change: Callable[[dict], dict]) -> bool:
        """Replace the data of an entry that has some with `change(copy of the data)`, keeping fetched_at, stale and error
        (a union change adjusts what a payload lists without it being a new fetch). The version is bumped, so a stream
        tells its clients. False (nothing written) when there is no entry or it has no data."""
        return (
            self._write(
                key,
                lambda previous: CacheEntry(
                    data=change(copy.deepcopy(previous.data)), fetched_at=previous.fetched_at, stale=previous.stale, error=previous.error
                )
                if previous is not None and previous.data is not None
                else None,
            )
            is not None
        )

    def discard(self, key: str) -> bool:
        """Forget a key altogether (its entry and its version): for keys that are not streamed, such as the per-place weather
        entries of a place that is no longer fetched. False if there was no entry."""
        with self._lock:
            if key not in self._entries:
                return False
            del self._entries[key]
            self._versions.pop(key, None)
            return True

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._entries)


def merge_finance(previous: dict | None, result: dict, now: datetime) -> dict | None:
    """Merge one get_finance() result into the last stored finance data. Pure.

    Returns {"tickers": {sym: {**payload, "stale", "fetched_at", "error"}},
             "unavailable": {sym: reason}}, or None when no symbol has data.
    `unavailable` lists symbols that have failed and never succeeded; an entry is
    dropped as soon as the symbol succeeds.
    """
    tickers: dict[str, dict] = copy.deepcopy(previous["tickers"]) if previous else {}
    unavailable: dict[str, str] = dict(previous.get("unavailable", {})) if previous else {}

    for symbol, reason in result.get("errors", {}).items():
        if symbol in tickers:  # keep the old payload and its fetched_at
            tickers[symbol]["stale"] = True
            tickers[symbol]["error"] = reason
        else:  # never succeeded: no entry, but remember why
            unavailable[symbol] = reason

    now_iso = to_iso(now)
    for symbol, payload in result.get("tickers", {}).items():
        tickers[symbol] = {**copy.deepcopy(payload), "stale": False, "fetched_at": now_iso, "error": None}
        unavailable.pop(symbol, None)

    return {"tickers": tickers, "unavailable": unavailable} if tickers else None
