"""Claude Code session registry adapter: ~/.claude/sessions/*.json -> live status OBSERVATIONS.

Claude Code keeps one small JSON file per live interactive process (`<pid>.json`) and rewrites it on every status change. This
adapter polls that folder (the collector calls it every ~1.5 s):

  * Read scope: ONLY `sessions/<name>.json` (SCOPE_RX). The `<pid>.<hash>.key` file next to each one is a peer-messaging
    secret and is never opened (its name cannot match), and nothing else under ~/.claude is listed or opened. Every open goes
    through _open(), which re-checks the scope, refuses links and shares DELETE (adapters/_fileio). Open, read, close: no
    handle is ever held. Files over MAX_BYTES are skipped (counted).
  * Allowlist (ALLOWED, X§9.1): pid, sessionId, status, waitingFor, kind, entrypoint, version, startedAt, updatedAt,
    statusUpdatedAt, procStart. Every other key (name, formerNames, cwd, messagingSocketPath, hostSessionId, ...) is dropped
    in memory, counted, never stored or logged. No path read from the file is ever opened.
  * Liveness: winsec.is_alive(pid, procStart): the process exists, has not exited and was created at exactly procStart (a
    FILETIME). A stale file whose pid is dead, or whose pid was reused, is NOT running.
  * Events (all deterministic ids, so re-polling an unchanged file adds nothing; the store's UNIQUE(event_id) drops them):
      - run.started: the same run id rule as the transcript adapter (make_run_id("claude-code", sessionId)), so both sources
        land on one run; the store fills the transcript's null fields (pid, session_kind) or the other way round.
      - run.status: an observation (status, waiting_for) at ts = statusUpdatedAt, emitted on every poll while the process is
        alive (idempotent). Re-emitting the current state on every poll also restores it after a wipe.
      - when an instance (pid + procStart) is no longer alive, or its file is gone: one run.status `ended` observation and
        one run.ended (outcome `unknown`: the registry never says success or failure) keyed run_id:pid:procStart, so a run
        resumed later in another process can end again.
  * State (in the store, in a cursor row committed with the events): the live instances {run_id: pid, procStart, file key}
    and the instances already ended. Only ids, pids and FILETIME numbers: no names, no paths (the file key is a salted hash).
"""

import json
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from .. import schema, winsec
from ..cursor import Cursor
from ..redact import VERSION as REDACTION_VERSION
from ..salt import Salt
from ..sanitize import Sanitizer
from ..store import ms_to_ts, to_ts, utc_now
from . import _fileio

log = logging.getLogger("core.agents.adapters.claude_registry")

SOURCE_KIND = "claude.registry"
AGENT_KIND = "claude-code"
ADAPTER_VERSION = "1.0.0"
MAX_BYTES = 64 * 1024
MAX_FILES = 256  # more registry files than this is not a registry: the rest are skipped (counted)
MAX_ENDED = 256  # instances remembered as ended (only to avoid re-emitting; the ids are deterministic anyway)
MISSES_TO_END = 2  # a live run's file must be missing this many polls in a row (or its process gone) to end it (S1)
RACY_S = 2.0  # a cached read is not trusted while the file's mtime is this recent (same-size rewrites, S6)
REREAD_S = 10.0  # ...and every file is re-read at least this often anyway

SCOPE_RX = re.compile(r"sessions/[A-Za-z0-9_.-]{1,80}\.json")  # fullmatch; a .key file can never match
NAME_RX = re.compile(r"[A-Za-z0-9_.-]{1,80}\.json")
ALLOWED = frozenset({"pid", "sessionId", "status", "waitingFor", "kind", "entrypoint", "version", "startedAt", "updatedAt",
                     "statusUpdatedAt", "procStart"})

# the mapping table (brief, step 3): registry status -> schema status; while "waiting", waitingFor decides
STATUS_MAP = {"busy": "working", "idle": "idle"}
WAITING_MAP = {"permission prompt": "waiting_approval", "sandbox request": "waiting_approval",
               "worker request": "waiting_approval", "input needed": "waiting_input", "dialog open": "waiting_input"}


