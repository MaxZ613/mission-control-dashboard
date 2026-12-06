"""The one live-progress contract for every long run (5.2 RW, docs/briefs/s5-2-rw-run-watch.md), and its one writer.

This docstring is the single written source of the contract. A new long-running tool writes its progress through this
module; no tool keeps a second progress format.

Where: `<the checkout the run is in>/.mc/test-progress-<run>.json`, `<run>` a uuid (core/agents/eta.py's
PROGRESS_NAME_RX). A worktree's run writes in that worktree, never in the main checkout. Finders look in the main
checkout and its side-session worktrees (core/agents/eta.progress_folders, the one directory walk).

What: one JSON object, ASCII, at most MAX_BYTES. Numbers, times and fixed words only: never a test name, a path, a
message or a log line.
  * Always: `v` (VERSION), `suite` ("pytest" | "mutants" | "remote"), `run` (the uuid in the name), `pid` (the
    writing process: a dead pid while the file remains is a crash), `started` and `updated` (UTC, utc_iso_ms),
    `total` (an int, or null until known), `done`, `failed` (ints).
  * Optional, any suite: `minutes_left` (a number, or null: the writer's own estimate of the time still to go).
  * Optional, planted bugs ("mutants"): `caught`, `survived`, `timed_out` (ints; `failed` is survived + timed_out).
  * Optional, any suite: `moved` (UTC, utc_iso_ms): when the run last moved (its counts, or a mirrored run's log),
    which the watcher judges a stall on; without it, `updated`.
  * Optional, a mirrored spare-PC run ("remote"): `host` ("spare") and `state` ("running" | "error" | "ended").
  * Optional, a planted-bug run (5.2 FF): `phase`, one of PHASES ("checking the base" | "building the test map" |
    "running planted bugs"): what the run is doing now.
  * The pytest recorder (tools/test_record_pytest.py, 5.2 TP) also writes `tested` (UTC: when the tests began) and
    `scope` ("suite" | "focused"). core/agents/eta.parse_progress is the stricter reader of that pytest subset (exactly
    the recorder's keys; the Agents page's estimate reads only those files, it refuses any other suite); read_body
    below is the contract's own, looser reader for every suite.

How: written atomically through core/atomic_write.py (5.3 FX1: a temp file beside it, flushed, then os.replace: a
reader never sees half of it), rewritten while the
run goes (a heartbeat keeps `updated` fresh even while one long step runs), and removed when a local run ends (tried
UNLINK_TRIES times: a reader may hold it for a moment on Windows). A run's start removes its checkout's progress files
untouched for LEFTOVER_S (a killed run's leftovers). A failed write or removal never fails the run: one warning line
on stderr at most per run, never the path or the message. A mirrored remote run's file stays after an error (state
"error") until the result is fetched (or, untouched for LEFTOVER_S, the next start in that checkout sweeps it and
the watcher ignores it), so a watcher sees it. A non-pytest writer retries a refused write WRITE_TRIES times (a
reader may hold the file a moment on Windows; a mirror's last state must not be lost).

Stdlib only (plus core/atomic_write.py, itself stdlib only, loaded by path): the pytest plugin, the mutation tool
and the remote tool's local side all import it.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

VERSION = 1
RECORD_DIR = ".mc"
PREFIX = "test-progress-"
SUFFIX = ".json"
MAX_BYTES = 2048  # core/agents/eta.MAX_PROGRESS_BYTES
LEFTOVER_S = 3600.0  # a progress file untouched this long is a killed run's leftover: the next start here removes it
UNLINK_TRIES, UNLINK_PAUSE_S = 3, 0.05
WRITE_TRIES = 3  # RunFile: a refused write is tried this often
BEAT_S = 30.0  # a non-pytest writer's heartbeat (the watcher's stall bound is minutes)
SUITE_PYTEST, SUITE_MUTANTS, SUITE_REMOTE = "pytest", "mutants", "remote"
SUITES = (SUITE_PYTEST, SUITE_MUTANTS, SUITE_REMOTE)
STATE_RUNNING, STATE_ERROR, STATE_ENDED = "running", "error", "ended"
STATES = (STATE_RUNNING, STATE_ERROR, STATE_ENDED)
HOST_SPARE = "spare"
REQUIRED = ("v", "suite", "run", "pid", "started", "updated", "total", "done", "failed")
COUNTS = ("caught", "survived", "timed_out")
PHASES = ("checking the base", "building the test map", "running planted bugs")  # 5.2 FF: tools/mutation_check.py's
OPTIONAL = ("minutes_left", "moved", *COUNTS, "host", "state", "phase")
PYTEST_EXTRA = ("tested", "scope")  # the recorder's own (5.2 TP)
TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
MAX_COUNT = 10_000_000


def utc_iso_ms(moment: datetime) -> str:
    """`2026-12-01T10:00:00.000Z` (the agents store's ts shape)."""
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def parse_ts(text) -> float:
    """utc_iso_ms's text as epoch seconds. Raises TypeError or ValueError."""
    return datetime.strptime(text, TS_FORMAT).replace(tzinfo=timezone.utc).timestamp()


def progress_path(root: Path, run: str) -> Path:
    """The run's file in `root` (a checkout)."""
    return Path(root) / RECORD_DIR / f"{PREFIX}{run}{SUFFIX}"


ATOMIC_MODULE = "mc_core_atomic_write"  # core/atomic_write.py, loaded by its path (see atomic_write_module)


def atomic_write_module():
    """5.3 FX1: the one safe-save helper, core/atomic_write.py (stdlib only), loaded by its path beside this folder
    and only when a write happens: so a script run (tools/ as sys.path[0]), a load by path, or a repo whose own `core`
    package shadows ours all get the file beside this one, and --list/--check still need nothing else. A missing file
    is an OSError, which the writers here already treat as a failed write. Kept per source path (the 5.3 FX1 review):
    two copies of this tool in one process each get their own neighbour, never the first one loaded."""
    import hashlib
    source = Path(__file__).resolve().parent.parent / "core" / "atomic_write.py"
    name = f"{ATOMIC_MODULE}_{hashlib.sha256(str(source).encode()).hexdigest()[:12]}"
    module = sys.modules.get(name)
    if module is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, source)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # FileNotFoundError (an OSError) when the file is missing
        module = sys.modules.setdefault(name, module)
    return module


