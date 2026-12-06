"""The test-run record's pytest side (widget improvements W3, brief wi-d): one `start` and one `end` line per session in
`<main checkout>/.mc/test-runs.jsonl`, which `core/test_health.py` reads for the Build and test health card.

Loaded from tests/conftest.py (`pytest_plugins`); stdlib only (and pytest itself, the host), plus core/safe_git.py for its
git questions.
  * Where: the MAIN checkout's root, also for a run inside a worktree. `git rev-parse --path-format=absolute
    --git-common-dir` (through core/safe_git.py) names `<root>/.git`; the record goes in its parent. If git fails, or
    the common dir is not a `.git` folder, the nearest folder holding pytest.ini or package.json is used.
  * What: test node ids of failing tests and counts only, never test output or messages. One JSON object per line,
    at most MAX_LINE_BYTES (failed ids are dropped from the end until the line fits).
  * How: one os.write of one line under O_APPEND; past ROTATE_BYTES the file is first renamed to test-runs.1.jsonl.
    Writing never fails the run: at most one warning line on stderr.
  * The switch (5.2 RD; the same wording heads frontend/test-reporters/record.ts): MC_TEST_RECORD=1 records wherever
    the run is; MC_TEST_RECORD=0 never records; unset (or any other value) records in the main checkout and not in a
    linked worktree (its git dir differs from the common dir); if git cannot answer, it records. Read once, at
    the start (of the session). tests/conftest.py sets MC_TEST_RECORD=0 for every test, so a child pytest a test starts never
    writes into the real record; this plugin's own tests point it at tmp_path.
  * dirty: whether tracked files differ from HEAD at the end (`git status --porcelain --untracked-files=no`), null
    when git cannot say; the reader counts only clean runs for its cross-run flaky rule.
  * cut_short: pytest_keyboard_interrupt fired, or exit status 2 (interrupted) without a collection error (pytest
    also exits 2 on a broken import: that run failed, it was not cut short). One more stop counts as failed, not cut
    short (TS): pytest-xdist's controller ending the run with its own Interrupted (xdist.dsession, exit 2, message
    "stopping after N failures") with at least one failure or error recorded, which is how -x and --maxfail end under
    -n. Every other stop keeps the rule before: pytest's own Interrupted in a plain run (--sw; a plain -x exits 1
    anyway), and any other xdist stop (a worker's Ctrl-C, too many crashed workers) are cut short when they exit 2.
    A run killed outright leaves a start
    with no end; the reader counts that as cut short after 2 h, or once a newer run of the suite started.

The live progress file (5.2 TP, docs/briefs/s5-2-tp-test-progress.md) is a separate, smaller thing: a HINT, not a record.
Its contract and its writing (the atomic write, the name, the leftover sweep, the removal, the warning-once rule) live in
tools/run_progress.py since 5.2 RW, shared with every other long run; this plugin only calls them.
  * While a run goes, `<the checkout the run is in>/.mc/test-progress-<run>.json` (config.rootpath: a worktree's run
    writes in that worktree, never in the main checkout) holds the run's counts so far: {"v", "suite", "run", "pid",
    "started", "updated", "scope", "total", "done", "failed"}. Numbers, times and fixed words only; never a test name.
    `scope` is "focused" or "suite" by core/agents/test_scope.pytest_focused (5.2 SL: the one rule the transcript
    adapter's classify_scope also applies to the command words; a folder, a file, a node id, -k, -m, --lf, -x ... are
    focused), read here from pytest's own invocation words. `total` is the collected count (null until
    collection ends; under xdist, the first worker's collection), `done` the tests whose teardown has reported,
    `failed` the tests with any failed phase.
  * Written whatever MC_TEST_RECORD says (it is a live hint the Agents page reads, core/agents/eta.py, and is gone at
    the end), by the xdist controller only (workers write nothing), atomically (a temp file, then os.replace), at most
    every PROGRESS_EVERY_S (and once when collection ends), and removed when the session finishes. A failed write never
    fails the run: at most one warning line on stderr; later writes still try (a reader may have held the file).
    The removal at the end is tried UNLINK_TRIES times; a run's start removes this checkout's progress files untouched
    for LEFTOVER_S (a killed run's leftovers).
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest  # the host: only for hookimpl(optionalhook=True) on xdist's hook (5.2 TP)

try:  # 5.2 RW: the one progress contract and writer (tools/run_progress.py); the recorder only calls it
    from tools import run_progress
except ImportError:  # loaded by path, without the repo root on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import run_progress

SUITE = "pytest"
VERSION = 1
ENV_SWITCH = "MC_TEST_RECORD"
RECORD_DIR = ".mc"
RECORD_NAME = "test-runs.jsonl"
ROTATED_NAME = "test-runs.1.jsonl"
MAX_LINE_BYTES = 8 * 1024
ROTATE_BYTES = 1024 * 1024
MAX_FAILED_IDS = 50
MAX_ID_CHARS = 300
GIT_TIMEOUT_S = 5.0  # each of the plugin's three git questions; a stalled git costs the run at most this, never a failure
ROTATED_FRESH_S = 60.0  # a rotated file this new means another run just rotated: do not rotate over it
ROOT_MARKERS = ("pytest.ini", "package.json")
EXIT_INTERRUPTED = 2
XDIST_STOP_MODULE = "xdist.dsession"  # where pytest-xdist's controller-side Interrupted is defined
XDIST_MAXFAIL_TEXT = "stopping after "  # its message when -x / --maxfail stopped the run ("stopping after 1 failures")
SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
PROGRESS_PREFIX = run_progress.PREFIX  # 5.2 TP: <checkout>/.mc/test-progress-<run>.json (core/agents/eta.py reads it)
PROGRESS_VERSION = run_progress.VERSION
PROGRESS_EVERY_S = 5.0  # at most one progress write this often (plus one when collection ends)
UNLINK_TRIES, UNLINK_PAUSE_S = run_progress.UNLINK_TRIES, run_progress.UNLINK_PAUSE_S  # the end-of-run removal's tries
LEFTOVER_S = run_progress.LEFTOVER_S  # untouched this long: a killed run's leftover, the next run here removes it
TEST_FILE_EXT = (".py",)  # a positional argument ending so names a test file: a focused run (classify_scope's rule)
SCOPE_SUITE, SCOPE_FOCUSED = "suite", "focused"


def enabled(env, start: Path) -> bool:
    """The switch (see the header): "1" on, "0" off, otherwise on unless `start` is in a linked worktree."""
    value = (os.environ if env is None else env).get(ENV_SWITCH)
    if value == "1":
        return True
    if value == "0":
        return False
    return linked_worktree(start) is not True  # None (git cannot answer): on, as before RD


def utc_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _git_lines(start: Path, args: list[str]) -> list[str] | None:
    """One git question through core/safe_git.py: its output's non-empty lines, or None (git missing, refused, failed)."""
    try:
        from core import safe_git

        answer = safe_git.run(start, args, timeout=GIT_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - the record never fails a run
        return None
    if not answer.ok:
        return None
    return [line.strip() for line in answer.text().splitlines() if line.strip()]


def _git(start: Path, args: list[str]) -> str | None:
    """One git question's first output line, or None."""
    lines = _git_lines(start, args)
    return lines[0] if lines else None


def _same_folder(a: str, b: str) -> bool:
    try:
        return os.path.normcase(Path(a).resolve()) == os.path.normcase(Path(b).resolve())
    except (OSError, RuntimeError, ValueError):
        return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def linked_worktree(start: Path) -> bool | None:
    """Whether `start` is in a linked worktree (git dir != common dir), or None when git cannot answer (5.2 RD)."""
    lines = _git_lines(start, ["rev-parse", "--absolute-git-dir", "--path-format=absolute", "--git-common-dir"])
    if lines is None or len(lines) != 2:
        return None
    return not _same_folder(lines[0], lines[1])


def marker_root(start: Path) -> Path:
    """The nearest folder (start or above) holding pytest.ini or package.json; `start` if none does."""
    for folder in (start, *start.parents):
        if any((folder / name).is_file() for name in ROOT_MARKERS):
            return folder
    return start


def record_root(start: Path) -> Path:
    """The main checkout's root: the parent of git's common dir when that is a `.git` folder, else marker_root."""
    common = _git(start, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    if common:
        path = Path(common)
        if path.is_absolute() and path.name.lower() == ".git" and path.is_dir():
            return path.parent
    return marker_root(start)


def head_commit(start: Path) -> str | None:
    """HEAD's sha in `start` (the worktree being tested), or None."""
    sha = _git(start, ["rev-parse", "HEAD"])
    return sha if sha and SHA.fullmatch(sha) else None


def working_tree_dirty(start: Path) -> bool | None:
    """Whether tracked files in `start` differ from HEAD (uncommitted edits), or None when git cannot say. Untracked
    files are left out: they are rarely the code under test, and listing them is slow in a big tree."""
    try:
        from core import safe_git

        answer = safe_git.run(start, ["status", "--porcelain", "--untracked-files=no"], timeout=GIT_TIMEOUT_S)
    except Exception:  # noqa: BLE001 - the record never fails a run
        return None
    return bool(answer.text().strip()) if answer.ok else None


def capped_ids(ids) -> list[str]:
    """At most MAX_FAILED_IDS ids, each at most MAX_ID_CHARS characters (longer ones are cut), in order, no repeats."""
    out: list[str] = []
    for node in ids:
        if not isinstance(node, str) or not node:
            continue
        node = node[:MAX_ID_CHARS]
        if node not in out:
            out.append(node)
        if len(out) >= MAX_FAILED_IDS:
            break
    return out


def build_line(entry: dict) -> bytes | None:
    """One record line (compact JSON, ASCII, LF) of at most MAX_LINE_BYTES; failed ids are dropped from the end until it
    fits. None if it cannot fit (it always can without failed ids)."""
    entry = dict(entry)
    if "failed_ids" in entry:
        entry["failed_ids"] = capped_ids(entry["failed_ids"])
    while True:
        line = (json.dumps(entry, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
        if len(line) <= MAX_LINE_BYTES:
            return line
        if not entry.get("failed_ids"):
            return None
        entry["failed_ids"] = entry["failed_ids"][:-1]


def _fresh(rotated: Path) -> bool:
    """The rotated file was written in the last ROTATED_FRESH_S: another run rotated a moment ago (two runs that both saw
    a full file must not both rotate, or the second would replace the full file with a nearly empty one)."""
    try:
        return time.time() - rotated.stat().st_mtime < ROTATED_FRESH_S
    except OSError:
        return False


def append_line(directory: Path, line: bytes) -> None:
    """Append `line` to directory/RECORD_NAME with ONE os.write under O_APPEND, rotating first past ROTATE_BYTES.
    Raises OSError (the caller turns it into one warning)."""
    directory.mkdir(exist_ok=True)
    record = directory / RECORD_NAME
    rotated = directory / ROTATED_NAME
    try:  # a failed rotation never loses this line: it is appended to the current file anyway
        if record.stat().st_size >= ROTATE_BYTES and not _fresh(rotated):
            os.replace(record, rotated)
            os.utime(rotated)  # marks the rotation, so a run rotating at the same moment leaves this file alone
    except OSError:
        pass
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0)
    fd = os.open(record, flags, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


class Recorder:
    """The session's record: counts from the reports, the two lines at start and finish."""

    def __init__(self, rootpath: Path, env=None, mono=time.monotonic, now=None):
        self.rootpath = Path(rootpath)
        self.on = enabled(env, self.rootpath)  # read once: tests/conftest.py switches it off inside each test
        self.mono = mono
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.run = str(uuid.uuid4())
        self.directory: Path | None = None
        self.started_at = ""
        self.started_mono = 0.0
        self.counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
        self.failed_ids: list[str] = []
        self.interrupted = False
        self.stopped = False  # TS: pytest-xdist's controller stopped the session (its own Interrupted), never a Ctrl-C
        self.collect_errors = 0
        self.warned = False

    def _write(self, entry: dict) -> None:
        line = build_line(entry)
        try:
            if line is None or self.directory is None:
                raise OSError("no line")
            append_line(self.directory, line)
        except OSError as exc:
            if not self.warned:  # one line at most, never the path or the message (it could name one)
                self.warned = True
                sys.stderr.write(f"test record: not written ({type(exc).__name__})\n")

    def _failed(self, nodeid: str) -> None:
        if len(self.failed_ids) < MAX_FAILED_IDS and nodeid and nodeid[:MAX_ID_CHARS] not in self.failed_ids:
            self.failed_ids.append(nodeid[:MAX_ID_CHARS])

    # --- pytest hooks ---------------------------------------------------------------------------------------------------
    def pytest_sessionstart(self, session) -> None:
        if not self.on:
            return
        self.started_mono = self.mono()
        self.started_at = utc_iso(self.now())
        self.directory = record_root(self.rootpath) / RECORD_DIR
        self._write({"v": VERSION, "suite": SUITE, "run": self.run, "event": "start", "started_at": self.started_at})

    def pytest_runtest_logreport(self, report) -> None:
        if report.when == "call":
            if report.passed:
                self.counts["passed"] += 1
            elif report.failed:
                self.counts["failed"] += 1
                self._failed(report.nodeid)
            else:
                self.counts["skipped"] += 1
        elif report.failed:  # setup or teardown
            self.counts["errors"] += 1
            self._failed(report.nodeid)
        elif report.when == "setup" and report.skipped:
            self.counts["skipped"] += 1

    def pytest_collectreport(self, report) -> None:
        if report.failed:
            self.counts["errors"] += 1
            self.collect_errors += 1
            self._failed(report.nodeid)

    def pytest_keyboard_interrupt(self, excinfo) -> None:
        # pytest stops on collection errors by raising Session.Interrupted (a KeyboardInterrupt) through this hook too:
        # that run failed, it was not cut short
        if excinfo.typename != "Interrupted":
            self.interrupted = True
        elif (getattr(excinfo.type, "__module__", None) == XDIST_STOP_MODULE
              and str(excinfo.value).startswith(XDIST_MAXFAIL_TEXT)):
            self.stopped = True  # TS: pytest-xdist's controller stopped the run at --maxfail (see pytest_sessionfinish)

    def pytest_sessionfinish(self, session, exitstatus) -> None:
        if not self.on or self.directory is None:
            return
        exit_code = int(exitstatus)
        entry = {
            "v": VERSION, "suite": SUITE, "run": self.run, "event": "end", "started_at": self.started_at,
            "duration_s": round(max(0.0, self.mono() - self.started_mono), 2), **self.counts, "exit": exit_code,
            "cut_short": self.interrupted or (exit_code == EXIT_INTERRUPTED and not self.collect_errors), "commit": head_commit(self.rootpath),
            "dirty": working_tree_dirty(self.rootpath), "failed_ids": self.failed_ids,
        }
        # TS: xdist's controller stops a -x / --maxfail run with its own Interrupted (exit 2) where a plain run exits 1:
        # with a failure or an error recorded, that run failed, it was not cut short. Any other stop keeps the rule above.
        if self.stopped and not self.interrupted and (self.counts["failed"] or self.counts["errors"]):
            entry["cut_short"] = False
        self._write(entry)


utc_iso_ms = run_progress.utc_iso_ms  # the agents store's ts shape (schema.TS_RX): `2026-12-01T10:00:00.000Z`


def _scope_rule():
    """The one rule both sides use (core/agents/test_scope.py: stdlib only), or None when it cannot be imported."""
    try:
        from core.agents import test_scope

        return test_scope
    except Exception:  # noqa: BLE001 - a hint never fails a run
        return None


def run_scope(args, keyword, words=None) -> str:
    """5.2 SL: the run's scope by the SAME rule the transcript adapter applies to the command words
    (core/agents/test_scope.pytest_focused). `words` are pytest's own invocation words (config.invocation_params.args:
    options and all); without them (a caller that has only the parsed pieces) they are rebuilt from -k and the
    positional arguments. A -k that came from a config file (not in the words) still makes the run focused."""
    rule = _scope_rule()
    has_keyword = isinstance(keyword, str) and bool(keyword.strip())
    if rule is None:  # (cannot happen in this repo) the old, narrower rule
        return SCOPE_FOCUSED if has_keyword or any(
            "::" in str(a) or str(a).lower().endswith(TEST_FILE_EXT) for a in args or ()) else SCOPE_SUITE
    if words is None:
        words = (["-k", keyword] if has_keyword else []) + [str(a) for a in args or ()]
    return SCOPE_FOCUSED if has_keyword or rule.pytest_focused(words) else SCOPE_SUITE


write_progress = run_progress.write_atomic  # 5.2 RW: one atomic write; raises OSError (the caller warns once)


class Progress:
    """5.2 TP: the run's live progress file (see the header). A hint, never a record: written whatever MC_TEST_RECORD
    says, removed at the end, and a failure only warns once."""

    def __init__(self, rootpath: Path, scope: str, run: str | None = None, mono=time.monotonic, now=None,
                 every_s: float = PROGRESS_EVERY_S, write=None, beat_s: float | None = None):
        self.run = run or str(uuid.uuid4())
        self.path = run_progress.progress_path(rootpath, self.run)
        self.scope = scope if scope in (SCOPE_SUITE, SCOPE_FOCUSED) else SCOPE_SUITE
        self.mono = mono
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.every_s = every_s
        self.write = write or write_progress
        self.started = ""
        # 5.2 TP pace (self-review): when the tests began (the collection's end: start-up and collection are not test
        # time, so the run's own rate leaves them out) and when the counts last moved (the rate is measured to there)
        self.tested: str | None = None
        self.moved = ""
        self.beat_s = beat_s  # (self-review) a heartbeat rewrites the file this often, so a long test is not "dead"
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.beat: threading.Thread | None = None
        self.total: int | None = None
        self.done = 0
        self.failed_ids: set[str] = set()
        self.last = None  # monotonic time of the last write, None before the first
        self.closed = False  # the session finished: no write after the file's removal
        self.warned = False  # a write failed once (warned); later writes still try (a reader may have held the file)
        self.wrote = False
        self.made_dir: bool | None = None  # whether this run created .mc (it removes it again when left empty)

    def body(self) -> dict:
        return {"v": PROGRESS_VERSION, "suite": SUITE, "run": self.run, "pid": os.getpid(), "started": self.started,
                "tested": self.tested, "moved": self.moved or self.started, "updated": utc_iso_ms(self.now()),
                "scope": self.scope, "total": self.total, "done": self.done, "failed": len(self.failed_ids)}

    def flush(self, force: bool = False) -> None:
        with self.lock:  # (the heartbeat writes from its own thread)
            if self.closed:
                return
            at = self.mono()
            if not force and self.last is not None and at - self.last < self.every_s:
                return
            self.last = at
            if self.made_dir is None:
                self.made_dir = not self.path.parent.exists()
            try:
                self.write(self.path, self.body())
                self.wrote = True
            except OSError as exc:  # never fails the run; one line at most, never the path or the message
                run_progress.warn_once(self, f"test progress: not written ({type(exc).__name__})")

    def _beat(self) -> None:
        while not self.stop.wait(self.beat_s):
            self.flush(force=True)

    def _moved(self) -> None:
        self.moved = utc_iso_ms(self.now())

    def _tested(self) -> None:
        self.tested = utc_iso_ms(self.now())
        self.moved = self.tested

    # --- pytest hooks ---------------------------------------------------------------------------------------------------
    def sweep(self) -> int:
        """(Self-review) remove this checkout's progress files untouched for LEFTOVER_S: a killed run's leftovers (the
        reader already ignores them; this only keeps .mc tidy). Never fails the run; returns how many went."""
        return run_progress.sweep_leftovers(self.path.parent, keep=self.path, leftover_s=LEFTOVER_S)

    def pytest_sessionstart(self, session) -> None:
        self.started = utc_iso_ms(self.now())
        self.sweep()
        self.flush(force=True)
        if self.beat_s and self.beat is None:
            self.beat = threading.Thread(target=self._beat, name="mc-test-progress", daemon=True)
            self.beat.start()

    def pytest_collection_finish(self, session) -> None:
        items = getattr(session, "items", None)
        if items:  # a plain run's own collection (the xdist controller collects nothing: see the next hook)
            self.total = len(items)
            self._tested()
            self.flush(force=True)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids) -> None:
        if self.total is None and isinstance(ids, (list, tuple)):  # every worker collects the same tests: the first
            self.total = len(ids)
            self._tested()
            self.flush(force=True)

    def pytest_runtest_logreport(self, report) -> None:
        if report.failed and isinstance(report.nodeid, str):
            self.failed_ids.add(report.nodeid)
            self._moved()
        if report.when == "teardown":
            self.done += 1
            self._moved()
            self.flush()

    def pytest_sessionfinish(self, session, exitstatus) -> None:
        with self.lock:
            self.closed = True
        self.stop.set()
        if self.beat is not None:
            self.beat.join(timeout=2)
        error = run_progress.remove(self.path, UNLINK_TRIES, UNLINK_PAUSE_S)  # (self-review) a reader may hold it a moment
        if error is not None and self.wrote:
            run_progress.warn_once(self, f"test progress: not removed ({type(error).__name__})")
        if self.made_dir:  # a run that found no .mc leaves none behind (the record, when on, makes its own)
            try:
                self.path.parent.rmdir()  # only when empty
            except OSError:
                pass


def pytest_configure(config) -> None:
    if hasattr(config, "workerinput"):  # an xdist worker: the controller records the run
        return
    if getattr(config.option, "collectonly", False):  # nothing ran: not a test run
        return
    config.pluginmanager.register(Recorder(config.rootpath), "mc-test-record")
    # 5.2 TP: the live progress hint, whatever MC_TEST_RECORD says (the record above reads the switch itself)
    scope = run_scope(getattr(config, "args", ()), getattr(config.option, "keyword", ""),
                      getattr(getattr(config, "invocation_params", None), "args", None))
    config.pluginmanager.register(Progress(config.rootpath, scope, beat_s=PROGRESS_EVERY_S), "mc-test-progress")