def map_status(status, waiting_for) -> tuple[str, str | None]:
    """(schema status, waiting_for enum value or None). Anything not in the table is ("unknown", None)."""
    if not isinstance(status, str) or (waiting_for is not None and not isinstance(waiting_for, str)):
        return "unknown", None
    if status in STATUS_MAP:
        return STATUS_MAP[status], None
    if status == "waiting" and waiting_for in WAITING_MAP:
        return WAITING_MAP[waiting_for], waiting_for
    return "unknown", None


def scope_ok(rel: str) -> bool:
    return bool(SCOPE_RX.fullmatch(rel))


@dataclass
class Batch:
    events: list
    cursor: Cursor | None


@dataclass
class Stats:
    """Counts only; no key is ever taken from the data."""
    polls: int = 0
    listing_errors: int = 0  # the sessions folder could not be listed: the poll was skipped (S1), nothing ended
    source_absent: int = 0  # no sessions folder at all
    files_seen: int = 0
    files_read: int = 0
    unchanged_files: int = 0  # trusted from the stat cache: not reopened
    skipped_large: int = 0
    skipped_extra: int = 0
    hardlinked: int = 0  # a registry file with more than one link is refused (S9a)
    malformed: int = 0
    vanished: int = 0  # listed, then gone before it could be opened
    read_errors: int = 0
    scope_violations: int = 0
    dropped_fields: int = 0
    invalid_entries: int = 0  # no valid sessionId / pid
    unknown_status: int = 0
    not_alive: int = 0
    # why an instance was not alive, by FIXED reason (gone, exited, start_mismatch, bad_proc_start, no_proc_start): a
    # vendor change to procStart shows up here (every live run ending at once with start_mismatch / no_proc_start)
    not_alive_by: Counter = field(default_factory=Counter)
    bad_ts: int = 0
    duplicate_sessions: int = 0
    missed_once: int = 0  # a live run's file was missing for one poll while its process lived: kept (S1)
    ended: int = 0
    reopened: int = 0
    loop_processes: int = 0  # C9: distinct processes filed under a loop because a running eval started them
    launch_sessions: int = 0  # (display fix round) distinct launched processes whose file named the resumed session
    events: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)  # by exception class name

    def as_counts(self, sanitizer: Sanitizer | None = None) -> dict[str, int]:
        out = {k: v for k, v in vars(self).items() if isinstance(v, int)}
        out.update({f"events.{k}": v for k, v in sorted(self.events.items())})
        out.update({f"errors.{k}": v for k, v in sorted(self.errors.items())})
        out.update({f"not_alive_by.{k}": v for k, v in sorted(self.not_alive_by.items())})
        if sanitizer is not None:
            out["other_values"] = sanitizer.other
            out["redaction_hits"] = sanitizer.hits
        return out


@dataclass
class _Entry:
    run_id: str
    session_id: str
    pid: int
    proc_start: str | None  # digits, or None when missing/invalid (then never alive)
    file_key: str
    status: str
    waiting_for: str | None
    kind: str | None
    entrypoint: str | None
    version: str | None
    started_ts: str | None
    status_ts: str | None
    last_ts: str | None  # the latest of the file's own timestamps


