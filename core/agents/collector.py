"""The agents collector: one small always-on process that reads agent files (read-only) and owns every write to the store.

    python -m core.agents.collector [--once] [--store PATH] [--port N] [--no-channel]
                                    [--secret-dir DIR] [--claude-dir DIR] [--claude-data-dir DIR]
                                    [--claude-3p-dir DIR] [--claude-lab-dir DIR]

Design: docs/v3-collector-channel.md. Start order: parse arguments -> single-instance mutex -> security checks (store folder,
secret) -> collector.lock -> bind the channel port -> open the store -> loop. Exit codes: 0 clean stop, 1 unexpected error
(type name only), 2 a security check failed or bad arguments, 3 another collector is running, 4 the port is in use
(5.2 CH: 3 and 4 only after waiting --start-wait seconds for it to let go), 5 the channel watchdog found the accept
path stuck (5.2 CH).

The loop is the ONLY writer: each adapter runs on its own cadence (registry ~1.5 s, transcripts ~5 s, desktop index ~10 s), the
transcript backfill runs in time slices so the registry stays live, and channel commands (wipe, rebuild, shutdown) are queued
to the loop and run between batches, never inside a transaction. Hook observations (5.2 HL) carry the time they were
received, and a transcript pass pauses between its files and batches whenever a command waits, so a long pass never
holds commands back. Logs carry counts and exception TYPES only.
"""

import argparse
import functools
import hashlib
import json
import logging
import logging.handlers
import os
import queue
import sqlite3
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import agents_settings, channel, foreground, hook_ingest, projections, projects, schema, suggestions, winsec
from . import quiet  # 5.2 SN/FO
from . import desk  # 5.2 CM
from . import desk_reply  # 5.2 RP
from . import hello_gate  # 5.2 AS
from .adapters import claude_3p
from .adapters.claude_desktop_index import ClaudeDesktopIndexAdapter, IndexRoot
from .adapters.claude_registry import ClaudeRegistryAdapter
from .adapters.claude_transcript import PAUSE, ClaudeTranscriptAdapter, Root
from .paths import STORE_FILE, default_path
from .salt import Salt
from .store import CARRY_REFUSED, CarryRefused, Store, _bump_rewrite_gen  # (CARRY_REFUSED: shared with server.py)

log = logging.getLogger("core.agents.collector")

EXIT_OK, EXIT_ERROR, EXIT_SECURITY, EXIT_INSTANCE, EXIT_PORT = 0, 1, 2, 3, 4
EXIT_STUCK = 5  # 5.2 CH: the channel watchdog found the accept path stuck; the scheduled task (or the next start) restarts
# 5.2 CH: a start that finds the mutex, collector.lock or the port held (a collector that is still exiting lets go of
# them only at the end of its stop) tries again every START_RETRY_PAUSE_S until START_WAIT_S have passed (--start-wait)
START_WAIT_S = 15.0
START_WAIT_MAX_S = 120.0
START_RETRY_PAUSE_S = 0.5
STUCK_EXIT_GRACE_S = 15.0  # after the watchdog fired: the normal stop gets this long, then the process ends at once
MUTEX_BASE = "Local\\MissionControl.AgentsCollector"
LOCK_FILE = "collector.lock"
# 5.2 DF-A (security 2a): a salt reset whose loop carry failed (nothing was wiped and the old salt stays)
LOG_FILE = "collector.log"
CADENCE = {"claude.registry": 1.5, "claude.transcript": 5.0, "claude.desktop-index": 10.0,
           "claude.usage-ledger": 30.0}  # A3d: the enterprise install's usage ledger (a daily file: slow is enough)
# A7 (the idle budget): after TRANSCRIPT_QUIET_PASSES transcript passes in a row that stored nothing, the transcript poll
# runs every TRANSCRIPT_IDLE_FACTOR x its cadence (5 s -> 30 s: the worst case to notice new lines while idle). A hook
# event, or new data from any source, ends the quiet spell at once.
TRANSCRIPT_QUIET_PASSES = 6
TRANSCRIPT_IDLE_FACTOR = 6
SLICE_S = 0.2  # transcript backfill time per loop iteration
CHECKPOINT_S = 60.0
PRUNE_S = 600.0
SUMMARY_S = 300.0
COMMAND_WAIT_S = 30.0
SNAPSHOT_MIN_S = 2.0  # the health snapshot is re-derived at most this often, and only when something changed (R4)
SNAPSHOT_MAX_S = 15.0  # ...and at least this often (drift counters, time-based status)
REBUILD_DEBOUNCE_S = 60.0  # a reassignment during a backfill schedules ONE full rebuild, not one per batch (R4)
SHUTDOWN_DELAY_S = 0.3  # /shutdown answers first, then stops (R8)
SCAN_SLICE_S = 0.05  # A3c: the start pass's time per loop iteration (files read for a first cwd), after the poll slices
CLOSE_WAIT_S = 4.0
FOCUS_ERROR_HOLD_S = 60.0  # 5.2 WF fix round 2: a click back pulls the desktop index's poll earlier only when it has
# not failed for this long (a failing source is not polled faster by clicks)


# 5.2 HL fix round: the writer's longest stretch without running queued commands, and the step that took most of it (a
# fixed word, counts and seconds only: never a path or a name)
STALL_WORDS = ("discover", "file", "rebuild", "prune", "command", "maintenance", "other")
STALL_WINDOW_S = 300.0  # the "last 5 min" figures
STALL_KEEP_S = 0.1  # stretches shorter than this are not kept for the window (bounds the memory)


class StallMeter:
    """5.2 HL fix round: time between two runs of the queued commands at the loop's top ("a stretch"), split by step.
    Steps nest (a rebuild inside maintenance or a command counts as rebuild); the innermost step's word gets the time.
    What no step claims is "other" (the simple polls, the focus poll, the idle wait). A stretch's cause is the word with
    the most time in it (ties: the first in STALL_WORDS). Writer thread only, except since(), a single read."""

    def __init__(self, clock):
        self.clock = clock
        self._spent = dict.fromkeys(STALL_WORDS, 0.0)
        self._stack: list = []  # [word, started] of the open steps, innermost last
        self._last: float | None = None  # when the queued commands last ran (None: not yet)
        self.longest: tuple = (0.0, None)  # (seconds, word) since start
        self._recent: deque = deque()  # (at, seconds, word) of the stretches of the last STALL_WINDOW_S
        self._rebuilds: deque = deque()  # when each rebuild began, the last STALL_WINDOW_S

    def mark(self) -> None:
        """The loop's top, just before the queued commands run: close the stretch since the last mark."""
        now = self.clock()
        if self._last is not None:
            gap = max(0.0, now - self._last)
            self._spent["other"] += max(0.0, gap - sum(self._spent.values()))
            word = max(STALL_WORDS, key=lambda w: (self._spent[w], -STALL_WORDS.index(w)))
            if gap > self.longest[0]:
                self.longest = (gap, word)
            if gap >= STALL_KEEP_S:
                self._recent.append((now, gap, word))
        self._last = now
        self._spent = dict.fromkeys(STALL_WORDS, 0.0)
        self._trim(now)

    @contextmanager
    def step(self, word: str):
        now = self.clock()
        if self._stack:
            outer = self._stack[-1]
            self._spent[outer[0]] += now - outer[1]
        self._stack.append([word, now])
        try:
            yield
        finally:
            now = self.clock()
            inner = self._stack.pop()
            self._spent[inner[0]] += now - inner[1]
            if self._stack:
                self._stack[-1][1] = now

    def switch(self, word: str) -> None:
        """The innermost open step counts as `word` from now on (the transcript adapter: "discover", then "file").
        Outside any step (run_once, tools): nothing."""
        if not self._stack or word not in STALL_WORDS:
            return
        now = self.clock()
        top = self._stack[-1]
        self._spent[top[0]] += now - top[1]
        top[0], top[1] = word, now

    def rebuilt(self) -> None:
        self._rebuilds.append(self.clock())

    def since(self, now: float) -> float | None:
        last = self._last
        return None if last is None else round(max(0.0, now - last), 3)

    def _trim(self, now: float) -> None:
        while self._recent and now - self._recent[0][0] > STALL_WINDOW_S:
            self._recent.popleft()
        while self._rebuilds and now - self._rebuilds[0] > STALL_WINDOW_S:
            self._rebuilds.popleft()

    def counts(self) -> dict:
        self._trim(self.clock())
        recent = max(self._recent, key=lambda r: r[1], default=(None, 0.0, None))
        return {"stall_max_s": round(self.longest[0], 3), "stall_max_step": self.longest[1],
                "stall_5m_s": round(recent[1], 3), "stall_5m_step": recent[2], "rebuilds_5m": len(self._rebuilds)}


class StartupError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# --- arguments and names -------------------------------------------------------------------------------------------------------
def parse_args(argv=None, env=None) -> argparse.Namespace:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="python -m core.agents.collector", description=__doc__.split("\n\n")[0])
    parser.add_argument("--once", action="store_true", help="one pass over every source, then exit")
    parser.add_argument("--store", help="the event store file (default: %%LOCALAPPDATA%%\\MissionControl\\agents\\...)")
    parser.add_argument("--port", type=int, default=None, help=f"channel port (default {channel.DEFAULT_PORT}, "
                                                                  "or MC_COLLECTOR_PORT)")
    parser.add_argument("--no-channel", action="store_true", help="do not serve the command channel")
    parser.add_argument("--secret-dir", help="folder of app-secret (default: %%LOCALAPPDATA%%\\MissionControl)")
    parser.add_argument("--claude-dir", help="the .claude folder to watch (default: ~/.claude)")
    parser.add_argument("--claude-data-dir", help="the Claude-Data folder (default: %%LOCALAPPDATA%%\\Claude-Data)")
    parser.add_argument("--claude-3p-dir", help="the enterprise Claude install's folder (default: "
                                                "%%LOCALAPPDATA%%\\Claude-3p)")  # A3d
    parser.add_argument("--claude-lab-dir", help="a second install's folder whose Code-tab index is read (default: "
                                                 "~/.claude-desktop-lab)")  # A3d
    parser.add_argument("--background", action="store_true",  # A7: the logon task (pythonw.exe, no console)
                        help="no console output; the start, stop and exit lines go to collector.log only")
    parser.add_argument("--start-wait", type=float, default=START_WAIT_S, metavar="S",  # 5.2 CH
                        help=f"how long a start waits for a collector that is still exiting to let go of the instance "
                             f"lock or the port (default {START_WAIT_S:g} s; 0: refuse at once)")
    args = parser.parse_args(argv)
    if not 0 <= args.start_wait <= START_WAIT_MAX_S:
        parser.error(f"--start-wait must be between 0 and {START_WAIT_MAX_S:g}")
    if args.port is None:
        raw = env.get("MC_COLLECTOR_PORT")
        if raw is not None:
            if not raw.isdigit():
                parser.error("MC_COLLECTOR_PORT must be a number")
            args.port = int(raw)
        else:
            args.port = channel.DEFAULT_PORT
    if not 1024 <= args.port <= 65535:
        parser.error("the port must be between 1024 and 65535")
    return args


def _norm(path: Path) -> str:
    return os.path.normcase(str(Path(path).resolve())).casefold()


def mutex_name(store: Path, default: Path | None) -> str:
    """The brief's name for the default store; a suffix for any other store (tests), so two collectors never share a store
    and a test never collides with a real collector. The path is resolved and case-folded first."""
    if default is not None and _norm(store) == _norm(default):
        return MUTEX_BASE
    return f"{MUTEX_BASE}.{hashlib.sha256(_norm(store).encode()).hexdigest()[:16]}"


# --- single instance -----------------------------------------------------------------------------------------------------------
class NamedMutex:
    """CreateMutexW. Any failure, or ERROR_ALREADY_EXISTS, means "another collector" (fail closed)."""

    def __init__(self, name: str):
        self.name = name
        self.handle = None

    def acquire(self) -> bool:
        if sys.platform != "win32":  # pragma: no cover
            return True
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        handle = kernel.CreateMutexW(None, False, self.name)
        error = ctypes.get_last_error()
        if not handle:
            return False
        if error == 183:  # ERROR_ALREADY_EXISTS
            kernel.CloseHandle(wintypes.HANDLE(handle))
            return False
        self.handle = handle
        return True

    def release(self) -> None:
        if self.handle and sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            ctypes.WinDLL("kernel32").CloseHandle(wintypes.HANDLE(self.handle))
        self.handle = None


