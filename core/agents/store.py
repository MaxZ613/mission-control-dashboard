"""The event store: an append-only SQLite log of normalised, metadata-only events.

One writer (the collector, in a later step) and many readers (the dashboard backend), in WAL mode:
  * the writer holds one connection with a busy timeout and checkpoints (PASSIVE) now and then;
  * readers open `mode=ro`, run short statements (no transaction is held across calls) and get None, not an error, when
    the store does not exist yet;
  * `append(events, cursor)` is idempotent (UNIQUE(event_id), INSERT OR IGNORE) and commits the cursor in the SAME
    transaction as its events, so a crash can never advance the cursor past events that were not stored;
  * every event is validated against the schema (tags, enums, no content) on the way in.

Caps: prune() removes WHOLE runs only, oldest first, after writing a compact `run.summary` event (kept) for each. wipe()
empties the log and keeps the salt unless asked. Nothing here prints or logs event contents.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import schema
from .cursor import Cursor
from .paths import check_private as _check_private_dir
from .salt import Salt

DB_VERSION = 1
DEFAULT_MAX_BYTES = 500 * 1024 * 1024
DEFAULT_MAX_AGE_DAYS = 90
ROW_OVERHEAD = 120  # bytes a row costs beyond its body (indexes, row header): the cap counts logical size, not file size
ADAPTER = "1.0.0"

_DDL = """
CREATE TABLE events(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    run_id TEXT NOT NULL,
    root_run_id TEXT NOT NULL,
    agent_kind TEXT NOT NULL,
    schema_v INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX events_run ON events(run_id, seq);
CREATE INDEX events_ts ON events(ts);
-- an event's identity, time, type and payload never change; only its run attribution (run_id, root_run_id and the matching
-- keys inside body) and the null fields of a run.started can be corrected, by append() under fixed rules
CREATE TRIGGER events_append_only BEFORE UPDATE OF seq, event_id, ts, type, agent_kind, schema_v ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
-- ids of events that prune() removed: an event that comes back (a fork copy, a cursor reset) is not stored again, or the
-- run.summary that already counts it would count it twice
CREATE TABLE pruned_ids(event_id TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE cursors(
    cursor_id TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL,
    file_index TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    head_hash TEXT NOT NULL,
    head_len INTEGER NOT NULL,
    offset INTEGER NOT NULL,
    extra TEXT NOT NULL DEFAULT '{}',
    updated_ts TEXT NOT NULL
);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class StoreError(Exception):
    """A store problem. Messages never carry event data."""


# 5.2 DF-A: the answer to a refused carry; the collector sends it and server.py passes it to the page
CARRY_REFUSED = "The salt reset was refused: the loop history could not be carried over. Nothing was changed."


class CarryRefused(OSError):
    """5.2 DF-A final round: the loop carry failed before anything was wiped.

    Its own type so the wipe command answers "Nothing was changed" only for this
    failure, never for an OSError raised after the database commit."""


@dataclass(frozen=True)
class AppendResult:
    inserted: int
    duplicates: int  # events not inserted because they were already stored (or pruned)
    reassigned: int = 0  # of those: moved to the run whose claim wins
    filled: int = 0  # of those: a run.started that got its null fields filled
    suppressed: int = 0  # of those: pruned earlier (tombstoned)
    inserted_ids: tuple = ()  # event ids actually inserted, in order (A2: a live projection feeds exactly what is stored)


@dataclass(frozen=True)
class RunStat:
    run_id: str
    first_ts: str
    last_ts: str
    events: int
    bytes: int


@dataclass(frozen=True)
class PruneResult:
    runs: int
    events_deleted: int
    summaries_written: int


def claim(event: dict) -> tuple:
    """Who owns an event that several files carry: a run taken from the record's own sessionId beats one guessed from a
    file path, then the earliest timestamp, then the lowest run id. Lower wins. Independent of read order."""
    return (0 if event.get("attribution") == "record" else 1, event["ts"], event["run_id"])


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_ts(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


MIN_TS, MAX_TS = "2000-01-01T00:00:00.000Z", "2100-01-01T00:00:00.000Z"


def ms_to_ts(value) -> str | None:
    """An epoch-milliseconds integer (what the registry and the desktop index write) as a normalised ts, else None."""
    if type(value) is not int:
        return None
    try:
        ts = to_ts(datetime.fromtimestamp(value / 1000, timezone.utc))
    except (OverflowError, OSError, ValueError):
        return None
    return ts if MIN_TS <= ts <= MAX_TS else None


def select_prunable(runs: list[RunStat], *, now: datetime, max_age_days: float | None, max_bytes: int | None,
                    total_bytes: int) -> list[str]:
    """Which whole runs to prune, oldest first (by last event time): every run older than the age cap, then more of the
    oldest until the size cap holds. Pure, so the cap logic is testable without a database."""
    ordered = sorted(runs, key=lambda r: (r.last_ts, r.run_id))
    cutoff = to_ts(now - timedelta(days=max_age_days)) if max_age_days is not None else None
    chosen: list[str] = []
    remaining = total_bytes
    for run in ordered:
        too_old = cutoff is not None and run.last_ts < cutoff
        too_big = max_bytes is not None and remaining > max_bytes
        if too_old or too_big:
            chosen.append(run.run_id)
            remaining -= run.bytes
    return chosen


def summarize_events(events: list[dict]) -> dict:
    """The run.summary data for a run's events (a delta over exactly these events)."""
    totals = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    days: dict[str, list[int]] = {}
    tool_calls = errors = 0
    outcome, model = "unknown", None
    for event in sorted(events, key=lambda e: e["ts"]):
        data, etype = event["data"], event["type"]
        if etype == "usage":
            row = days.setdefault(event["ts"][:10], [0, 0, 0, 0])
            for index, key in enumerate(("input", "output", "cache_read", "cache_write")):
                totals[key] += data[key]
                row[index] += data[key]
            model = data["model"]
        elif etype == "tool.started":
            tool_calls += 1
        elif etype == "error":
            errors += 1
        elif etype == "run.ended":
            outcome = data["outcome"]
    day_rows = [[day, *vals] for day, vals in sorted(days.items())][-schema.MAX_DAYS:]
    return {"first_ts": min(e["ts"] for e in events), "events": len(events), **totals, "tool_calls": tool_calls,
            "errors": errors, "outcome": outcome, "model": model, "days": day_rows}


REWRITE_GEN = "rewrite_gen"  # meta key (A5, review S1)


def _bump_rewrite_gen(conn: sqlite3.Connection) -> None:
    """Inside the caller's transaction."""
    conn.execute("INSERT INTO meta(key, value) VALUES (?, '1') ON CONFLICT(key) DO UPDATE SET "
                 "value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)", (REWRITE_GEN,))


class _Queries:
    _conn: sqlite3.Connection

    def get_cursor(self, cursor_id: str) -> Cursor | None:
        row = self._conn.execute(
            "SELECT cursor_id, source_kind, file_index, size, mtime_ns, head_hash, head_len, offset, extra "
            "FROM cursors WHERE cursor_id = ?", (cursor_id,)).fetchone()
        if row is None:
            return None
        return Cursor(*row[:8], extra=json.loads(row[8]))

    def events(self, after_seq: int = 0, limit: int = 1000, run_id: str | None = None) -> list[tuple[int, dict]]:
        """Up to `limit` (seq, event) pairs with seq > after_seq, in seq order. One short statement."""
        sql, args = "SELECT seq, body FROM events WHERE seq > ?", [after_seq]
        if run_id is not None:
            sql, args = sql + " AND run_id = ?", args + [run_id]
        rows = self._conn.execute(sql + " ORDER BY seq LIMIT ?", args + [limit]).fetchall()
        return [(seq, json.loads(body)) for seq, body in rows]

    def event_by_id(self, event_id: str) -> dict | None:
        """C3: one event by its id (the table's unique key), or None. One short statement."""
        row = self._conn.execute("SELECT body FROM events WHERE event_id = ?", (event_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def iter_events(self, batch: int = 1000):
        after = 0
        while True:
            rows = self.events(after, batch)
            if not rows:
                return
            for _, event in rows:
                yield event
            after = rows[-1][0]

    def max_seq(self) -> int:
        return self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]

    def count(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    def meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def rewrite_gen(self) -> int:
        """A5 (review S1): goes up in the same transaction as any change to stored rows that keeps their seq (an A1
        fill-in or reassignment, an A5 replacement) and on a wipe. A reader that projects incrementally by seq must rebuild
        when it changes: max(seq) alone misses rewrites. 0 for a store that never had one."""
        return int(self.meta(REWRITE_GEN) or 0)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class StoreReader(_Queries):
    """A read-only connection for the dashboard backend. Use StoreReader.open(path): None means "no store yet"."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    @classmethod
    def open(cls, path: Path, *, busy_timeout_ms: int = 2000) -> "StoreReader | None":
        path = Path(path)
        try:
            if not path.is_file() or path.stat().st_size == 0:
                return None
        except OSError:
            return None
        conn = None
        try:
            conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=busy_timeout_ms / 1000,
                                   isolation_level=None)
            conn.execute("PRAGMA query_only = 1")
            version = conn.execute("SELECT value FROM meta WHERE key = 'db_version'").fetchone()
        except sqlite3.OperationalError:  # no -shm yet, locked at the wrong moment, tables not created yet
            if conn is not None:
                conn.close()
            return None
        except sqlite3.DatabaseError:
            if conn is not None:
                conn.close()
            raise StoreError("the store file is not a readable database") from None
        if version is None or int(version[0]) > DB_VERSION:
            conn.close()
            if version is None:
                return None
            raise StoreError("the store was written by a newer version")
        return cls(conn)


class Store(_Queries):
    """The single writer. `path` may be ':memory:' (tests, dry run). The salt must match the one the store was made with."""

    def __init__(self, path, salt: Salt, *, busy_timeout_ms: int = 5000, checkpoint_every: int = 200,
                 require_private: bool = False, acl_reader=None):
        self.salt = salt
        self.path = None if str(path) == ":memory:" else Path(path)
        self._checkpoint_every = checkpoint_every
        self._appends = 0
        if self.path is not None:
            if require_private:
                kwargs = {} if acl_reader is None else {"acl_reader": acl_reader}
                _check_private_dir(self.path, **kwargs)
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(":memory:" if self.path is None else str(self.path),
                                     timeout=busy_timeout_ms / 1000, isolation_level=None)
        try:
            self._init(busy_timeout_ms)
        except BaseException:
            self._conn.close()
            raise

    def _init(self, busy_timeout_ms: int) -> None:
        conn = self._conn
        conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
        fresh = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
        if fresh:
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")  # must precede the first table
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        if fresh:
            conn.executescript("BEGIN IMMEDIATE;" + _DDL + "COMMIT;")
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany("INSERT INTO meta(key, value) VALUES (?, ?)", [
                ("db_version", str(DB_VERSION)), ("store_id", schema.new_ulid()), ("salt_id", self.salt.salt_id)])
            conn.execute("COMMIT")
        else:
            version = self.meta("db_version")
            if version is None or int(version) > DB_VERSION:
                raise StoreError("unknown store version")
            self.salt.recover(self.meta("salt_id"))  # a rotation that committed but did not finish swapping its file
            if self.meta("salt_id") != self.salt.salt_id:
                raise StoreError("the store was made with a different salt")

    # --- writing ---------------------------------------------------------------------------------------------------
    def append(self, events: list[dict], cursor: Cursor | None = None, *, now: datetime | None = None) -> AppendResult:
        """Store the events and the cursor in ONE transaction. Re-appending an event is a no-op (counted as a duplicate).
        Every event is validated first: a schema violation rejects the whole batch and stores nothing."""
        for event in events:
            schema.validate_event(event)
        stamp = to_ts(now or utc_now())
        rows = [(e["event_id"], e["ts"], e["type"], e["run_id"], e["root_run_id"], e["agent"]["kind"], e["schema"],
                 json.dumps(e, separators=(",", ":"), sort_keys=True, ensure_ascii=True)) for e in events]
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            inserted = reassigned = filled = suppressed = 0
            inserted_ids = []
            for event, row in zip(events, rows):
                if conn.execute("SELECT 1 FROM pruned_ids WHERE event_id = ?", (row[0],)).fetchone():
                    suppressed += 1  # pruned earlier: its run.summary already counts it
                    continue
                added = conn.execute(
                    "INSERT OR IGNORE INTO events(event_id, ts, type, run_id, root_run_id, agent_kind, schema_v, body) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", row).rowcount
                inserted += added
                if added:
                    inserted_ids.append(row[0])
                if not added:
                    changed = self._reconcile(event)
                    reassigned += changed == "reassigned"
                    filled += changed in ("filled", "replaced")
                    # A5: a stored row changed in place, at the same seq; see rewrite_gen(). Not for "replaced": it keeps
                    # run, ts and type, the only fields a projection reads from a tool event, and it happens on most
                    # tool calls (the hook copy lands first), so bumping would make every reader rebuild each time
                    if changed is not None and changed != "replaced":
                        _bump_rewrite_gen(conn)
            if cursor is not None:
                conn.execute(
                    "INSERT INTO cursors(cursor_id, source_kind, file_index, size, mtime_ns, head_hash, head_len, offset,"
                    " extra, updated_ts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(cursor_id) DO UPDATE SET "
                    "source_kind=excluded.source_kind, file_index=excluded.file_index, size=excluded.size, "
                    "mtime_ns=excluded.mtime_ns, head_hash=excluded.head_hash, head_len=excluded.head_len, "
                    "offset=excluded.offset, extra=excluded.extra, updated_ts=excluded.updated_ts",
                    (cursor.cursor_id, cursor.source_kind, cursor.file_index, cursor.size, cursor.mtime_ns,
                     cursor.head_hash, cursor.head_len, cursor.offset, cursor.extra_json(), stamp))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        self._appends += 1
        if self._checkpoint_every and self._appends % self._checkpoint_every == 0:
            self.checkpoint()
        return AppendResult(inserted, len(rows) - inserted, reassigned, filled, suppressed, tuple(inserted_ids))

    def _reconcile(self, event: dict) -> str | None:
        """An event that is already stored came again. Two things can still improve the stored copy, nothing else:
        1. Attribution. The same message can sit in several files (a fork or resume copies records), each claiming its own
           run. The claim that wins is (record's own sessionId before a path guess, earliest ts, lowest run id), so the owner
           does not depend on which file was read first. If the new claim wins, the stored event moves to that run.
        2. A run.started written before its model or shape hash was known gets those null fields filled, once each."""
        conn = self._conn
        old = json.loads(conn.execute("SELECT body FROM events WHERE event_id = ?", (event["event_id"],)).fetchone()[0])
        if event["source"].get("auth") == "hook-token:claude" and event["run_id"] != old["run_id"]:
            return None  # A5: a hook event is a claim; it never moves a stored event to another run
        if old["source"].get("auth") == "hook-token:claude" and event["source"].get("auth") != "hook-token:claude" \
                and event["type"] in ("tool.started", "tool.ended"):
            # A5 (reviews R1, S1): a file source's copy of a tool event replaces a live hook claim whole (run, data,
            # source), so a claim stored first never keeps its poorer data. (Claims that aren't live have their own native
            # keys and never share an event_id; a run.started keeps the fill-in rule below.) The time, type and seq stay
            # (the table's append-only rule), and those are all a status projection reads from a tool event, so an
            # incremental projection and a rebuild agree; the run moving ("reassigned") needs the A1 rebuild.
            body = {**event, "ts": old["ts"]}
            schema.validate_event(body)
            conn.execute("UPDATE events SET run_id = ?, root_run_id = ?, body = ? WHERE event_id = ?",
                         (event["run_id"], event["root_run_id"],
                          json.dumps(body, separators=(",", ":"), sort_keys=True, ensure_ascii=True), event["event_id"]))
            return "replaced" if old["run_id"] == event["run_id"] else "reassigned"
        # only a claim for ANOTHER run can move an event: a second source of the same run's run.started (the registry
        # and the transcript both write it, A2) must fall through to the fill-in below, not count as a reassignment
        if event["run_id"] != old["run_id"] and claim(event) < claim(old):
            conn.execute(
                "UPDATE events SET run_id = ?, root_run_id = ?, body = json_set(body, '$.run_id', ?, '$.parent_run_id', ?, "
                "'$.root_run_id', ?, '$.link', ?, '$.attribution', ?) WHERE event_id = ?",
                (event["run_id"], event["root_run_id"], event["run_id"], event["parent_run_id"], event["root_run_id"],
                 event["link"], event["attribution"], event["event_id"]))
            return "reassigned"
        if event["type"] == "run.started" and old["run_id"] == event["run_id"]:
            gaps = {k: v for k, v in event["data"].items() if v is not None and old["data"].get(k) is None}
            if gaps:
                old["data"].update(gaps)
                schema.validate_event(old)
                conn.execute("UPDATE events SET body = ? WHERE event_id = ?",
                             (json.dumps(old, separators=(",", ":"), sort_keys=True, ensure_ascii=True), event["event_id"]))
                return "filled"
        # A6 (review S3): a re-read usage event fills the optional fields a later adapter version adds (absent or null in
        # the stored copy), once each; an existing value is never changed
        if event["type"] == "usage":
            gaps = {k: event["data"][k] for k in schema.USAGE_FILL_FIELDS
                    if event["data"].get(k) is not None and old["data"].get(k) is None}
            if gaps:
                old["data"].update(gaps)
                schema.validate_event(old)
                conn.execute("UPDATE events SET body = ? WHERE event_id = ?",
                             (json.dumps(old, separators=(",", ":"), sort_keys=True, ensure_ascii=True), event["event_id"]))
                return "filled"
        return None

    def checkpoint(self, mode: str = "PASSIVE") -> None:
        if self.path is not None:
            self._conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchall()

    # --- caps and wipe -----------------------------------------------------------------------------------------------
    def run_stats(self) -> list[RunStat]:
        rows = self._conn.execute(
            "SELECT run_id, MIN(ts), MAX(ts), COUNT(*), SUM(LENGTH(body) + ?) FROM events "
            "WHERE type != 'run.summary' GROUP BY run_id", (ROW_OVERHEAD,)).fetchall()
        return [RunStat(*row) for row in rows]

    def logical_bytes(self) -> int:
        return self._conn.execute("SELECT COALESCE(SUM(LENGTH(body) + ?), 0) FROM events", (ROW_OVERHEAD,)).fetchone()[0]

    def prune(self, *, max_bytes: int | None = DEFAULT_MAX_BYTES, max_age_days: float | None = DEFAULT_MAX_AGE_DAYS,
              now: datetime | None = None) -> PruneResult:
        """Remove whole runs (oldest first) past the age cap, then past the size cap, writing a kept run.summary for each
        first. All in one transaction."""
        now = now or utc_now()
        chosen = select_prunable(self.run_stats(), now=now, max_age_days=max_age_days, max_bytes=max_bytes,
                                 total_bytes=self.logical_bytes())
        if not chosen:
            return PruneResult(0, 0, 0)
        conn = self._conn
        deleted = 0
        conn.execute("BEGIN IMMEDIATE")
        try:
            for run_id in chosen:
                rows = conn.execute(
                    "SELECT seq, body FROM events WHERE run_id = ? AND type != 'run.summary' ORDER BY seq", (run_id,)).fetchall()
                events = [json.loads(body) for _, body in rows]
                summary = self._summary_event(run_id, events, rows[-1][0], now)
                conn.execute("INSERT OR IGNORE INTO pruned_ids SELECT event_id FROM events WHERE run_id = ? "
                             "AND type != 'run.summary'", (run_id,))
                conn.execute(
                    "INSERT OR IGNORE INTO events(event_id, ts, type, run_id, root_run_id, agent_kind, schema_v, body) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (summary["event_id"], summary["ts"], summary["type"], summary["run_id"], summary["root_run_id"],
                     summary["agent"]["kind"], summary["schema"],
                     json.dumps(summary, separators=(",", ":"), sort_keys=True, ensure_ascii=True)))
                deleted += conn.execute("DELETE FROM events WHERE run_id = ? AND type != 'run.summary'", (run_id,)).rowcount
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        self._shrink()
        return PruneResult(len(chosen), deleted, len(chosen))

    def _summary_event(self, run_id: str, events: list[dict], through_seq: int, now: datetime) -> dict:
        first = next((e for e in events if e["type"] == "run.started"), events[0])
        index = self._conn.execute("SELECT COUNT(*) FROM events WHERE run_id = ? AND type = 'run.summary'",
                                   (run_id,)).fetchone()[0]
        data = {**summarize_events(events), "replaces_through_seq": through_seq}
        return schema.build_event(
            "run.summary", agent_kind=first["agent"]["kind"], native_key=f"{run_id}:{index}",
            ts=max(e["ts"] for e in events), observed_ts=to_ts(now), run_id=run_id, data=data,
            source_kind="store.prune", adapter_version=ADAPTER, parent_run_id=first["parent_run_id"],
            root_run_id=first["root_run_id"], link=first["link"], auth="internal",
            agent_version=first["agent"]["version"], entrypoint=first["agent"]["entrypoint"])

    def wipe(self, *, include_salt: bool = False, reset_cursors: bool = False,
             carry: Callable[[Callable[[str], str]], object] | None = None) -> None:
        """Delete every event. The salt survives unless include_salt (then it is replaced: old hashes become unlinkable).
        Cursors survive by default, so the collector does not re-ingest the still-present transcripts the user just wiped.
        5.2 DF-A (security 2a): with include_salt, `carry` (the launcher's carry_salt) is called with the NEW salt's hash
        once that salt is made and before anything is deleted; if it raises, nothing is wiped and the old salt stays (the
        error goes on to the caller, which refuses the wipe). If the carry worked but the commit then fails, the links it
        saved name ids of a salt that never came into force (unused, harmless: they only ever raise a count)."""
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        rotating = False
        try:
            if include_salt:
                rotating = True
                new_id = self.salt.prepare_rotation()  # the new salt waits in a side file...
                if carry is not None:  # ...the loop repos' ids are linked to their new ids first (all or nothing)
                    try:
                        carry(self.salt.pending_hash)
                    except OSError as error:  # DF-A final round: only this failure means "nothing was changed"
                        raise CarryRefused(str(error)) from error
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM pruned_ids")
            _bump_rewrite_gen(conn)  # A5 (review S1): seq keeps counting up, so a reader by seq can't see the rows go
            if reset_cursors:
                conn.execute("DELETE FROM cursors")
            if rotating:
                conn.execute("UPDATE meta SET value = ? WHERE key = 'salt_id'", (new_id,))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            if rotating:
                self.salt.abort_rotation()  # the database kept the old salt id: the old salt file stays in force
            raise
        if rotating:
            self.salt.commit_rotation()  # ...and is swapped in only after the commit (Store.__init__ finishes it after a crash)
        self._shrink()

    def _shrink(self) -> None:
        self._conn.execute("PRAGMA incremental_vacuum").fetchall()
        self.checkpoint("TRUNCATE")