class ClaudeRegistryAdapter:
    def __init__(self, root: Path, salt: Salt, *, clock=utc_now, liveness=None, max_bytes: int = MAX_BYTES,
                 wall=time.time, mono=time.monotonic, agent_kind: str = AGENT_KIND, root_key: str | None = None,
                 chain: tuple = ()):
        self.root = Path(root)  # the .claude folder (injectable; tests use a temp tree)
        # A3d: an agent-mode session root of the enterprise install has its own agent kind (claude-code-3p), a key that is
        # part of its state cursor and file keys (two roots never share them), and a folder chain re-checked before each
        # listing (a link or junction anywhere: nothing is listed). The main root: key None, ids exactly as before.
        self.agent_kind = agent_kind
        self.root_key = root_key
        self.chain = tuple(chain)
        self.salt = salt
        self.clock = clock
        self.liveness = liveness or winsec.liveness  # returns "alive" or a fixed reason (a bool is accepted from fakes)
        self.max_bytes = max_bytes
        self.wall, self.mono = wall, mono  # for the stat cache's racy-mtime and re-read rules
        self.sanitizer = Sanitizer(salt)
        self.stats = Stats()
        self.state_id = salt.cursor_id(self._keyed("state"))
        # ids of the events yielded by the previous poll: an unchanged registry yields nothing, so the store is not written
        # every 1.5 s. In memory only; forget_emitted() (after a wipe) makes the next poll re-emit the current state of
        # LIVE instances (ended instances stay ended: they are in the persisted state, which a wipe keeps).
        self._emitted: set[str] = set()
        self._read_cache: dict[str, tuple] = {}  # file name -> (stat signature, allowlisted record, read at); memory only
        self.live_run_ids: frozenset = frozenset()  # after each poll: the runs with a live instance (for the collector)
        # (display fix round) owned_session(pid, proc_start, named) -> the session id Mission Control's launcher gave the
        # resume it started with exactly that pid and creation time, when the file `named` the session it resumed; else
        # None (the collector wires the launcher's answer in)
        self.owned_session = None
        self._aliased: set = set()  # (pid, proc_start) of the processes counted in stats.launch_sessions (bounded)
        # C9: loop_of_process(pid, proc_start) -> the loop run whose running eval started that exact process (directly or
        # a few levels up), else None (the collector wires the launcher's loop wiring in). The grader's `claude -p` calls
        # run no hooks, so this is how their rows are filed under the loop. Asked ONCE per process (pid, proc_start), at
        # its first run.started: that event's id is the same on every poll, so only the first one is stored and the link
        # must be right then (the eval that started the process is running while its call runs). Memory only, bounded.
        # Only the main registry is wired (collector.wire_owned_sessions): the loop starts the user's own claude, whose
        # registry is the main one, never an enterprise root's.
        self.loop_of_process = None
        self._loop_cache: dict = {}  # (pid, proc_start) -> loop run id | None

    def forget_emitted(self) -> None:
        self._emitted = set()

    def _keyed(self, name: str) -> str:
        """What a state or file key is derived from: as before A3d for the main root, with the root key otherwise."""
        return f"{SOURCE_KIND}:{name}" if self.root_key is None else f"{SOURCE_KIND}:{self.root_key}:{name}"

    # --- reading -----------------------------------------------------------------------------------------------------------
    def discover(self) -> list[tuple[str, str]] | None:
        """[(name, path)] of the registry files: regular files named <name>.json directly in sessions/. Nothing else.
        None when the folder exists but cannot be listed: the caller skips the poll instead of ending every run (S1)."""
        found = []
        folder = self.root / "sessions"
        if self.chain and not _fileio.chain_ok(self.chain):  # A3d: the root is gone or has a link on it: nothing to list
            self.stats.source_absent += 1
            return []
        try:
            if _fileio.is_link(os.lstat(folder)):  # a junction or link planted as the sessions folder is not followed
                self.stats.scope_violations += 1
                return []
            with os.scandir(folder) as it:
                entries = sorted(it, key=lambda e: e.name)
        except FileNotFoundError:
            self.stats.source_absent += 1
            return []
        except OSError as error:
            log.warning("registry listing error: %s", type(error).__name__)
            return None
        for entry in entries:
            if not NAME_RX.fullmatch(entry.name):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            found.append((entry.name, entry.path))
        if len(found) > MAX_FILES:
            self.stats.skipped_extra += len(found) - MAX_FILES
            found = found[:MAX_FILES]
        return found

    def _open(self, rel: str, path):
        if not scope_ok(rel):  # defence in depth: discover() already guarantees this
            self.stats.scope_violations += 1
            raise PermissionError("outside the read scope")
        _fileio.lstat_file(path)  # refuses links and non-files
        return _fileio.open_shared_read(path)

    def _cached(self, name: str, signature: tuple, mtime_ns: int):
        """The cached record if it can be trusted: same stat signature, an mtime older than RACY_S (a same-size rewrite in
        the same clock tick keeps the signature: the racy-git rule) and read less than REREAD_S ago (S6)."""
        cached = self._read_cache.get(name)
        if cached is None or cached[0] != signature:
            return None
        if self.wall() - mtime_ns / 1e9 < RACY_S or self.mono() - cached[2] >= REREAD_S:
            return None
        return cached[1]

    def _read(self, name: str, path) -> dict | None:
        rel = f"sessions/{name}"
        try:
            before = _fileio.lstat_file(path)
            if before.st_nlink > 1:  # a hard link: another name for some other file (S9a)
                self.stats.hardlinked += 1
                return None
            if before.st_size > self.max_bytes:
                self.stats.skipped_large += 1
                return None
            signature = (before.st_size, before.st_mtime_ns, before.st_dev, before.st_ino)
            cached = self._cached(name, signature, before.st_mtime_ns)
            if cached is not None:  # unchanged: no open, no parse (liveness is still checked)
                self.stats.unchanged_files += 1
                return dict(cached)
            with self._open(rel, path) as handle:
                raw = handle.read(self.max_bytes + 1)
        except FileNotFoundError:
            self.stats.vanished += 1
            return None
        except OSError as error:
            self.stats.read_errors += 1
            log.warning("registry read error: %s", type(error).__name__)
            return None
        if len(raw) > self.max_bytes:  # grew between the stat and the read
            self.stats.skipped_large += 1
            return None
        self.stats.files_read += 1
        try:
            doc = json.loads(raw, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            self.stats.malformed += 1
            return None
        if not isinstance(doc, dict):
            self.stats.malformed += 1
            return None
        self.stats.dropped_fields += sum(1 for key in doc if key not in ALLOWED)
        kept = {key: doc[key] for key in ALLOWED if key in doc}  # the rest (titles, cwd, the pipe path) is dropped HERE
        del doc
        self._read_cache[name] = (signature, dict(kept), self.mono())  # allowlisted values only
        return kept

    def _entry(self, name: str, rec: dict) -> _Entry | None:
        san = self.sanitizer
        sid = rec.get("sessionId")
        sid = sid.lower() if isinstance(sid, str) else None
        pid = rec.get("pid")
        if sid is None or not schema.UUID_RX.fullmatch(sid) or type(pid) is not int or not 0 < pid < 2 ** 32:
            self.stats.invalid_entries += 1
            return None
        status, waiting_for = map_status(rec.get("status"), rec.get("waitingFor"))
        if status == "unknown":
            self.stats.unknown_status += 1
            san.count_other("status")
        proc = winsec.parse_proc_start(rec.get("procStart"))
        owned = self._owned(pid, proc, sid)
        if owned is not None and owned != sid:
            # a resume the launcher started (pid AND creation time match) whose file names the session it RESUMED is the
            # launch's own (forked) session: one run, not the earlier launch's run reopened (second review M1: any other
            # id is what the CLI really runs under, and is left alone)
            if (pid, proc) not in self._aliased:
                if len(self._aliased) >= MAX_ENDED:
                    self._aliased.clear()  # (a count for the health page only)
                self._aliased.add((pid, proc))
                self.stats.launch_sessions += 1
            sid = owned
        stamps = [ms_to_ts(rec.get(k)) for k in ("startedAt", "updatedAt", "statusUpdatedAt")]
        valid = [s for s in stamps if s]
        status_ts = stamps[2] or stamps[1] or stamps[0]
        if status_ts is None:
            self.stats.bad_ts += 1
        return _Entry(
            run_id=schema.make_run_id(self.agent_kind, sid), session_id=sid, pid=pid,
            proc_start=None if proc is None else str(proc),
            file_key=self.salt.cursor_id(self._keyed(name)), status=status, waiting_for=waiting_for,
            kind=san.enum(rec.get("kind"), schema.SESSION_KIND, "session_kind"),
            entrypoint=san.enum(rec.get("entrypoint"), schema.ENTRYPOINT, "agent.entrypoint"),
            version=san.text(rec.get("version"), schema.VERSION_RX, "agent.version"),
            started_ts=stamps[0], status_ts=status_ts, last_ts=max(valid) if valid else None)

    def _owned(self, pid: int, proc: int | None, named: str) -> str | None:
        """The launcher's session for this exact process naming `named`, or None (no lookup, no creation time, not a
        resume naming its resumed session, a bad answer)."""
        if self.owned_session is None or proc is None:
            return None
        try:
            found = self.owned_session(pid, proc, named)
        except Exception:  # noqa: BLE001 - the registry never fails on the launcher's account
            return None
        return found if isinstance(found, str) and schema.UUID_RX.fullmatch(found) else None

    # --- polling -------------------------------------------------------------------------------------------------------------
    def poll(self, get_cursor, *, force_flush: bool = False):
        """Yield at most ONE Batch(events, state cursor) per poll; the caller stores it atomically (store.append). Nothing is
        yielded when nothing changed since the previous poll, or when the folder could not be listed."""
        self.stats.polls += 1
        try:
            batch = self._poll(get_cursor)
        except Exception as error:  # a bug must not stop the collector: count the TYPE only
            self.stats.errors[type(error).__name__] += 1
            log.warning("registry poll error: %s", type(error).__name__)
            return
        if batch.events or batch.cursor is not None:
            yield batch

    def _poll(self, get_cursor) -> Batch:
        listing = self.discover()
        if listing is None:  # S1: a failed listing says nothing about the sessions: skip the poll, end nothing
            self.stats.listing_errors += 1
            return Batch([], None)
        cur = get_cursor(self.state_id)
        state = dict(cur.extra) if cur else {}
        live: dict = {k: dict(v) for k, v in (state.get("live") or {}).items()}
        ended: list = list(state.get("ended") or [])
        now = to_ts(self.clock())
        present_keys, read_keys = set(), set()
        by_run: dict[str, list[_Entry]] = {}
        for name, path in listing:
            self.stats.files_seen += 1
            file_key = self.salt.cursor_id(self._keyed(name))
            present_keys.add(file_key)
            rec = self._read(name, path)
            entry = self._entry(name, rec) if rec is not None else None
            if entry is not None:
                read_keys.add(file_key)
                by_run.setdefault(entry.run_id, []).append(entry)
        events: list[dict] = []
        seen_runs = set()
        for run_id, entries in sorted(by_run.items()):
            if len(entries) > 1:
                self.stats.duplicate_sessions += len(entries) - 1
            alive = {id(e): self._alive(e.pid, e.proc_start) for e in entries}
            # the live instance wins; among several live ones the NEWEST process (S9c: deterministic, never alternating)
            entry = max(entries, key=lambda e: (alive[id(e)], int(e.proc_start or 0), e.last_ts or "", e.pid))
            seen_runs.add(run_id)
            instance = f"{run_id}:{entry.pid}:{entry.proc_start or '-'}"
            known = live.get(run_id)
            if alive[id(entry)]:
                events += self._started(entry, now)
                new_instance = known is None or (known.get("pid"), known.get("ps")) != (entry.pid, entry.proc_start)
                prior_end = any(i.startswith(run_id + ":") for i in ended)
                if instance in ended or (new_instance and prior_end):
                    # S2: an instance ended by a blip (a missed file, a failed liveness read) is back, or the run resumed
                    # in a new process after an earlier one ended. Its file's statusUpdatedAt can be OLDER than the end we
                    # observed, so the reopening is observed at max(now, statusUpdatedAt), or the run would stay "ended"
                    if instance in ended:
                        ended.remove(instance)
                    self.stats.reopened += 1
                    events.append(self._status(entry, entry.status, entry.waiting_for, max(now, entry.status_ts or now),
                                               "reopened"))
                if entry.status_ts is not None:
                    events.append(self._status(entry, entry.status, entry.waiting_for, entry.status_ts, None))
                live[run_id] = {"pid": entry.pid, "ps": entry.proc_start, "f": entry.file_key, "seen": True, "miss": 0}
                continue
            if instance in ended:  # S4: an ended instance stays ended, even after a wipe (no run.started either)
                live.pop(run_id, None)
                continue
            # seen alive before: it died just now; never seen alive (a stale file at start-up): it ended at its last write
            same = known is not None and known.get("pid") == entry.pid and known.get("ps") == entry.proc_start
            if not (same and known.get("seen")):
                events += self._started(entry, now)  # history: the run existed
            ts = now if same and known.get("seen") else (entry.last_ts or now)
            events += self._end(entry.run_id, instance, ts, "process_dead", entry.pid)
            ended.append(instance)
            live.pop(run_id, None)
        for run_id, known in sorted(live.items()):
            if run_id in seen_runs:
                continue
            if known.get("f") in read_keys:  # its file was read fine and now names ANOTHER session (/clear, resume)
                reason = "session_replaced"
            elif known.get("f") in present_keys:  # its file is there but unreadable this time: the process decides
                if self._alive(known.get("pid"), known.get("ps")):
                    continue
                reason = "process_dead"
            else:  # its file is gone: end at the second miss in a row, or at once if the process is gone too (S1)
                known["miss"] = known.get("miss", 0) + 1
                if known["miss"] < MISSES_TO_END and self._alive(known.get("pid"), known.get("ps")):
                    self.stats.missed_once += 1
                    continue
                reason = "entry_removed"
            instance = f"{run_id}:{known.get('pid')}:{known.get('ps') or '-'}"
            if instance not in ended:
                events += self._end(run_id, instance, now, reason, known.get("pid"))
                ended.append(instance)
            live.pop(run_id)
        self.live_run_ids = frozenset(live)
        state = {"live": live, "ended": ended[-MAX_ENDED:]}
        emitted = {e["event_id"] for e in events}
        events = [e for e in events if e["event_id"] not in self._emitted]
        self._emitted = emitted
        if cur is not None and not events and cur.extra == state:
            return Batch([], None)
        return Batch(events, Cursor(self.state_id, SOURCE_KIND, "-", 0, 0, "-", 0, 0, state))

    def _alive(self, pid, proc_start) -> bool:
        if not proc_start:
            reason = "no_proc_start"
        else:
            result = self.liveness(pid, proc_start)
            reason = "alive" if result is True else ("gone" if result is False else result)
        if reason == "alive":
            return True
        self.stats.not_alive += 1
        self.stats.not_alive_by[reason if reason in winsec.LIVENESS_REASONS else "other"] += 1
        return False

    # --- events --------------------------------------------------------------------------------------------------------------
    def _build(self, etype: str, run_id: str, key: str, ts: str, data: dict, entry: _Entry | None, **links) -> dict:
        event = schema.build_event(
            etype, agent_kind=self.agent_kind, native_key=key, ts=ts, observed_ts=to_ts(self.clock()), run_id=run_id,
            data={k: v for k, v in data.items() if v is not None}, source_kind=SOURCE_KIND,
            adapter_version=ADAPTER_VERSION, attribution="record", cursor=self.state_id,
            agent_version=entry.version if entry else None, entrypoint=entry.entrypoint if entry else None,
            redaction_version=REDACTION_VERSION, **links)
        self.stats.events[etype] += 1
        return event

    def _started(self, entry: _Entry, now: str) -> list[dict]:
        data = {"session_id": entry.session_id, "pid": entry.pid, "session_kind": entry.kind, "controllable": []}
        loop = self._loop_of(entry)
        links = {"parent_run_id": loop, "root_run_id": loop, "link": "loop"} if loop is not None else {}
        return [self._build("run.started", entry.run_id, entry.run_id, entry.started_ts or entry.last_ts or now, data, entry,
                            **links)]

    def _loop_of(self, entry: _Entry) -> str | None:
        """C9: the loop run this live process belongs to (loop_of_process), or None. Only the run's link comes from it,
        never its status (that stays the registry file's)."""
        if self.loop_of_process is None or entry.proc_start is None:
            return None
        key = (entry.pid, int(entry.proc_start))
        if key in self._loop_cache:
            return self._loop_cache[key]
        try:
            found = self.loop_of_process(*key)
        except Exception:  # noqa: BLE001 - the registry never fails on the launcher's account
            found = None
        found = found if isinstance(found, str) and schema.UUID_RX.fullmatch(found) and found != entry.run_id else None
        if len(self._loop_cache) >= MAX_ENDED:
            self._loop_cache.clear()
        self._loop_cache[key] = found
        if found is not None:
            self.stats.loop_processes += 1
        return found

    def _status(self, entry: _Entry | None, status: str, waiting_for, ts: str, reason, run_id=None, pid=None) -> dict:
        """An observation. It carries the CURRENT instance's pid (S9b): run.started keeps the first pid (a null fill never
        overwrites), so after a resume in a new process the latest observation is where a reader finds the live pid."""
        run_id = run_id or entry.run_id
        key = f"{run_id}:{ts}:{status}:{(waiting_for or '').replace(' ', '_')}"
        data = {"status": status, "waiting_for": waiting_for, "reason": reason,
                "pid": pid if pid is not None else (entry.pid if entry else None)}
        return self._build("run.status", run_id, key, ts, data, entry)

    def _end(self, run_id: str, instance: str, ts: str, reason: str, pid) -> list[dict]:
        self.stats.ended += 1
        return [self._status(None, "ended", None, ts, reason, run_id=run_id, pid=pid),
                self._build("run.ended", run_id, instance, ts, {"outcome": "unknown", "exit_reason": reason}, None)]


def _reject_constant(_name):
    raise ValueError("non-finite number")