class FileLock:
    """An exclusive lock on <store folder>/collector.lock for the process lifetime (works across logon sessions; the OS
    drops it if the process dies)."""

    def __init__(self, path: Path):
        self.path = path
        self.fd = None

    def acquire(self) -> bool:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        os.close(self.fd)
        self.fd = None


# --- security checks -------------------------------------------------------------------------------------------------------------
def ensure_private_dir(path: Path, *, harden=None, check=None, name: str = "folder") -> None:
    """Create and harden a missing folder; check an existing one (never re-harden it: a broadened ACL is refused)."""
    harden = harden or winsec.harden_dir
    check = check or winsec.check_private
    if not path.exists():
        try:
            path.mkdir(parents=True)
            harden(path)
        except (OSError, winsec.SecurityError) as error:
            raise StartupError(EXIT_SECURITY, f"{name} could not be created ({type(error).__name__})") from None
    try:
        check(path)
    except winsec.NotPrivate:
        raise StartupError(EXIT_SECURITY, f"{name} ACL") from None


# --- the collector ---------------------------------------------------------------------------------------------------------------
@dataclass
class SourceState:
    polls: int = 0
    errors: int = 0
    last_ok: float | None = None
    next_due: float = 0.0
    empty_passes: int = 0  # A7: transcript passes in a row that stored nothing
    pass_start: int = 0  # A7: counts["inserted"] when the current transcript pass began
    last_error: float | None = None  # 5.2 WF fix round 2: when its latest poll failed (the clock's time)


@dataclass
class Command:
    name: str
    args: dict = field(default_factory=dict)
    future: Future = field(default_factory=Future)


TITLE_TYPES = ("run.started", "run.info")  # the event types other than run.title whose schema has a `title` field


def _without_title(event: dict) -> dict:
    """A copy of a stored event with its title removed and its content level lowered to match (validated)."""
    event = json.loads(json.dumps(event))
    event["data"].pop("title", None)
    level = event.get("content_level", "none")
    fields = [f for f in level[len("opt-in:"):].split(",") if f and f != "title"] if level.startswith("opt-in:") else []
    event["content_level"] = "opt-in:" + ",".join(fields) if fields else "none"
    schema.validate_event(event)
    return event


def purge_titles(store: Store) -> int:
    """A3b: remove every stored title, in ONE transaction: delete every run.title event, and rewrite in place (same seq)
    every other event that carries a title, without it. secure_delete overwrites the freed bytes; rewrite_gen goes up, so
    every incremental reader rebuilds. Then, when anything changed, a VACUUM (temp store in memory) rebuilds the file from
    its live rows only: a page can still hold a stale fragment of a row written before the purge (an earlier fill-in, with
    secure_delete off), which secure_delete alone never reaches. Row ids (seq) survive a VACUUM (an INTEGER PRIMARY KEY).
    The WAL is checkpointed (TRUNCATE) afterwards. Returns how many events changed. Turning titles off is rare and
    user-driven, so the VACUUM's cost (seconds on a large store) is acceptable."""
    conn = store._conn
    conn.execute("PRAGMA secure_delete = ON")
    conn.execute("BEGIN IMMEDIATE")
    try:
        changed = conn.execute("DELETE FROM events WHERE type = 'run.title'").rowcount
        rows = conn.execute(
            "SELECT event_id, body FROM events WHERE type IN (?, ?) AND json_extract(body, '$.data.title') IS NOT NULL",
            TITLE_TYPES).fetchall()
        for event_id, body in rows:
            clean = _without_title(json.loads(body))
            conn.execute("UPDATE events SET body = ? WHERE event_id = ?",
                         (json.dumps(clean, separators=(",", ":"), sort_keys=True, ensure_ascii=True), event_id))
        changed += len(rows)
        if changed:
            _bump_rewrite_gen(conn)  # rows changed in place (and some went): readers by seq must rebuild
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        if not conn.in_transaction:
            conn.execute("PRAGMA secure_delete = OFF")  # the store's own default again (prune and wipe are unchanged)
    if changed:
        temp_store = conn.execute("PRAGMA temp_store").fetchone()[0]
        conn.execute("PRAGMA temp_store = MEMORY")  # the VACUUM's copy never goes to a temp file
        try:
            conn.execute("VACUUM")
        except sqlite3.OperationalError as exc:  # e.g. busy: the rows are already purged; only old free space may remain
            log.warning("title purge vacuum skipped (%s)", type(exc).__name__)
        finally:
            conn.execute(f"PRAGMA temp_store = {int(temp_store)}")
        truncate_wal(store)  # no old page image is left in the WAL (a busy reader: the collector retries, see below)
    return changed


TRUNCATE_RETRY_S = 2.0  # A3b (review R4): after a purge, how often the WAL truncate is tried again while a reader blocks it
TRUNCATE_GIVE_UP_S = 600.0  # and for how long (then the ordinary checkpoints and WAL reuse overwrite it in time)


def truncate_wal(store: Store) -> bool:
    """A TRUNCATE checkpoint; True when it completed (no reader held it back), so the WAL holds no old page image."""
    if store.path is None:
        return True
    conn = store._conn
    timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute("PRAGMA busy_timeout = 0")  # a try, not a wait: a TRUNCATE waits out the whole timeout for a reader
    try:
        busy, _log, _done = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    finally:
        conn.execute(f"PRAGMA busy_timeout = {int(timeout)}")
    return busy == 0


def restore_titles(store: Store, events) -> int:
    """A3b, titles on: a re-read title event whose stored copy lost its title to a purge (titles off, then on again) gets
    it back, in place, once: the purge rewrote that row under the same event id, so the store's append would drop the
    titled copy as a duplicate. Only a stored copy WITHOUT a title, of the same run, is touched (a stored title is never
    changed); rewrite_gen goes up, so readers by seq rebuild. Returns how many rows got their title back."""
    titled = [e for e in events if e["type"] in TITLE_TYPES and e["data"].get("title") is not None]
    if not titled:
        return 0
    conn = store._conn
    restored = 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        for event in titled:
            row = conn.execute("SELECT body FROM events WHERE event_id = ? AND json_extract(body, '$.data.title') IS NULL",
                               (event["event_id"],)).fetchone()
            if row is None:
                continue
            old = json.loads(row[0])
            if old["run_id"] != event["run_id"] or old["type"] != event["type"]:
                continue
            old["data"]["title"] = event["data"]["title"]
            old["content_level"] = event["content_level"]
            schema.validate_event(old)
            conn.execute("UPDATE events SET body = ? WHERE event_id = ?",
                         (json.dumps(old, separators=(",", ":"), sort_keys=True, ensure_ascii=True), event["event_id"]))
            restored += 1
        if restored:
            _bump_rewrite_gen(conn)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return restored


def strip_titles(events) -> list:
    """A3b, titles off: no event that carries a title is ever stored (a batch built just before the switch, a bug)."""
    out = []
    for event in events:
        if event["type"] == "run.title":
            continue
        out.append(_without_title(event) if event["data"].get("title") is not None else event)
    return out


def as_stored(events: list, inserted_ids) -> list:
    """The events the store inserted, each ONCE: the first copy of each inserted id in batch order (INSERT OR IGNORE keeps
    the first; a later copy in the same batch is a duplicate the store reconciled, never a second row; its in-place
    changes reach the tracker by the A1 rebuild and the turn facts by status_route.after_append). Turn-facts parity: one API response split over several transcript records gives several turn.ended (and usage)
    copies with one event id and different times in ONE batch; feeding them all left the tracker and the status facts with
    the last copy's time while the store, and so the page, keep the first."""
    wanted, out = set(inserted_ids), []
    for event in events:
        if event.get("event_id") in wanted:
            wanted.discard(event["event_id"])
            out.append(event)
    return out