def write_atomic(path: Path, body: dict) -> None:
    """One atomic progress write (core/atomic_write.py: a temp file beside `path`, flushed, then os.replace). Tried
    once: RunFile retries on its own (WRITE_TRIES) and the pytest recorder warns once. Raises OSError."""
    atomic_write_module().write_json(path, body, separators=(",", ":"), ensure_ascii=True, newline="\n",
                                     tries=1, make_dirs=True)


def sweep_leftovers(folder: Path, keep: Path | None = None, leftover_s: float = LEFTOVER_S) -> int:
    """Remove `folder`'s progress files untouched for `leftover_s` (killed runs' leftovers), never `keep`, never a link.
    Never raises; returns how many went."""
    gone = 0
    try:
        entries = list(Path(folder).glob(f"{PREFIX}*{SUFFIX}"))
    except OSError:
        return 0
    cutoff = time.time() - leftover_s
    for old in entries:
        try:
            if old != keep and not old.is_symlink() and old.stat().st_mtime < cutoff:
                old.unlink()
                gone += 1
        except OSError:
            continue
    return gone


def remove(path: Path, tries: int = UNLINK_TRIES, pause_s: float = UNLINK_PAUSE_S) -> OSError | None:
    """Remove the file, tried `tries` times (a reader may hold it for a moment on Windows). A missing file is fine.
    Returns the last error when every try failed, else None."""
    for attempt in range(tries):
        try:
            Path(path).unlink()
            return None
        except FileNotFoundError:
            return None
        except OSError as exc:
            if attempt + 1 < tries:
                time.sleep(pause_s)
            else:
                return exc
    return None


def warn_once(holder, text: str) -> None:
    """The warning-once rule: `text` goes to stderr only if `holder.warned` is not yet set, which it then sets. The
    text names the error's type only, never a path or a message."""
    if not getattr(holder, "warned", False):
        holder.warned = True
        sys.stderr.write(text + "\n")


def _count(value) -> bool:
    return type(value) is int and 0 <= value <= MAX_COUNT