class Collector:
    """The writer loop. Adapters and the store are injected (tests pass fakes and temp trees)."""

    def __init__(self, store: Store, adapters: dict, *, clock=time.monotonic, slice_s: float = SLICE_S,
                 cadence: dict | None = None, settings_path: Path | None = None,
                 settings: agents_settings.AgentsSettings | None = None):
        self.store = store
        # A3b: the agents settings file (project labels, the titles opt-in). The collector is its only writer.
        self.settings_path = settings_path
        self.settings = settings if settings is not None else agents_settings.load(settings_path)
        self.adapters = adapters  # source kind -> adapter
        self.clock = clock
        self.slice_s = slice_s
        self.cadence = {**CADENCE, **(cadence or {})}
        self.sources = {kind: SourceState() for kind in adapters}
        self.stop = threading.Event()
        self.done = threading.Event()
        self.commands: queue.Queue = queue.Queue()
        self.tracker = projections.StatusTracker(turns=False)
        self._tx = None  # the open transcript poll generator during a (back)fill
        self._started = clock()
        self._snapshot: dict = {"ok": True}
        self._snapshot_lock = threading.Lock()
        self._next = {"checkpoint": clock() + CHECKPOINT_S, "prune": clock() + PRUNE_S, "summary": clock() + SUMMARY_S}
        self.counts = {"batches": 0, "events": 0, "inserted": 0, "rebuilds": 0, "pruned_runs": 0}
        self.channel_counters = None
        self._dirty = True  # the tracker changed since the last snapshot
        self._snapshot_at = -1e9
        self._rebuild_due: float | None = None
        self._loop_exited = False
        self.ingest = None  # A5: a hook_ingest.HookIngest while the ingest route is served
        self._truncate: tuple[float, float] | None = None  # A3b R4: (next try, give up at) while a purge's WAL waits
        # A3c: folder-name suggestions, in memory only (core/agents/suggestions.py); _main hands book.note to the adapters
        self.suggestions = suggestions.SuggestionBook()
        self._scan = None  # the start pass while it runs (a generator from the transcript adapter's scan_heads)
        self.watch = None  # A3d: the enterprise install's session roots (claude_3p.RootWatch), when watched
        self.scan = {"files": 0, "found": 0, "seconds": 0.0, "done": False, "runs": 0}  # its numbers (health)
        self.desk_refresh = False  # 5.2 CM: a done desk command's status refresh, run after its answer is handed back
        self.desk = None  # 5.2 CM: the desk's state (core/agents/desk.DeskState), set by main() with the channel
        self.launcher = None  # B7: set by run_launch_monitor once the launcher has started (launch_routes answer 503 until)
        self.presence = None  # B1: a presence.Presence (the Hello key's public half, its baseline, the challenges)
        self.hello_gate = None  # 5.2 AS: a hello_gate.HelloGate over that presence (None: every gated move refused)
        self.focus = None  # 5.2 WF: a foreground.FocusWatch (a Claude window coming to the front), when watched
        self._slice_deadline: float | None = None  # 5.2 HL: when the running transcript slice's time is up (None: no limit)
        self.stall = StallMeter(lambda: self.clock())  # 5.2 HL fix round: the writer's longest stretch, and its cause
        transcripts = adapters.get("claude.transcript")
        if transcripts is not None and hasattr(transcripts, "between_files"):
            transcripts.between_files = self._pause_wanted  # 5.2 HL: a long pass pauses between its files
        if transcripts is not None and hasattr(transcripts, "on_step"):
            transcripts.on_step = self.stall.switch  # 5.2 HL fix round: its listing is timed as "discover"

    def _pause_wanted(self) -> bool:
        """5.2 HL: the transcript adapter's seam, asked before each file it looks at: True (it then yields PAUSE there)
        when a command waits (a hook's "ingest" above all) or the slice's time is up, so the loop's top runs the commands,
        in their order, and the other polls within about one file's read, not after a whole pass of files that yield
        nothing (docs/briefs/s5-2-hook-lag.md). The pass still moves on: after a pause it reads at least the next file."""
        if not self.commands.empty():
            return True
        return self._slice_deadline is not None and self.clock() >= self._slice_deadline

    def _poll_focus(self) -> None:
        """5.2 WF: when a Claude app's window has come to the front and stayed there (5.2 WD: foreground.DWELL_S), the
        desktop index marks the chat open in it as focused now, and is polled at once so it reads which chat is open at
        the end of the wait and the mark is stored within this loop pass. Never raises."""
        index = self.adapters.get("claude.desktop-index")
        try:
            came = self.focus.poll()  # (app kind, the wall time its wait ended), or None
            if came is None or index is None or not hasattr(index, "focus_now") or not index.focus_now(*came):
                return
        except Exception as error:  # noqa: BLE001 - the window rule failing never stops the loop
            log.warning("focus watch error %s", type(error).__name__)
            return
        state = self.sources["claude.desktop-index"]
        if state.last_error is not None and self.clock() - state.last_error < FOCUS_ERROR_HOLD_S:
            return  # fix round 2: a failing index keeps its own cadence; the mark waits for its next regular poll
        state.next_due = min(state.next_due, self.clock())

    def titles_on(self) -> bool:
        """The titles opt-in, as the adapters read it on every poll (A3b)."""
        return bool(self.settings.titles)

    def purge_titles_if_off(self) -> int:
        """At start: with titles off, no stored title may survive (a planted row, a crash between the switch and the
        purge). One indexed pass; nothing happens when there is none."""
        if self.titles_on():
            return 0
        if self.settings.status == "invalid":  # fix round 2: an unreadable file may well say titles on: purge nothing
            log.warning("titles not purged at start: the settings file is unreadable")
            return 0
        purged = purge_titles(self.store)
        if purged:
            self._truncate_after_purge()
            log.info("titles purged at start events=%d", purged)
        return purged

    # --- storing ------------------------------------------------------------------------------------------------------------
    def _store_batch(self, batch) -> None:
        if not self.titles_on():
            batch.events = strip_titles(batch.events)
        result = self.store.append(batch.events, batch.cursor)
        if self.titles_on() and result.inserted < len(batch.events):
            restore_titles(self.store, batch.events)  # a duplicate may be a purged copy of a titled event
        self.counts["batches"] += 1
        self.counts["events"] += len(batch.events)
        self.counts["inserted"] += result.inserted
        fed = as_stored(batch.events, result.inserted_ids)  # S3: the tracker sees exactly what the store holds
        self.tracker.feed(fed)
        self._observe(fed)  # wi-n: the status facts beside the tracker (loop cards, hot runs' turns)
        self._after_append(batch.events, fed, result)  # turn-facts parity: rows the store rewrote in place
        if result.inserted:
            self._dirty = True
        if result.reassigned and self._rebuild_due is None:
            # the A1 rule: an event moved to another run, so the running projection is stale; the store does not say which
            # runs, so rebuild everything, but once per REBUILD_DEBOUNCE_S (a backfill can reassign in many batches)
            self._rebuild_due = self.clock() + REBUILD_DEBOUNCE_S

    def _poll_simple(self, kind: str) -> None:
        state = self.sources[kind]
        state.polls += 1
        inserted = self.counts["inserted"]
        try:
            for batch in self.adapters[kind].poll(self.store.get_cursor):
                self._store_batch(batch)
            state.last_ok = self.clock()
            if self.counts["inserted"] > inserted:
                self.wake_transcripts()  # A7: a run started or changed elsewhere: its transcript is likely growing
        except Exception as error:  # one source failing never stops the others
            state.errors += 1
            state.last_error = self.clock()
            if hasattr(self.adapters[kind], "forget_emitted"):
                self.adapters[kind].forget_emitted()  # what it yielded may not be stored: emit it again next time
            log.warning("poll %s error %s", kind, type(error).__name__)

    def _transcript_slice(self, *, force_flush: bool = False, budget: float | None = None) -> None:
        kind = "claude.transcript"
        state = self.sources[kind]
        if self._tx is None:
            state.polls += 1
            state.pass_start = self.counts["inserted"]
            self._tx = self.adapters[kind].poll(self.store.get_cursor, force_flush=force_flush)
        deadline = None if budget is None else self.clock() + budget
        self._slice_deadline = deadline
        try:
            self._slice(state, budget, deadline)
        finally:
            self._slice_deadline = None  # 5.2 HL fix round: a pause is asked for only while a slice runs

    def _slice(self, state: SourceState, budget: float | None, deadline: float | None) -> None:
        kind = "claude.transcript"
        try:
            while deadline is None or self.clock() < deadline:
                if self.stop.is_set() and budget is not None:
                    return
                try:
                    batch = next(self._tx)
                except StopIteration:
                    self._tx = None
                    state.last_ok = self.clock()
                    state.empty_passes = 0 if self.counts["inserted"] > state.pass_start else state.empty_passes + 1
                    state.next_due = self.clock() + self.transcript_interval()
                    return
                if batch is PAUSE:  # 5.2 HL: between two files, a command waits or the time is up
                    if budget is not None:
                        return  # (run_once, budget None: its commands run after the pass, as before)
                    continue
                self._store_batch(batch)
                if budget is not None and not self.commands.empty():
                    return  # 5.2 HL: a command (a hook) came in while this batch was read: the loop's top runs it now
        except Exception as error:
            state.errors += 1
            log.warning("poll %s error %s", kind, type(error).__name__)
            self._close_tx()
            state.next_due = self.clock() + self.cadence[kind]

    def transcript_interval(self) -> float:
        """The transcript cadence, or TRANSCRIPT_IDLE_FACTOR x it after a quiet spell (A7)."""
        base = self.cadence["claude.transcript"]
        state = self.sources.get("claude.transcript")
        if state is not None and state.empty_passes >= TRANSCRIPT_QUIET_PASSES:
            return base * TRANSCRIPT_IDLE_FACTOR
        return base

    def wake_transcripts(self) -> None:
        """A hook event or new data: end a quiet spell, and if the poll had backed off, poll the transcripts now (A7)."""
        state = self.sources.get("claude.transcript")
        if state is None:
            return
        quiet = state.empty_passes >= TRANSCRIPT_QUIET_PASSES
        state.empty_passes = 0
        if quiet and self._tx is None:
            state.next_due = min(state.next_due, self.clock())

    def _close_tx(self) -> None:
        if self._tx is not None:
            self._tx.close()
            self._tx = None

    # --- commands (from the channel; run here, on the writer thread) --------------------------------------------------------
    def submit(self, name: str, **args) -> Future:
        command = Command(name, args)
        if self.stop.is_set():
            command.future.set_result((503, {"error": "shutting down"}))
        else:
            self.commands.put(command)
        return command.future

    def _run_commands(self) -> None:
        while True:
            try:
                command = self.commands.get_nowait()
            except queue.Empty:
                return
            try:
                command.future.set_result(self._command(command))
            except Exception as error:
                log.warning("command %s error %s", command.name, type(error).__name__)
                command.future.set_result((500, {"error": "internal error"}))
            if self.desk_refresh:  # 5.2 CM: after the desk's answer is handed back (a slow refresh never makes a
                self.desk_refresh = False  # done command read "not done"), before the next command reads the list
                try:
                    self._refresh_snapshot()
                except Exception as error:
                    log.warning("desk refresh error %s", type(error).__name__)

    def _command(self, command: Command):
        if command.name == "wipe":
            before = self.store.count()
            self._close_tx()  # never wipe under an open poll
            launcher = getattr(self, "launcher", None)
            try:  # 5.2 DF-A (security 2a): a salt reset links each loop repo's ids first; a failure refuses it all
                self.store.wipe(include_salt=bool(command.args.get("include_salt")),
                                carry=getattr(launcher, "carry_salt", None))
            except CarryRefused as error:  # only the carry: an OSError after the commit is not "nothing was changed"
                log.warning("wipe refused: the loop carry failed %s", type(error.__cause__ or error).__name__)
                return 409, {"error": "carry failed", "message": CARRY_REFUSED}
            registry = self.adapters.get("claude.registry")
            live = getattr(registry, "live_run_ids", frozenset())
            for kind, adapter in self.adapters.items():
                if kind == "claude.desktop-index":
                    adapter.forget_emitted(live)  # the live runs' current info comes back; history stays wiped (S4)
                elif hasattr(adapter, "forget_emitted"):
                    adapter.forget_emitted()  # re-emit the CURRENT status of live runs on the next poll
            self.tracker = projections.StatusTracker(turns=False)
            self.status_facts = None  # wi-n: the wiped loop cards and turns go with the history
            if launcher is not None:  # b9b S3: the launcher's state file would re-send the wiped history at a start
                launcher.forget_history()
            self._clear_hidden_runs()  # HR: the hide marks name runs the store no longer holds
            if command.args.get("include_salt"):
                self._clear_labels()  # review R3: the names belong to hashes that no longer exist (and are the user's text)
                self.suggestions.clear()  # A3c: so do the suggestions; the start pass finds them again under the new salt
                self.start_scan()
            log.info("wipe done events_before=%d include_salt=%s", before, bool(command.args.get("include_salt")))
            return 200, {"ok": True, "events_before": before}
        if command.name == "settings":
            return self._settings_command(command.args.get("body"))
        if command.name == "desk":  # 5.2 CM: one desk command (parsed by the route), against the rows and settings here
            if not isinstance(self.desk, desk.DeskState):
                return 503, {"error": "busy"}
            status, payload = desk.run(self, command.args["body"], abandoned=command.args.get("abandoned"))
            if payload.get("result") == "done":
                self.desk_refresh = True  # the status list (and its tokens) follows at once: a second command reads it
            return status, payload
        if command.name == "rebuild":
            runs = self.rebuild()
            return 200, {"ok": True, "runs": runs, "events": self.store.count()}
        if command.name == "ingest" and self.ingest is not None:  # A5: store the queued hook observations
            events = self.ingest.apply_pending(self)
            self.wake_transcripts()  # A7: a hook fired, so a transcript is being written
            return 200, {"ok": True, "events": events}
        if command.name == "launch_events":  # B7: the launcher's events, stored here (the launcher never touches the store)
            return store_launch_events(self, command.args.get("events"))
        if command.name == "report" and getattr(self, "reports", None) is not None:  # B8b: a script's queued reports
            events = self.reports.drain()
            return store_launch_events(self, events) if events else (200, {"ok": True, "inserted": 0})
        if command.name == "shutdown":
            timer = threading.Timer(SHUTDOWN_DELAY_S, self.stop.set)  # let the handler write its answer first
            timer.daemon = True
            timer.start()
            return 200, {"ok": True}
        return 404, {"error": "not found"}

    def _clear_labels(self) -> None:
        """A3b (review R3): a wipe that resets the salt also deletes every project label, and (A3c) every hidden hash (the
        titles opt-in stays). A failed save is logged and they stay in force: they then name hashes no new run has."""
        if (not self.settings.labels and not self.settings.hidden) or self.settings_path is None:
            return  # (an unreadable file loads with neither)
        new = agents_settings.without_names(self.settings)
        new = _keep_quiet(new, self.settings)  # 5.2 SN/FO: snoozes and focus name run ids and times, never a hash
        try:
            agents_settings.save(self.settings_path, new)
        except (OSError, agents_settings.winsec.NotPrivate, agents_settings.winsec.SecurityError) as exc:
            log.warning("labels not cleared (%s)", type(exc).__name__)
            return
        self.settings = new

    def _settings_command(self, body) -> tuple[int, dict]:
        """A3b: one change to the agents settings file, run on the writer thread. Exactly one of
            {"project_hash": "h:<16 hex>", "label": "<text>" | null}   set or clear one project's label
            {"titles": true | false}                                     the titles opt-in
        Turning titles OFF stops collecting at once (the adapters read the switch on every poll) and purges every stored
        title. The file is written atomically before the answer; nothing is logged but counts.
        A file that exists but could not be read or trusted at start (fix round 2: an antivirus scan, an ACL glitch, or a
        corrupt file) is read once more; while it still fails, nothing is written over it (503 "settings unreadable"):
        a corrupt file needs the user to delete it, and a passing glitch heals on the next try.
        5.2 CM: {"desk": "pair" | "unpair"} makes (or makes anew, ending the old one) or removes the desk key, whatever
        the settings file's state: only the key file and the desk file change (core/agents/desk.py)."""
        if desk.is_pairing_change(body):
            return desk.pairing_command(self.desk if isinstance(self.desk, desk.DeskState) else None, body)
        if desk_reply.is_app_change(body):  # 5.2 RP: the app's view, tap or cancel of a pending desk reply (no file)
            return desk_reply.app_command(self, body)
        if self.settings.status == "invalid":
            if self.settings_path is None:
                return 503, {"error": "no settings file"}
            reloaded = agents_settings.load(self.settings_path)
            if reloaded.status == "invalid":
                log.warning("settings change refused: the settings file is unreadable")
                return 503, {"error": "settings unreadable"}
            self.settings = reloaded  # the glitch passed: the user's labels and switch are back in force
        current = self.settings
        if agents_settings.is_hide_change(body):  # HR: hide a run, or show it again
            return self._hide_run_command(current, body)
        if agents_settings.is_finish_change(body):  # 5.3 E2b item 7: Mark finished, or undo it
            return self._finish_run_command(current, body)
        if quiet.is_quiet_change(body):  # 5.2 SN/FO: snooze a row, wake it, focus mode
            return self._quiet_command(current, body)
        try:
            new = agents_settings.apply_change(current, body)
        except agents_settings.HiddenLimit:  # A3c
            return 400, {"error": "too many hidden"}
        except agents_settings.ShapeError:
            return 400, {"error": "invalid request"}
        except agents_settings.SettingsError:
            return 400, {"error": "invalid label"}
        if self.settings_path is None:
            return 503, {"error": "no settings file"}
        try:
            agents_settings.save(self.settings_path, new)
        except (OSError, agents_settings.winsec.NotPrivate, agents_settings.winsec.SecurityError) as exc:
            # not in force: the collector keeps its settings; a file that failed the privacy check is refused by every
            # reader too (no labels, titles off), so nothing is served from it
            log.warning("settings not saved (%s)", type(exc).__name__)
            return 500, {"error": "settings not saved"}
        self.settings = new  # in force from the next poll on (this command runs between polls)
        self._dirty = True  # a Seen mark, a label or a switch reaches the status counts at the next refresh (2 s, not 15 s)
        purged = 0
        if current.titles and not new.titles:
            self._close_tx()  # never purge under an open poll: its batches may have been built with titles on
            purged = purge_titles(self.store)  # the adapters see the switch on their next poll and drop their caches
            if purged:
                self._truncate_after_purge()
            for adapter in self.adapters.values():
                if hasattr(adapter, "titles_purged"):
                    adapter.titles_purged()  # titles turned on again before that poll must come back too
            self.rebuild()
        log.info("settings changed labels=%d hidden=%d titles=%s purged=%d", len(new.labels), len(new.hidden), new.titles,
                 purged)
        return 200, {"ok": True, "titles": new.titles, "labels": len(new.labels), "hidden": len(new.hidden),
                     "purged": purged}

    # --- HR (stage 5.1): "Hide this run" (the rule: core/agents/hidden_runs.py; the marks: agents_settings) ------------------
    def _hide_run_command(self, current: agents_settings.AgentsSettings, body: dict) -> tuple[int, dict]:
        """{"run_id": "<uuid>", "hidden": true} hides a run the tracker holds that has not ended (fix round L2: the
        button shows for every run whose details are not ended, so the collector takes every such run, live snapshot or
        not), marked at the collector's clock or the newest meaningful activity of the run and the runs under it,
        whichever is later (so the hide takes even when a source clock ran ahead). Before the new mark is added, marks no
        longer worth keeping are dropped (fix round M2: so the bound never pushes out a run that is still hidden).
        {"hidden": false} ("Show again") removes the mark. An unknown or ended run, or a "Show again" for a run with no
        mark, is refused: 400 "unknown run". Nothing in the store changes; the file is written atomically before the
        answer, and only counts are logged."""
        import dataclasses
        from . import hidden_runs
        run_id, hide = body.get("run_id"), body.get("hidden")
        if not (isinstance(run_id, str) and schema.UUID_RX.fullmatch(run_id)) or type(hide) is not bool:
            return 400, {"error": "invalid request"}
        if hide:
            now = datetime.now(timezone.utc)
            if not self.tracker.is_open(run_id):
                return 400, {"error": "unknown run"}
            rows, activity = self.tracker.snapshot(now, relevant_only=True), self.tracker._meaningful_activity()
            at = max(projections._ts(now.timestamp()),
                     hidden_runs.newest_activity(activity, hidden_runs.subtree(rows, run_id) | {run_id}))
            kept = hidden_runs.marks_to_keep(current.hidden_runs, activity, self.tracker._runs.__contains__)
            new = agents_settings.with_hidden_run(dataclasses.replace(current, hidden_runs=kept), run_id, at)
        else:
            if not any(mark[0] == run_id for mark in current.hidden_runs):
                return 400, {"error": "unknown run"}
            new = agents_settings.without_hidden_run(current, run_id)
        if self.settings_path is None:
            return 503, {"error": "no settings file"}
        try:
            agents_settings.save(self.settings_path, new)
        except (OSError, agents_settings.winsec.NotPrivate, agents_settings.winsec.SecurityError) as exc:
            log.warning("hidden runs not saved (%s)", type(exc).__name__)
            return 500, {"error": "settings not saved"}
        self.settings = new
        self._dirty = True  # the health snapshot's attention count follows at its next refresh
        log.info("hidden runs changed hidden_runs=%d", len(new.hidden_runs))
        return 200, {"ok": True, "titles": new.titles, "labels": len(new.labels), "hidden": len(new.hidden),
                     "purged": 0, "hidden_runs": len(new.hidden_runs)}

    # --- 5.3 E2b item 7: "Mark finished" (the rule: projections.finished_mark_holds; the marks: agents_settings) -----------
    def _finish_run_command(self, current: agents_settings.AgentsSettings, body: dict) -> tuple[int, dict]:
        """{"run_id": "<uuid>", "finished": true|false}: finish_run_change's rules against the collector's tracker, then
        the file is written atomically before the answer. Nothing in the store changes, and only counts are logged."""
        new = finish_run_change(current, body, self.tracker, datetime.now(timezone.utc))
        if isinstance(new, tuple):
            return new
        if self.settings_path is None:
            return 503, {"error": "no settings file"}
        try:
            agents_settings.save(self.settings_path, new)
        except (OSError, agents_settings.winsec.NotPrivate, agents_settings.winsec.SecurityError) as exc:
            log.warning("finished runs not saved (%s)", type(exc).__name__)
            return 500, {"error": "settings not saved"}
        self.settings = new
        self._dirty = True  # the status answer follows at its next refresh
        log.info("finished runs changed finished_runs=%d", len(new.finished_runs))
        return 200, {"ok": True, "titles": new.titles, "labels": len(new.labels), "hidden": len(new.hidden),
                     "purged": 0, "finished_runs": len(new.finished_runs)}

    # --- 5.2 SN/FO: snoozes and focus mode (the rules: core/agents/quiet.py; the file: agents-quiet.json) ----------------
    def _quiet_command(self, current: agents_settings.AgentsSettings, body: dict) -> tuple[int, dict]:
        """One snooze, wake, focus or "hold everything" change, by quiet.apply_change (the one rules function; the desk's
        command route will call it too). A snooze names a run the tracker holds a row for: its mark is the collector's
        clock or the row's newest activity, whichever is later. Only the quiet file is written (atomically, before the
        answer); only counts are logged. 400 "invalid request" for a bad shape, 400 "unknown run" for a run with no row."""
        import dataclasses
        now = datetime.now(timezone.utc)
        anchor_of = quiet.anchor_from_rows(self.tracker.snapshot(now, relevant_only=True))
        try:
            new_quiet, outcome = quiet.apply_change(current.quiet, body, now, anchor_of)
        except quiet.UnknownRun:
            return 400, {"error": "unknown run"}
        except quiet.QuietError:
            return 400, {"error": "invalid request"}
        if self.settings_path is None:
            return 503, {"error": "no settings file"}
        try:
            quiet.save(quiet.quiet_path(self.settings_path), new_quiet)
        except (OSError, agents_settings.winsec.NotPrivate, agents_settings.winsec.SecurityError) as exc:
            log.warning("quiet state not saved (%s)", type(exc).__name__)
            return 500, {"error": "settings not saved"}
        self.settings = dataclasses.replace(current, quiet=new_quiet)
        self._dirty = True
        log.info("quiet changed snoozes=%d focus=%s", len(new_quiet.snoozes), new_quiet.focus is not None)
        return 200, {"ok": True, "titles": current.titles, "labels": len(current.labels), "hidden": len(current.hidden),
                     "purged": 0, "result": outcome}

    def desk_store(self, new: agents_settings.AgentsSettings, which: str) -> None:
        """5.2 CM: an undone desk command's slot put back, with the same writers as the settings route ("seen": the
        settings writer, which writes the seen file; "quiet": the quiet file). Raises OSError / winsec errors."""
        if self.settings_path is None:
            raise OSError("no settings file")
        if which == "seen":
            agents_settings.save(self.settings_path, new)
        else:
            quiet.save(quiet.quiet_path(self.settings_path), new.quiet)
        self.settings = new
        self._dirty = True

    def _attention_count(self, rows: dict) -> int:
        """The health snapshot's attention number, without the hidden runs and (5.3 E2b) the rows marked Seen or snoozed
        (the badge's rule, judged on these rows)."""
        from . import hidden_runs
        rows = projections.apply_marks(rows, self.settings.finished_runs, self.settings.seen_map())  # 5.3 E2b items 5, 7
        hidden = hidden_runs.hidden_ids(rows, self.settings.hidden_runs, self.tracker._meaningful_activity())
        # C5b (item 11): a loop's own Claude sessions never count, nor (wi-n review R-N-3: D1 now feeds the launch path's
        # runs here) a client's script runs, the b9b S1 flood guard (the API's attention rule, pj.attention_rows)
        states = self.tracker._runs
        counted = projections.attention_rows(
            hidden_runs.visible(rows, hidden), lambda r: r in states and states[r].client_script)
        items = projections.needs_attention(counted)
        snoozes = self.settings.quiet
        if items and snoozes is not None and snoozes.snoozes:  # 5.3 E2b item 6 (review finding 4): the snoozes too
            from . import alerts
            now = datetime.now(timezone.utc)
            entries = [*((i["run_id"], i["since"], "needs") for i in items),
                       *((a.run_id, a.raised_at, None) for a in alerts.open_alerts(counted, now))]
            held = quiet.split(snoozes, entries, now)[0]
            items = [i for i in items if i["run_id"] not in held]
        return len(items)

    def _clear_hidden_runs(self) -> None:
        """HR: the wipe clears every hide mark. A failed save is logged and the marks stay in force (Show again, or
        the next wipe, clears them); the wipe itself still answers ok. 5.3 E2b item 7: the Mark finished marks too."""
        import dataclasses
        if (not self.settings.hidden_runs and not self.settings.finished_runs) or self.settings_path is None:
            return
        new = dataclasses.replace(agents_settings.without_hidden_runs(self.settings), finished_runs=())  # (5.3 E2b)
        try:
            agents_settings.save(self.settings_path, new)
        except (OSError, agents_settings.winsec.NotPrivate, agents_settings.winsec.SecurityError) as exc:
            log.warning("hidden runs not cleared (%s)", type(exc).__name__)
            return
        self.settings = new

    # --- A3c: the start pass (folder-name suggestions for transcripts read before this start) --------------------------
    def start_scan(self) -> None:
        """Begin (or begin again, after a salt reset) the transcript start pass, when the adapter offers it and a
        suggestion hook is set. It runs in SCAN_SLICE_S slices between polls (run) or to its end (run_once)."""
        adapter = self.adapters.get("claude.transcript")
        if adapter is None or getattr(adapter, "suggest", None) is None or not hasattr(adapter, "scan_heads"):
            return
        if self._scan is not None:
            self._scan.close()
        self._scan = adapter.scan_heads()
        self.scan.update(files=0, found=0, seconds=0.0, done=False, runs=self.scan["runs"] + 1)

    def _scan_slice(self, budget: float | None) -> None:
        """Up to `budget` seconds of the start pass (None: to its end). A failure ends the pass (counted, the type only)."""
        if self._scan is None:
            return
        started = self.clock()
        deadline = None if budget is None else started + budget
        try:
            while deadline is None or self.clock() < deadline:
                try:
                    found = next(self._scan)
                except StopIteration:
                    self._scan = None
                    self.scan["done"] = True
                    break
                self.scan["files"] += 1
                self.scan["found"] += bool(found)
        except Exception as error:
            log.warning("start pass error %s", type(error).__name__)
            self._scan = None
            self.scan["done"] = True
        self.scan["seconds"] = round(self.scan["seconds"] + self.clock() - started, 3)
        if self._scan is None:
            self._dirty = True  # the health snapshot shows the finished pass at its next refresh
            log.info("start pass done files=%d found=%d seconds=%.2f", self.scan["files"], self.scan["found"],
                     self.scan["seconds"])

    def _observe(self, events: list) -> None:
        from . import status_route
        status_route.observe(self, events)

    def _after_append(self, events: list, fed: list, result) -> None:
        from . import status_route
        status_route.after_append(self, events, fed, result)
        desk_reply.observe(self, fed)  # 5.2 RP: a user's prompt in the session a desk reply was opened in logs `sent`

    def rebuild(self) -> int:
        from .status_route import StatusFacts
        self.stall.rebuilt()
        with self.stall.step("rebuild"):
            self.status_facts = StatusFacts()  # wi-n: the loop cards are fed again in the same pass (turns: on demand)
            self.tracker = projections.StatusTracker(turns=False).feed(self.status_facts.watch(self.store.iter_events()))
        self.counts["rebuilds"] += 1
        self._rebuild_due = None
        self._dirty = True
        return len(self.tracker._runs)

    def _fail_pending(self) -> None:
        while True:
            try:
                command = self.commands.get_nowait()
            except queue.Empty:
                return
            command.future.set_result((503, {"error": "shutting down"}))

    # --- health ---------------------------------------------------------------------------------------------------------------
    def health(self) -> dict:
        """The cached snapshot, with the cheap live parts (uptime, lag, channel counters) filled in now."""
        with self._snapshot_lock:
            snapshot = json.loads(json.dumps(self._snapshot))
        now = self.clock()
        if "sources" in snapshot:
            snapshot["uptime_s"] = round(now - self._started, 1)
            for kind, state in self.sources.items():
                snapshot["sources"][kind]["lag_s"] = None if state.last_ok is None else round(now - state.last_ok, 3)
                snapshot["sources"][kind]["polls"], snapshot["sources"][kind]["errors"] = state.polls, state.errors
                # drift stays as the writer last copied it (<= SNAPSHOT_MAX_S old): reading the adapters' counters from
                # this handler thread while the writer updates them would race
            snapshot["channel"] = self.channel_counters.snapshot() if self.channel_counters else None
            snapshot["ingest"] = self.ingest.snapshot() if self.ingest is not None else None  # A5: counts only
            if "writer" in snapshot:  # 5.2 HL fix round: how long since the queued commands last ran (live)
                snapshot["writer"]["since_commands_s"] = self.stall.since(now)
        return snapshot

    def _focus_counts(self) -> dict | None:
        """5.2 WF: the watch's counters, and beside them what the desktop index did with its requests (fix round 7: the
        marks, and the requests that marked nothing because the window or the open chat was uncertain). None unwatched."""
        if self.focus is None:
            return None
        out = self.focus.stats.as_counts()
        stats = getattr(self.adapters.get("claude.desktop-index"), "stats", None)
        for key in ("focus_requests", "focus_marks", "focus_ambiguous", "focus_uncertain", "focus_no_chat",
                    "focus_expired"):
            out[f"index.{key}"] = getattr(stats, key, 0)
        return out

    def _drift(self, kind: str) -> dict:
        adapter = self.adapters[kind]
        return {k: v for k, v in adapter.stats.as_counts(adapter.sanitizer).items()
                if not k.startswith("unknown_types.")}  # record type names are for the dry run only

    def _maybe_refresh(self) -> None:
        age = self.clock() - self._snapshot_at
        if (self._dirty and age >= SNAPSHOT_MIN_S) or age >= SNAPSHOT_MAX_S:
            self._refresh_snapshot()

    def _refresh_snapshot(self) -> None:
        now = self.clock()
        self._dirty, self._snapshot_at = False, now
        rows = self.tracker.snapshot(datetime.now(timezone.utc), relevant_only=True)
        live = {status: 0 for status in ("working", "idle", "waiting_approval", "waiting_input", "starting", "stopping",
                                         "unknown")}
        for row in rows.values():
            if row.status in projections.LIVE_STATUSES and row.source == "observed":
                live[row.status] += 1
        sources = {}
        for kind, state in self.sources.items():
            sources[kind] = {"polls": state.polls, "errors": state.errors,
                             "lag_s": None if state.last_ok is None else round(now - state.last_ok, 3),
                             "drift": self._drift(kind)}
        snapshot = {"ok": True, "uptime_s": round(now - self._started, 1), "pid": os.getpid(),
                    "store": {"events": self.store.count(), "runs": len(self.tracker._runs),
                              "max_seq": self.store.max_seq()},
                    "live": live, "attention": self._attention_count(rows), "sources": sources,  # HR: attention
                    "collector": dict(self.counts),
                    "start_pass": dict(self.scan), "suggestions": len(self.suggestions),  # A3c: counts only
                    "instances": {schema.AGENT_KIND_3P: claude_3p.source_status(self.watch)},  # A3d: numbers only
                    "focus": self._focus_counts(),  # 5.2 WF: counts only
                    "writer": self.stall.counts(),  # 5.2 HL fix round: seconds and one fixed word
                    "channel": self.channel_counters.snapshot() if self.channel_counters else None}
        with self._snapshot_lock:
            self._snapshot = snapshot
        from .status_route import collector_counts  # C3: /ingest/status's counts, made here (the writer owns the tracker)
        self.status_counts = collector_counts(self, rows)

    # --- the loop ---------------------------------------------------------------------------------------------------------------
    def run_once(self) -> None:
        """One complete pass over every source (the transcript pass to its end, pending runs flushed), then a snapshot."""
        for kind in self.adapters:
            if kind == "claude.transcript":
                self._transcript_slice(force_flush=True, budget=None)
            else:
                self._poll_simple(kind)
        self._scan_slice(None)  # A3c: the start pass, to its end
        self._run_commands()
        if self._rebuild_due is not None:
            self.rebuild()
        self._refresh_snapshot()

    def run(self) -> None:
        try:
            self.rebuild()
            self._refresh_snapshot()
            while not self.stop.is_set():
                self.stall.mark()  # 5.2 HL fix round: a stretch ends where the queued commands run
                with self.stall.step("command"):
                    self._run_commands()
                if self.focus is not None:
                    self._poll_focus()  # 5.2 WF: before the polls, so a mark it asks for is stored in this pass
                now = self.clock()
                for kind in self.adapters:
                    if kind == "claude.transcript":
                        continue
                    state = self.sources[kind]
                    if now >= state.next_due:
                        self._poll_simple(kind)
                        state.next_due = self.clock() + self.cadence[kind]
                with self.stall.step("maintenance"):
                    self._maybe_refresh()
                if "claude.transcript" in self.adapters and (self._tx is not None or
                                                             now >= self.sources["claude.transcript"].next_due):
                    with self.stall.step("file"):
                        self._transcript_slice(budget=self.slice_s)
                if self._scan is not None:
                    with self.stall.step("file"):
                        self._scan_slice(SCAN_SLICE_S)  # A3c: after the polls, so the registry stays live during it
                with self.stall.step("maintenance"):
                    self._maintenance()
                if self._tx is None and self._scan is None:
                    due = min([s.next_due for s in self.sources.values()] + [self.clock() + 0.5])
                    self.stop.wait(max(0.02, min(0.5, due - self.clock())))
        finally:
            self._loop_exited = True
            self._close_tx()
            if self._scan is not None:
                self._scan.close()
                self._scan = None
            self._fail_pending()

    def _truncate_after_purge(self) -> None:
        """A purge just tried to truncate the WAL; while a reader (server.py's snapshot) holds it, try again every
        TRUNCATE_RETRY_S for TRUNCATE_GIVE_UP_S, so the removed titles' old pages leave the disk as soon as it lets go."""
        if not truncate_wal(self.store):
            now = self.clock()
            self._truncate = (now + TRUNCATE_RETRY_S, now + TRUNCATE_GIVE_UP_S)

    def _maintenance(self) -> None:
        now = self.clock()
        if self._truncate is not None and now >= self._truncate[0]:
            if truncate_wal(self.store):
                self._truncate = None
            elif now >= self._truncate[1]:
                self._truncate = None
                log.warning("title purge wal truncate gave up (a reader held it)")
            else:
                self._truncate = (now + TRUNCATE_RETRY_S, self._truncate[1])
        if self._rebuild_due is not None and (now >= self._rebuild_due or self._tx is None):
            self.rebuild()  # due, or the backfill that caused it is over
        if now >= self._next["checkpoint"]:
            self.store.checkpoint("PASSIVE")
            self._next["checkpoint"] = now + CHECKPOINT_S
        if now >= self._next["prune"]:
            with self.stall.step("prune"):
                result = self.store.prune()
            if result.runs:
                self.counts["pruned_runs"] += result.runs
                self.rebuild()
            self._next["prune"] = now + PRUNE_S
        if now >= self._next["summary"]:
            log.info("summary batches=%d events=%d inserted=%d errors=%d", self.counts["batches"], self.counts["events"],
                     self.counts["inserted"], sum(s.errors for s in self.sources.values()))
            self._next["summary"] = now + SUMMARY_S


def _keep_quiet(new: agents_settings.AgentsSettings, old: agents_settings.AgentsSettings):
    """5.2 SN/FO: `new` with `old`'s snoozes and focus (a salt reset clears names, never them)."""
    import dataclasses
    return dataclasses.replace(new, quiet=old.quiet) if new.quiet != old.quiet else new


# --- the channel's routes ---------------------------------------------------------------------------------------------------
def build_routes(collector: Collector, key: bytes) -> list[channel.Route]:
    app = channel.AppPrincipal(key)
    optional = channel.OptionalAppPrincipal(key, app._nonces)

    def health(request):
        if request.authed and isinstance(getattr(collector, "desk", None), desk.DeskState):
            collector.desk.heard_app()  # 5.2 CM: the app's server polls this while the app is open (`open` needs it)
        return (200, collector.health()) if request.authed else (200, {"ok": True})

    def command(name, args_of=lambda body: {}, gate_of=lambda body: None):
        def handler(request):
            body = request.json or {}
            # 5.2 AS: a gated move (every wipe, desk pairing) needs a valid Hello answer, checked HERE, on the channel's
            # thread, before anything is queued: the channel is reachable with the app key alone (an agent can read it)
            action = gate_of(body)
            if action is not None:
                refused = hello_gate.refusal_of(getattr(collector, "hello_gate", None), action,
                                                body.get("hello") if isinstance(body, dict) else None)
                if refused is not None:
                    return refused
                body = hello_gate.without_proof(body)
            future = collector.submit(name, **args_of(body))
            deadline = time.monotonic() + COMMAND_WAIT_S
            while time.monotonic() < deadline:
                try:
                    return future.result(timeout=0.25)
                except TimeoutError:
                    if collector.done.is_set() or (collector.stop.is_set() and not future.done()
                                                   and collector._loop_exited):
                        return 503, {"error": "shutting down"}
            return 503, {"error": "busy"}
        return handler

    def suggested(request):
        """A3c: {hash: suggestion} for every project hash the collector has a folder name for, only when the request says
        privacy is "off" (anything else: none). Answered here, not on the writer thread: the book has its own lock."""
        body = request.json if isinstance(request.json, dict) else {}
        if set(body) - {"privacy"}:
            return 400, {"error": "invalid request"}
        return 200, {"ok": True, "suggestions": collector.suggestions.answer(body.get("privacy"))}

    def hello_prepare(request):
        """5.2 AS: a challenge and the summary for one gated move (answered here: the gate has its own lock)."""
        gate = getattr(collector, "hello_gate", None)
        return gate.prepare(request.json) if gate is not None else hello_gate.refusal_body(hello_gate.UNAVAILABLE)

    def hello_check(request):
        """5.2 AS: server.py runs the autostart switch itself; it asks here whether the user's Hello answer is good."""
        gate = getattr(collector, "hello_gate", None)
        return gate.check(request.json) if gate is not None else hello_gate.refusal_body(hello_gate.UNAVAILABLE)

    def wipe_args(body):
        value = body.get("include_salt", False)
        return {"include_salt": value is True}

    routes = [channel.Route("GET", "/health", optional, health),
              channel.Route("POST", "/wipe", app, command("wipe", wipe_args, hello_gate.wipe_action)),  # 5.2 AS: Hello
              channel.Route("POST", "/settings", app,  # A3b; 5.2 AS: desk pairing needs Hello
                            command("settings", lambda body: {"body": body}, hello_gate.desk_gate_action)),
              channel.Route("POST", "/hello/prepare", app, hello_prepare),  # 5.2 AS
              channel.Route("POST", "/hello/check", app, hello_check),  # 5.2 AS: server.py's autostart off
              channel.Route("POST", "/suggestions", app, suggested),  # A3c: memory only, privacy off only
              channel.Route("POST", "/rebuild", app, command("rebuild")),
              channel.Route("POST", "/shutdown", app, command("shutdown"))]
    # B1: the presence routes (GET /presence, POST /presence/challenge, /enrol: APP; POST /presence/remove: PRESENCE),
    # sharing the app principal's nonce cache. Answered on the handler threads under the presence lock: the key and
    # state files are not the store, and nothing here waits for the writer loop.
    presence_state = getattr(collector, "presence", None)
    if presence_state is not None:
        from . import presence as presence_mod
        routes += presence_mod.build_routes(presence_state, app)
    return routes