def read_body(raw: bytes) -> dict | None:
    """A progress file's body when it keeps the contract (above), else None. Unknown keys are refused."""
    if len(raw) > MAX_BYTES:
        return None
    try:
        body = json.loads(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(body, dict) or any(k not in body for k in REQUIRED):
        return None
    allowed = set(REQUIRED) | set(OPTIONAL) | (set(PYTEST_EXTRA) if body.get("suite") == SUITE_PYTEST else set())
    if set(body) - allowed or body["v"] != VERSION or body["suite"] not in SUITES:
        return None
    if not isinstance(body["run"], str) or type(body["pid"]) is not int or body["pid"] <= 0:
        return None
    if not (body["total"] is None or _count(body["total"])) or not _count(body["done"]) or not _count(body["failed"]):
        return None
    if any(k in body and not _count(body[k]) for k in COUNTS):
        return None
    left = body.get("minutes_left")
    if left is not None and (type(left) not in (int, float) or not 0 <= left < 1e7):
        return None
    if body.get("state", STATE_RUNNING) not in STATES or body.get("host", HOST_SPARE) != HOST_SPARE:
        return None
    if "phase" in body and body["phase"] not in PHASES:
        return None
    try:
        parse_ts(body["started"])
        parse_ts(body["updated"])
        if body.get("moved") is not None:
            parse_ts(body["moved"])
    except (TypeError, ValueError):
        return None
    return body


def list_files(folder: Path) -> list[tuple[Path, float, dict]]:
    """One `.mc` folder's progress files that keep the contract: (path, modification time, body), newest first. A link,
    an unreadable, oversized or malformed file is skipped. Never raises. (Which folders to look in is
    core/agents/eta.progress_folders' job, not this function's.)"""
    found = []
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return []
    for entry in entries:
        if not (entry.name.startswith(PREFIX) and entry.name.endswith(SUFFIX)):
            continue
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            info = entry.stat(follow_symlinks=False)
            if info.st_size > MAX_BYTES:
                continue
            with open(entry.path, "rb") as handle:
                raw = handle.read(MAX_BYTES + 1)
        except OSError:
            continue  # gone between the listing and the read (the run ended), or held for a moment
        body = read_body(raw)
        if body is not None and entry.name == f"{PREFIX}{body['run']}{SUFFIX}":
            found.append((Path(entry.path), info.st_mtime, body))
    return sorted(found, key=lambda item: item[1], reverse=True)


class RunFile:
    """A non-pytest run's progress file (the planted-bug tool, the remote mirror): `start()`, `update(**fields)` as the
    counts change, `close()` at the end. A heartbeat thread (beat_s; None: off) rewrites it so `updated` stays fresh
    while one long step runs. Fields outside the contract raise ValueError (no second format)."""

    def __init__(self, root: Path, suite: str, *, run: str | None = None, pid: int | None = None, total: int | None = None,
                 beat_s: float | None = BEAT_S, now=None, write=None, label: str = "run progress"):
        if suite not in SUITES:
            raise ValueError(f"unknown suite {suite!r}")
        self.run = run or str(uuid.uuid4())
        self.path = progress_path(root, self.run)
        self.suite = suite
        self.pid = pid or os.getpid()
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.write = write or write_atomic
        self.label = label
        self.beat_s = beat_s
        self.fields: dict = {"total": total, "done": 0, "failed": 0}
        self.started = ""
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.beat: threading.Thread | None = None
        self.closed = False
        self.warned = False

    def body(self) -> dict:
        return {"v": VERSION, "suite": self.suite, "run": self.run, "pid": self.pid, "started": self.started,
                "updated": utc_iso_ms(self.now()), **self.fields}

    def flush(self) -> None:
        with self.lock:  # (the heartbeat writes from its own thread)
            if self.closed:
                return
            for attempt in range(WRITE_TRIES):
                try:
                    self.write(self.path, self.body())
                    return
                except OSError as exc:  # never fails the run
                    if attempt + 1 < WRITE_TRIES:
                        time.sleep(UNLINK_PAUSE_S)
                    else:
                        warn_once(self, f"{self.label}: not written ({type(exc).__name__})")

    def update(self, **fields) -> None:
        unknown = set(fields) - {"total", "done", "failed", *OPTIONAL}
        if unknown:
            raise ValueError(f"not in the progress contract: {sorted(unknown)}")
        if "phase" in fields and fields["phase"] not in PHASES:  # 5.2 FF: a bad word would hide the whole file
            raise ValueError(f"not a phase of the progress contract: {fields['phase']!r}")
        with self.lock:
            self.fields.update(fields)
        self.flush()

    def _beat(self) -> None:
        while not self.stop.wait(self.beat_s):
            self.flush()

    def start(self, **fields) -> "RunFile":
        self.started = utc_iso_ms(self.now())
        sweep_leftovers(self.path.parent, keep=self.path)
        self.update(**fields)
        if self.beat_s and self.beat is None:
            self.beat = threading.Thread(target=self._beat, name="mc-run-progress", daemon=True)
            self.beat.start()
        return self

    def close(self, keep: bool = False) -> None:
        """The run ended: no more writes; the file is removed unless `keep` (a mirrored remote error)."""
        with self.lock:
            self.closed = True
        self.stop.set()
        if self.beat is not None:
            self.beat.join(timeout=2)
        if keep:
            return
        error = remove(self.path)
        if error is not None:
            warn_once(self, f"{self.label}: not removed ({type(error).__name__})")