# --- B7: the launcher (core/agents/launcher.py): its routes, its monitor thread, its events ----------------------------------
# The launcher has its own lock and never touches the store: its events reach the store through a "launch_events" command on
# the writer thread. Its handlers answer on the channel's threads (prepare runs a few short git calls; commit only checks and
# hands the start to a thread of its own, so `git worktree add` and the spawn never run on the writer or under
# COMMAND_WAIT_S). Without a launcher (tests, a failed start) every launch route answers 503 "launcher unavailable".
LAUNCH_ROUTES = ("/launch/prepare", "/launch/commit", "/launch/stop", "/launch/settings", "/launch/list",
                 "/launch/options", "/launch/settings/prepare", "/launch/settings/commit",  # B8a: the last three
                 "/launch/requests/dismiss")  # B8c (an agent's request itself comes in on /ingest/launch-request)


def store_launch_events(collector: Collector, events) -> tuple[int, dict]:
    if not isinstance(events, list) or not events:
        return 400, {"error": "invalid request"}
    result = collector.store.append(events)
    collector.counts["events"] += len(events)
    collector.counts["inserted"] += result.inserted
    # wi-n (D1): the launcher's, the loop wiring's and /ingest/report's events reach the tracker as stored (they never
    # did, so the script runs, the loops and their ends were missing from the counts until a rebuild)
    fed = as_stored([e for e in events if isinstance(e, dict)], result.inserted_ids)
    collector.tracker.feed(fed)
    collector._observe(fed)
    collector._after_append(events, fed, result)
    if result.reassigned and collector._rebuild_due is None:  # the A1 rule, as _store_batch applies it
        collector._rebuild_due = collector.clock() + REBUILD_DEBOUNCE_S
    collector._dirty = True
    return 200, {"ok": True, "inserted": result.inserted}


def launch_emitter(collector: Collector):
    def emit(events: list) -> None:
        collector.submit("launch_events", events=list(events))  # fire and forget: the state file keeps the facts too
    return emit


def launch_routes(collector: Collector, key: bytes, nonces=None) -> list[channel.Route]:
    app = channel.AppPrincipal(key) if nonces is None else channel.AppPrincipal(key, nonces)

    def call(method_name, needs_body=True):
        def handler(request):
            launcher = getattr(collector, "launcher", None)
            if launcher is None:
                return 503, {"error": "launcher unavailable"}
            if collector.stop.is_set():
                return 503, {"error": "shutting down"}
            if not needs_body:
                return 200, launcher.snapshot()
            if method_name in ("prepare", "commit"):  # C1a: a job's app_port, from THIS app-signed connection (never
                from . import jobs                     # an ingest one); looked up again at commit (fix round L4)
                peer = getattr(request, "peer", None)
                return getattr(launcher, method_name)(request.json,
                                                      app_port=functools.partial(jobs.find_app_port, key, peer))
            return getattr(launcher, method_name)(request.json)
        return handler

    return [channel.Route("POST", "/launch/prepare", app, call("prepare")),
            channel.Route("POST", "/launch/commit", app, call("commit")),
            channel.Route("POST", "/launch/stop", app, call("stop")),
            channel.Route("POST", "/launch/settings", app, call("change_settings")),
            channel.Route("GET", "/launch/list", app, call("snapshot", needs_body=False)),
            channel.Route("POST", "/launch/options", app, call("options")),  # B8a M4
            channel.Route("POST", "/launch/settings/prepare", app, call("prepare_settings")),  # B8a H2
            channel.Route("POST", "/launch/settings/commit", app, call("commit_settings")),
            channel.Route("POST", "/launch/requests/dismiss", app, call("dismiss_requests")),  # B8c
            *loop_routes(collector, app)]  # C5b


# C5b: the improvement loops (core/agents/loop_wiring.py), app-signed like /launch/*. Every route is a POST with a JSON
# body (the server turns its two GETs into list and detail); the wiring checks every value and answers its refusals as
# {error, message} with their status.
LOOP_ROUTES = {"list": "list_rows", "detail": "detail", "options": "options", "pin": "pin", "prepare": "prepare",
               "commit": "commit", "card/prepare": "card_prepare", "card/commit": "card_commit", "stop": "stop",
               "lineage": "lineage", "timeline": "timeline",  # 5.2 D1: the lasting lineage's two read routes
               # 5.2 D3: a go-live, revert or shadow start (each its own Hello purpose), and ending a shadow early
               "promote/prepare": "promote_prepare", "promote/commit": "promote_commit", "shadow/stop": "shadow_stop",
               "next-action": "next_action",  # 5.2 D4: what the user did next after a piece of advice (app only)
               # 5.2 D5: an A/B of two versions (Hello under mc-ab-v1) and ending one early (app only)
               "ab/prepare": "ab_prepare", "ab/commit": "ab_commit", "ab/stop": "ab_stop"}


def loop_routes(collector: Collector, app) -> list[channel.Route]:
    from . import launcher as launcher_mod

    def call(method_name):
        def handler(request):
            launcher = getattr(collector, "launcher", None)
            if launcher is None:
                return 503, {"error": "launcher unavailable"}
            if collector.stop.is_set():
                return 503, {"error": "shutting down"}
            body = request.json
            try:
                if method_name == "list_rows":
                    if not isinstance(body, dict) or set(body) - {"privacy"} \
                            or body.get("privacy", "full") not in launcher_mod.PRIVACY_LEVELS:
                        return 400, {"error": "invalid request", "message": "The request was not understood."}
                    return 200, launcher.loops.list_rows(body.get("privacy", "full"))
                return 200, getattr(launcher.loops, method_name)(body)
            except launcher_mod.LaunchError as error:
                return error.answer()
        return handler

    return [channel.Route("POST", f"/launch/loops/{path}", app, call(name)) for path, name in LOOP_ROUTES.items()]


def loop_parent_of(collector: Collector, marker, session: str | None = None) -> str | None:
    """C5b (item 11): the hook ingest's marker lookup: the loop run a valid MC_LOOP_RUN names, through the launcher's loop
    wiring (None without a launcher, for an unknown or malformed marker)."""
    launcher = getattr(collector, "launcher", None)
    return launcher.loops.marker_parent(marker, session) if launcher is not None else None


def run_launch_monitor(collector: Collector, launcher, tick_s: float | None = None) -> threading.Thread:
    """The launcher's own thread: re-adoption at start, then a tick every TICK_S (limits, ends). At the collector's stop the
    job handles are closed and the runs keep going (U5)."""
    from . import launcher as launcher_mod
    tick_s = launcher_mod.TICK_S if tick_s is None else tick_s

    def loop():
        try:
            launcher.start()
        except Exception as error:  # noqa: BLE001 - a launcher that cannot start serves 503s; the collector runs on
            log.warning("launcher start error %s", type(error).__name__)
            collector.launcher = None
            return
        collector.launcher = launcher
        try:
            while not collector.stop.is_set():
                try:
                    launcher.tick()
                except Exception as error:  # noqa: BLE001 - one bad tick never ends the monitor
                    log.warning("launcher tick error %s", type(error).__name__)
                collector.stop.wait(tick_s)
        finally:
            launcher.close()

    thread = threading.Thread(target=loop, name="launcher", daemon=True)
    thread.start()
    return thread


def build_launcher(collector: Collector, folder: Path, salt, mc_dir: Path | None):
    """The real launcher, or None (logged by type) when it can't be built. Its presence is the collector's B1 Presence
    (built before this): commit answers 503 "presence unavailable" while it is off or there is none."""
    from . import launcher as launcher_mod
    try:
        return launcher_mod.build_for_collector(folder, salt=salt, emit=launch_emitter(collector), presence=collector.presence,
                                                mc_dir=mc_dir)
    except Exception as error:  # noqa: BLE001
        log.warning("launcher not built %s", type(error).__name__)
        return None


def launch_fold(folder: Path, env) -> projects.LaunchFold:
    """wi-p: the fold of MissionControl's worktrees into their launch repo's project. The root is the launcher's own
    (launcher.default_worktrees_root of `env`, as the launcher reads it); the repos are the launch settings file next to
    the store (agents-launch.json, read with launcher.load_settings: a missing, broken or non-private file is no repos),
    re-read whenever its size or modified time changes, so an added, renamed or removed repo counts from the next
    session on. Only the repo id -> folder mapping is kept, in memory; asked only for a path inside the root."""
    from . import launcher as launcher_mod
    path = Path(folder) / launcher_mod.SETTINGS_FILE
    known: list = [None, {}]  # [(mtime_ns, ctime_ns, size) of the file last read (None: absent), {repo folder id: folder}]

    def repos() -> dict:
        try:
            st = os.stat(path)
            stamp = (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        except OSError:
            stamp = None
        if stamp != known[0]:
            settings = launcher_mod.load_settings(path)
            if settings.status == "invalid":  # second review R-P-2: a read that failed (a sharing violation, a half-
                return known[1]  # written file) keeps the last good repos and records no stamp, so the next fold retries
            known[:] = [stamp, {launcher_mod.repo_dir_name(r.id): r.path for r in settings.repos}]
        return known[1]

    # must equal the running launcher's Launcher.worktrees: build_for_collector passes no root, so the launcher reads
    # default_worktrees_root(os.environ), and main() hands _main os.environ as `env` (review: by convention, not a check)
    fold = projects.LaunchFold(str(launcher_mod.default_worktrees_root(env)), repos)
    fold.loops = loop_fold(folder)  # wi-q: and a loop's work folder -> the loop repo
    return fold


def loop_fold(folder: Path) -> projects.LoopFold:
    """wi-q: the fold of a loop's work folder into the loop repo's project. The root is the launcher's own loops folder,
    `<store folder>\\launch\\loops` (build_for_collector's Launcher folder, store folder / LAUNCH_DIR, then
    loop_wiring.LOOPS_DIR, where _ensure_dirs makes `<run id>\\work`); the runs are the loop wiring's saved run records
    in the launcher's state file there (launches.json, read by loop_wiring.saved_run_repos with the launcher's own
    private-file rules). As launch_fold: re-read only when the file's (mtime, ctime, size) stamp changes, a failed read
    keeps the last good runs and records no stamp (the next fold retries), asked only for a path already in a run's work
    folder, and the run id -> repo folder mapping is kept in memory only (never stored, logged or counted by path)."""
    from . import launcher as launcher_mod
    from . import loop_wiring
    launch_dir = Path(folder) / launcher_mod.LAUNCH_DIR
    path = launch_dir / launcher_mod.STATE_FILE
    known: list = [None, {}]  # [(mtime_ns, ctime_ns, size) of the file last read (None: absent), {run id: repo folder}]

    def runs() -> dict:
        try:
            st = os.stat(path)
            seen = (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
        except OSError:
            seen = None
        if seen != known[0]:
            found = loop_wiring.saved_run_repos(path)
            if found is None:  # unreadable (a sharing violation, a half-written or non-private file): the last good
                return known[1]  # runs, and no stamp, so the next fold reads it again
            known[:] = [seen, found]
        return known[1]

    return projects.LoopFold(str(launch_dir / loop_wiring.LOOPS_DIR), runs)


def restart_hooks(collector: Collector, folder: Path, port: int, secret_dir: Path | None = None, *, auto=None,
                  created=None, env=None):
    """C2 (plan 3.4): what the launcher's restart job needs from this collector. Every value the helper gets is this
    collector's own: its pid and creation time, its logon task (autostart.status, read at prepare and again at commit), its
    port, and the result file in its own store folder (read and deleted at the next start). The shutdown is the normal one
    (the same command /shutdown queues). `auto` and `created` are injectable (tests); nothing here starts or queries anything
    until the launcher calls it. Fix round 6: `default_setup` says this collector runs on channel.DEFAULT_PORT with the
    default secret folder (what the logon task starts it with); otherwise the restart is refused at prepare. C2b: and in
    the default store folder (the helper, started by the restart task, reads the request file there); the helper is
    started by `run_task` (autostart's restart task) after the launcher wrote the request file at `request_path`."""
    from . import api, autostart, restart_helper
    default_dir = api.default_secret_dir(env)
    default_store = api.default_store_path(env)

    def same(a, b) -> bool:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    default_setup = port == channel.DEFAULT_PORT and secret_dir is not None and default_dir is not None \
        and same(secret_dir, default_dir) and default_store is not None and same(folder, default_store.parent)
    auto = auto if auto is not None else autostart.Autostart()
    if created is None:
        def created(pid: int):
            from .launch_jobs import real_jobs
            return real_jobs().created(pid)
    result = Path(folder) / restart_helper.RESULT_FILE
    return restart_helper.Hooks(
        status=auto.status, me=lambda: (os.getpid(), created(os.getpid())), port=port,
        pythonw=autostart.base_pythonw(), root=autostart.checkout_root(), result_path=result,
        request_path=Path(folder) / restart_helper.REQUEST_FILE, run_task=auto.run_restart_task,
        shutdown=lambda: collector.submit("shutdown"),
        take_result=functools.partial(restart_helper.read_result, result), default_setup=default_setup)


def wire_owned_sessions(adapters: dict, launcher) -> None:
    """(display fix round) The main registry adapter asks the launcher which session a process it started is (pid and
    creation time), so a launched run's registry entry lands on the launch's run. The enterprise roots' adapters are not
    wired: the launcher starts the user's own claude, whose registry is the main one."""
    registry = adapters.get("claude.registry")
    main = getattr(registry, "main", registry)
    if launcher is None or main is None or not hasattr(main, "owned_session"):
        return
    main.owned_session = launcher.session_of_process
    loops = getattr(launcher, "loops", None)
    if loops is not None and hasattr(main, "loop_of_process"):  # C9: a loop eval's claude calls, by process ancestry
        main.loop_of_process = loops.loop_of_process


# --- console events ---------------------------------------------------------------------------------------------------------
_CTRL_HANDLER = None  # keep the ctypes callback alive


def install_console_handler(collector: Collector) -> None:
    global _CTRL_HANDLER
    if sys.platform != "win32":  # pragma: no cover
        return
    import ctypes
    from ctypes import wintypes

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    def handler(ctrl_type):
        collector.stop.set()
        if ctrl_type in (2, 5, 6):  # CLOSE, LOGOFF, SHUTDOWN: Windows ends the process when we return
            collector.done.wait(CLOSE_WAIT_S)
        return True

    _CTRL_HANDLER = handler
    ctypes.WinDLL("kernel32").SetConsoleCtrlHandler(handler, True)


def _setup_logging(folder: Path) -> logging.Handler:
    handler = logging.handlers.RotatingFileHandler(folder / LOG_FILE, maxBytes=1024 * 1024, backupCount=3,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger("core.agents")
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    return handler


_QUIET = [False]  # A7: --background: nothing on the console (pythonw has none; a task's output goes nowhere)


def _say(message: str) -> None:
    if not _QUIET[0]:
        print(f"collector: {message}", flush=True)


INSTANCE_LINE = "start refused: another collector is running (exit 3)"
PORT_LINE = "start refused: the channel port is in use (exit 4)"


def waited_line(line: str, wait_s: float) -> str:
    """5.2 CH: a refusal line that says how long the start waited before it gave up."""
    return f"{line}; gave up after waiting {wait_s:g} s" if wait_s > 0 else line


def retry_until(attempt, deadline: float, *, clock=time.monotonic, sleep=time.sleep, pause: float | None = None):
    """5.2 CH: call attempt() until it returns something truthy or the monotonic `deadline` has passed; the last result.
    A start right after a stop finds the old collector still letting go (its stop checkpoints the store first)."""
    pause = START_RETRY_PAUSE_S if pause is None else pause
    while True:
        result = attempt()
        if result or clock() >= deadline:
            return result
        sleep(min(pause, max(0.0, deadline - clock())))


def on_stuck(collector: "Collector", reason: str, counts: dict, *, hard_exit=os._exit,
             grace_s: float | None = None) -> threading.Timer:
    """5.2 CH: the channel watchdog fired. One log line (a fixed reason and counts), the exit code, the normal stop; and
    if that stop does not finish within grace_s (a wedged writer), the process ends at once with the same code: the
    OS lets go of the mutex, the lock and the port, and the scheduled task's repetition (or the next start) brings the
    collector back. Returns the timer. It stays armed to the end (review 7): a process that lingers after its normal stop
    would keep the task "running" and block its restart; a daemon timer dies with a process that did exit."""
    try:
        log.error("channel watchdog: %s for %d ticks (accepts %d, beats %d, restarts %d, busy %d, dropped %d); exiting "
                  "(exit %d)", reason, counts.get("ticks", 0), counts.get("accepts", 0), counts.get("beats", 0),
                  counts.get("restarts", 0), counts.get("busy", 0), counts.get("dropped", 0), EXIT_STUCK)
    except Exception:  # noqa: BLE001 - (review 6) a failing log handler must not stop the exit
        pass
    collector.exit_code = EXIT_STUCK
    timer = threading.Timer(STUCK_EXIT_GRACE_S if grace_s is None else grace_s, hard_exit, args=(EXIT_STUCK,))
    timer.daemon = True
    collector.stuck_timer = timer
    timer.start()
    collector.stop.set()
    return timer


def note_refused_start(folder: Path, line: str = INSTANCE_LINE, *, check=None, clock=None) -> bool:
    """A7: a second start (the logon task plus a manual start, two logons) leaves ONE line in collector.log and exits 3.
    Written only into an existing store folder that passes the privacy check (never creates or hardens anything: the
    running collector owns the folder); a plain append, opened and closed at once, so the running instance's log handler
    is never held up. False when nothing was written."""
    check = check or winsec.check_private
    try:
        if not folder.is_dir():
            return False
        check(folder)
        stamp = (clock or datetime.now)().strftime("%Y-%m-%d %H:%M:%S,000")
        with open(folder / LOG_FILE, "a", encoding="utf-8") as handle:
            handle.write(f"{stamp} INFO core.agents.collector {line}\n")
        return True
    except (OSError, winsec.NotPrivate, winsec.SecurityError):
        return False


# --- A3d: the Claude sources, the enterprise install included -----------------------------------------------------------------
def enterprise_dir(args, local) -> Path | None:
    """The enterprise Claude install's folder (Claude-3p): --claude-3p-dir, else %LOCALAPPDATA%\\Claude-3p."""
    if getattr(args, "claude_3p_dir", None):
        return Path(args.claude_3p_dir)
    return Path(local) / claude_3p.BASE_DIR if local else None


def lab_dir(args, env) -> Path | None:
    """A second install's folder whose Code-tab index is read: --claude-lab-dir, else .claude-desktop-lab in the
    USERPROFILE that `env` names (none without one: a test's env never reaches the real home)."""
    if getattr(args, "claude_lab_dir", None):
        return Path(args.claude_lab_dir)
    profile = env.get("USERPROFILE")
    return Path(profile) / claude_3p.LAB_DIR if profile else None


def build_claude_adapters(home: Path, data_dir: Path | None, salt: Salt, *, titles, suggest, base_3p: Path | None,
                          lab: Path | None, launch: "projects.LaunchFold | None" = None, **transcript_kwargs) -> tuple[dict, "claude_3p.RootWatch | None"]:
    """The Claude adapters (registry, transcripts, desktop index; A3d: the enterprise install's agent-mode roots and usage
    ledger, its Code-tab index and .claude-desktop-lab's) and the root watch they share (None without a Claude-3p path).
    Every run from the enterprise roots has the agent kind claude-code-3p. Nothing is created or written anywhere."""
    watch = claude_3p.RootWatch(base_3p) if base_3p is not None else None
    kind = schema.AGENT_KIND_3P
    registry = ClaudeRegistryAdapter(home, salt)
    extra = None
    if watch is not None:
        registry = claude_3p.MultiRootRegistry(registry, watch, lambda root: ClaudeRegistryAdapter(
            root.path, salt, agent_kind=kind, root_key=root.key, chain=root.chain))

        def extra():
            return [Root(r.path, r.key, kind, r.chain) for r in watch.roots()]
    options = {"batch_lines": 500, "batch_bytes": 2 * 1024 * 1024, **transcript_kwargs}
    adapters = {
        "claude.registry": registry,
        "claude.transcript": ClaudeTranscriptAdapter(home, salt, titles=titles, suggest=suggest, extra_roots=extra,
                                                     root_touched=watch.touches if watch is not None else None,
                                                     **options),
    }
    if data_dir is not None:
        roots = []
        if watch is not None:
            # agent-mode entries name sessions whose transcripts are under their own roots (kind claude-code-3p); the
            # Code-tab's name sessions whose transcripts are in the shared ~/.claude (kind claude-code, so the run ids
            # match): those are marked enterprise by run.info.instance, read at serve time
            roots += [IndexRoot("3p:agent-mode", base_3p, "agent-mode", kind, orgs=watch.orgs, instance="enterprise"),
                      IndexRoot("3p:code-tab", base_3p, "code-tab", "claude-code", instance="enterprise")]
        if lab is not None:
            roots.append(IndexRoot("lab:code-tab", lab, "code-tab", "claude-code", instance="enterprise"))
        adapters["claude.desktop-index"] = ClaudeDesktopIndexAdapter(data_dir, salt, titles=titles, suggest=suggest,
                                                                   extra_roots=roots)
    for name in ("claude.transcript", "claude.desktop-index"):  # wi-p: MissionControl's worktrees -> their launch repo
        if name in adapters:
            adapters[name].launch_fold = launch
    if watch is not None:
        adapters["claude.usage-ledger"] = claude_3p.UsageLedgerAdapter(watch, salt)
    return adapters, watch


def build_focus_watch(adapters: dict, platform: str = sys.platform, reader=None) -> "foreground.FocusWatch | None":
    """5.2 WF: the foreground watch, on Windows and only with the desktop index (whose marks it asks for); else None.
    `reader` is the one test seam (None: the real reader, which refuses to run under tests)."""
    if platform != "win32" or "claude.desktop-index" not in adapters:
        return None
    return foreground.FocusWatch(reader)


def finish_run_change(current: agents_settings.AgentsSettings, body: dict, tracker, now: datetime):
    """5.3 E2b item 7, the one rule for a Mark finished change (the collector's command and the demo stand-in both call
    it): the new settings, or (400, {"error": word}) when refused. {"run_id": "<uuid>", "finished": true} marks an idle
    run finished (projections.finishable), at `now` or the run's newest meaningful activity, whichever is later; marks of
    runs the tracker no longer holds are dropped first. A run with no row is refused with "unknown run"; a working,
    waiting, ended or stale one with "run busy". {"finished": false} removes the mark ("not marked" when there is none)."""
    import dataclasses
    from .your_turn import FOCUS_SKEW_S
    run_id, finish = body.get("run_id"), body.get("finished")
    if not (isinstance(run_id, str) and schema.UUID_RX.fullmatch(run_id)) or type(finish) is not bool:
        return 400, {"error": "invalid request"}
    if not finish:
        if not any(mark[0] == run_id for mark in current.finished_runs):
            return 400, {"error": "not marked"}
        return agents_settings.without_finished_run(current, run_id)
    row = tracker.snapshot(now, relevant_only=True).get(run_id)
    if row is None:
        return 400, {"error": "unknown run"}
    if not projections.finishable(row):
        return 400, {"error": "run busy"}
    # (review finding 5) an activity time past now (a skewed clock, a planted time) counts at most FOCUS_SKEW_S ahead,
    # so a real new turn soon after still lifts the mark
    cap = projections._ts(now.timestamp() + FOCUS_SKEW_S)
    at = max(projections._ts(now.timestamp()), min(tracker._meaningful_activity().get(run_id, ""), cap),
             min(row.last_active, cap))
    kept = tuple(m for m in current.finished_runs if m[0] in tracker._runs)
    return agents_settings.with_finished_run(dataclasses.replace(current, finished_runs=kept), run_id, at)


# --- main ----------------------------------------------------------------------------------------------------------------------
def main(argv=None, env=None) -> int:
    env = os.environ if env is None else env
    try:
        args = parse_args(argv, env)
    except SystemExit as exit_:
        return EXIT_SECURITY if exit_.code else EXIT_OK
    _QUIET[0] = bool(args.background)
    try:
        return _main(args, env)
    finally:
        _QUIET[0] = False


def _main(args: argparse.Namespace, env) -> int:
    local = env.get("LOCALAPPDATA")
    try:
        default = default_path(env)
    except Exception:
        default = None
    if args.store is None and default is None:
        _say("refusing to start: LOCALAPPDATA is not set")
        return EXIT_SECURITY
    store_path = Path(args.store) if args.store else default
    if store_path.suffix != Path(STORE_FILE).suffix:
        _say("refusing to start: the store must be a .sqlite3 file")
        return EXIT_SECURITY
    secret_dir = Path(args.secret_dir) if args.secret_dir else (Path(local) / "MissionControl" if local else None)
    if secret_dir is None:
        _say("refusing to start: no secret folder")
        return EXIT_SECURITY
    mutex = NamedMutex(mutex_name(store_path, default))
    began = time.monotonic()
    deadline = began + args.start_wait  # 5.2 CH: one bound for the mutex, the lock and the port together
    waited_for: list[str] = []  # what this start had to wait for (fixed words), logged once logging is up

    def patient(word, attempt):
        tries = [0]

        def counted():
            tries[0] += 1
            if tries[0] == 2:  # (review 4) a console start says why it is quiet; --background prints nothing
                _say(f"the {word} is held; waiting up to {args.start_wait:g} s for the old collector to let go")
            return attempt()
        result = retry_until(counted, deadline)
        if result and tries[0] > 1:
            waited_for.append(word)
        return result

    if not patient("mutex", mutex.acquire):
        _say("another collector is already running")
        note_refused_start(store_path.parent, waited_line(INSTANCE_LINE, args.start_wait))  # A7: one line in its log
        return EXIT_INSTANCE
    lock = server = store = log_handler = None
    collector = None
    watch_stop = threading.Event()  # 5.2 CH: ends the channel watchdog when main ends (--once, an in-process caller)
    serving = False
    try:
        folder = store_path.parent
        ensure_private_dir(secret_dir, name="secret folder")
        ensure_private_dir(folder, name="store folder")
        try:
            key = channel.ensure_secret(secret_dir)
            ingest_key = hook_ingest.ensure_ingest_token(secret_dir)  # A5: same rules, same exit 2
        except channel.SecretError as error:
            raise StartupError(EXIT_SECURITY, str(error)) from None
        lock = FileLock(folder / LOCK_FILE)
        if not patient("lock", lock.acquire):
            lock = None
            raise StartupError(EXIT_INSTANCE, "another collector is already running")
        if not args.no_channel:
            def bind():
                try:
                    return channel.ChannelServer(args.port, [])
                except OSError:
                    return None
            server = patient("port", bind)
            if server is None:
                raise StartupError(EXIT_PORT, f"port {args.port} on 127.0.0.1 is in use; not starting "
                                              "(no fallback port)")
        log_handler = _setup_logging(folder)
        if waited_for:  # 5.2 CH: fixed words and seconds only
            log.info("start waited %.1f s for %s", time.monotonic() - began, "+".join(waited_for))
        salt = Salt.load_or_create(folder)
        store = Store(store_path, salt, require_private=True, checkpoint_every=0)
        # A3b: the settings file lives next to the store (same private folder); a bad or missing one means no labels and
        # titles off. `holder` lets the adapters read the switch the collector owns (built below).
        settings_file = folder / agents_settings.SETTINGS_FILE
        settings = agents_settings.load(settings_file)
        holder: dict = {"titles": lambda: False}

        def titles() -> bool:
            return holder["titles"]()

        book = suggestions.SuggestionBook()  # A3c: folder-name suggestions, this process's memory only
        home = Path(args.claude_dir) if args.claude_dir else Path.home() / ".claude"
        data_dir = Path(args.claude_data_dir) if args.claude_data_dir else (Path(local) / "Claude-Data" if local else None)
        adapters, watch = build_claude_adapters(home, data_dir, salt, titles=titles, suggest=book.note,
                                                base_3p=enterprise_dir(args, local), lab=lab_dir(args, env),
                                                launch=launch_fold(folder, env))  # wi-p
        # A6: Antigravity, transcripts ~5 s then the summaries DB ~10 s (in that order: the DB reads the transcript cursors).
        # A missing folder is "source absent" (counted), not an error. MC_ANTIGRAVITY_DIR points tests at a temp tree.
        from .adapters.antigravity import AntigravitySummariesAdapter, AntigravityTranscriptAdapter
        gemini = Path(env["MC_ANTIGRAVITY_DIR"]) if env.get("MC_ANTIGRAVITY_DIR") else Path.home() / ".gemini" / "antigravity"
        adapters["antigravity.transcript"] = AntigravityTranscriptAdapter(gemini, salt, batch_lines=500,
                                                                          batch_bytes=2 * 1024 * 1024, titles=titles,
                                                                          suggest=book.note)
        # the DB is read from private copies in <store folder>\tmp (hardened, checked private; leftovers swept at start)
        copy_dir = folder / "tmp"
        ensure_private_dir(copy_dir, name="antigravity copy folder")
        adapters["antigravity.summaries"] = AntigravitySummariesAdapter(gemini, salt, copy_dir=copy_dir, titles=titles,
                                                                         suggest=book.note)
        collector = Collector(store, adapters, cadence={"antigravity.transcript": 5.0, "antigravity.summaries": 10.0},
                              settings_path=settings_file, settings=settings)
        collector.watch = watch
        # 5.2 WF: a Claude window coming to the front marks the chat open in it as seen (Windows only; the reader refuses
        # under tests, so a test's collector only counts failed reads)
        collector.focus = build_focus_watch(adapters)
        holder["titles"] = collector.titles_on
        collector.suggestions = book
        collector.start_scan()
        collector.purge_titles_if_off()
        # B1: the presence key's public half and its tamper baseline live next to the store (the same private folder).
        # Checked now, before serving: a key swapped while the collector was down turns presence off at this start.
        from . import presence as presence_mod
        collector.presence = presence_mod.Presence(folder)
        collector.presence.start()
        collector.hello_gate = hello_gate.HelloGate(collector.presence)  # 5.2 AS: wipe, autostart off, desk pairing
        launcher = build_launcher(collector, folder, salt, secret_dir) if server is not None else None  # B7
        if launcher is not None:
            wire_owned_sessions(collector.adapters, launcher)  # display fix round: its processes' registry entries
            # C2: the restart job's hooks, set before the launcher starts (its start reads the helper's result file)
            try:
                launcher.restart = restart_hooks(collector, folder, args.port, secret_dir)
            except Exception as error:  # noqa: BLE001 - no restart from the app (refused with a sentence); runs go on
                log.warning("restart hooks not built %s", type(error).__name__)
            run_launch_monitor(collector, launcher)  # B7: re-adopts, then ticks; serves once started
        if server is not None:
            # 5.2 CM: the desk's state (its log and the open request beside the settings file) and its own principal
            collector.desk = desk.DeskState(secret_dir, settings_file)
            desk_principal = desk.DeskPrincipal(secret_dir, forbidden=(key, ingest_key))
            for route in build_routes(collector, key) + hook_ingest.attach(collector, secret_dir, ingest_key, salt) \
                    + launch_routes(collector, key) + [desk.desk_route(collector, desk_principal)]:  # B7; 5.2 CM
                server.routes_by_path.setdefault(route.path, {})[route.method] = route
            collector.ingest.loop_parent = functools.partial(loop_parent_of, collector)  # C5b (item 11)
            collector.channel_counters = server.counters
            # 5.2 CH: serve() restarts a failed accept loop (bounded); the watchdog ends a collector whose loop stopped
            threading.Thread(target=server.serve, kwargs={"poll_interval": 0.2}, name="channel",
                             daemon=True).start()
            serving = True
            watchdog = channel.AcceptWatchdog(server)
            threading.Thread(target=watchdog.run, args=(watch_stop, functools.partial(on_stuck, collector)),
                             kwargs={"on_error": functools.partial(os._exit, EXIT_STUCK)},
                             name="channel-watchdog", daemon=True).start()
        install_console_handler(collector)
        log.info("start once=%s channel=%s", args.once, server is not None)
        _say(f"running (pid {os.getpid()}{'' if server is None else f', port {args.port}'})")
        if args.once:
            collector.run_once()
        else:
            collector.run()
        return getattr(collector, "exit_code", EXIT_OK)  # 5.2 CH: EXIT_STUCK when the watchdog stopped it
    except StartupError as error:
        _say(f"refusing to start: {error} check failed" if error.code == EXIT_SECURITY else str(error))
        if error.code in (EXIT_INSTANCE, EXIT_PORT):  # A7: a windowless start leaves its reason in the log
            note_refused_start(store_path.parent, waited_line(INSTANCE_LINE if error.code == EXIT_INSTANCE
                                                              else PORT_LINE, args.start_wait))
        return error.code
    except KeyboardInterrupt:
        return EXIT_OK
    except Exception as error:
        _say(f"stopped by an unexpected error ({type(error).__name__})")
        log.error("unexpected error %s", type(error).__name__)
        return EXIT_ERROR
    finally:
        watch_stop.set()  # (before the channel stops: a stopped loop must not look stuck to it)
        if server is not None:
            if serving:
                server.stop()  # 5.2 CH: bounded (a wedged accept loop never ends, and shutdown() would wait forever)
            server.server_close()
        if store is not None:
            try:
                store.checkpoint("TRUNCATE")
            finally:
                store.close()
        if lock is not None:
            lock.release()
        mutex.release()
        if collector is not None:
            log.info("stop")
            collector.done.set()
        if log_handler is not None:
            logging.getLogger("core.agents").removeHandler(log_handler)
            log_handler.close()


if __name__ == "__main__":
    sys.exit(main())
