"""Stage 5.2 ETA: when a background test run should finish (docs/briefs/s5-2-eta.md).

An idle run whose open background work is a test run ("Idle · tests running", 5.2 BG) also says roughly when that run
should finish, from how long the same kind of run took before in the same repo. Numbers and times only: this module reads
the tracker's BG items (a start ts, an end ts and a fixed label each) and each run's repo key, and serves a start ts, the
usual duration and a range in seconds, and how many runs the estimate rests on. The views compute "minutes left" from
their own clock, so nothing served goes stale.

  * History: the tracker's finished "tests" items, per repo AND scope (fix round: "suite" or "focused", the adapter's
    bg.started.scope; an older item without it is "suite"), so a quick run of one test file and a full suite never share
    one estimate. Only REAL ends count: an item whose stored bg.ended is its completion notice (any status, a failed
    run too). A stop (bg.ended.how "stop": the run was abandoned) or a start that never ran ("error") is not a measured
    duration (fix round: the planner's decision); an older end without `how` counts as before. An item closed by the
    cap, by staleness, by its session's exit or by its parent stopping it has no stored end (or a late one, after the
    view had closed it), so it is no measured duration. A duration under MIN_MEASURED_S is not one either.
  * The repo key: repo_of, the rule the views name a run's project by (api._project_of, status_route._project): the
    launch repo's project of the run or its nearest launched parent first, else the run's own project label, else its
    nearest parent's, at most MAX_INHERIT up. From facts the tracker keeps (no store read, no new field: the stored
    salted hash or user label). A run with no key gets no estimate and adds to no history.
  * The estimate: the median of the newest LAST_RUNS finished test items of that repo (by their end), needing MIN_RUNS.
    The spread rule: when the interquartile range (the 25th to the 75th percentile, inclusive method) is MORE than
    SPREAD times the median, the range (q1, q3) is served too, and the views show it instead of one number.
  * Bounded: the history keeps at most LAST_RUNS durations per repo and scope, rebuilt from the tracker (so a restart or
    a refold gives the same numbers); the tracker caches it until an event it reads arrives (StatusTracker._eta_rev).
  * Several open test items in one run: the first started is used (pj.bg_tests_since), the one the user waits on.
  * 5.2 TL (docs/briefs/s5-2-turn-label.md): the served estimate also says its `scope` ("suite" | "focused": the
    hover says "Full suite" or "Focused run") and `recent`, the runs it rests on as [end ts, whole seconds] pairs,
    oldest first (times and numbers only; the hover shows the last few). An item WITHOUT a scope (adapter 1.8 and
    older, before the ETA fix round) is no longer history: those runs were full suites and focused runs alike, so
    counting them as "suite" compared a long run with quick focused runs (2026-11-27). An open item without a scope
    gets no estimate (no guess is better than a wrong one).
  * 5.2 TP (docs/briefs/s5-2-tp-test-progress.md): the served estimate also says `progress`, {"done", "total",
    "failed"} or null, from the live progress file the pytest recorder keeps while a run goes
    (tools/test_record_pytest.py: `<checkout>/.mc/test-progress-<run>.json`). How an item finds its file (the
    planner's brief left it to this step): the transcript's cwd is never opened (it is attacker-writable, and stored
    only as a salted hash), so the reader looks only in checkouts it already trusts: the checkout this code runs from
    (the main checkout when it is a side-session worktree) and that checkout's side-session worktrees
    (`<main>/.claude/worktrees/<name>`). A file belongs to an open test item when its scope is the item's and its
    start falls from PROGRESS_EARLY_S before to PROGRESS_LATE_S after the item's start (the Bash call comes first,
    pytest's session a moment later). Open items of a scope that start close together are matched to the live files
    in start order, and only when there are exactly as many files as items (self-review: a foreground run's file, a
    missing file or files that cross make it ambiguous, and ambiguous is null, never another run's counts). A file not updated for PROGRESS_STALE_S, whose
    writer process is gone, or that is missing, malformed or too big reads as null, never as a frozen percentage.
    5.2 SL (docs/briefs/s5-2-sl-scope-progress.md): folder first. A test item says WHERE it ran (bg.started.where:
    "main" or a side-session worktree's digest word, from the transcript's cwd compared as text with the main
    checkout; never a path or a name, test_scope.checkout_where). The reader tags each file with the checkout whose
    `.mc` held it, and an item with a `where` looks only at that checkout's live files and competes only with that
    checkout's open items (a file in another folder never matches); only when one folder holds several candidates does
    the time rule above pair them, inside that folder. An item with no `where` (an older event, a cwd the reader does
    not trust) is matched among all files as before. The scope both sides label a run with is one rule
    (core/agents/test_scope.py). A run whose own matched file is no longer live (its writer gone or silent past
    PROGRESS_STALE_S) is stopped: no estimate at all, instead of an "over" that only grows (`stopped`). A test script's
    run (bg.started.untimed: planted bugs, remote runs) gets no estimate and never a pytest child's counts.
    Known limits: a run in another repo, or in one of MissionControl's own launch worktrees, gets no progress (its
    checkout is not one the reader trusts); two runs that each have one file in the group still pair by start order
    (pytest's start-up takes about the same time for both, so the order holds; when it does not, the counts swap).
    A file whose modification time is past the stale bound is skipped unread (a killed run's leftover). Under pytest (PYTEST_CURRENT_TEST) the default reader is off, so this suite's own live file never
    joins a test's synthetic item; tests pass their own reader.
"""

from __future__ import annotations

import functools
import heapq
import json
import os
import re
import statistics
import time
from pathlib import Path

from . import projections as pj
from . import test_scope

LAST_RUNS = 8  # the newest finished test runs of a repo the estimate reads
MIN_RUNS = 3  # fewer than this: no estimate (no guess is better than a wrong one)
SPREAD = 0.5  # the range is served when q3 - q1 > SPREAD * median
MIN_MEASURED_S = 5.0  # a shorter "run" is a start that failed at once, not a measured duration
MAX_INHERIT = 8  # api.MAX_INHERIT (a test checks they match)
ETA_KEYS = ("started", "usual_s", "range_s", "runs", "scope", "recent", "progress")  # the served object's keys, in
# order (5.2 TL: + scope, recent; 5.2 TP: + progress)
SUITE, FOCUSED = "suite", "focused"
SCOPES = (SUITE, FOCUSED)  # = schema.BG_SCOPE (a test checks)
NOT_MEASURED = frozenset({"stop", "error"})  # bg.ended.how values that are no measured duration

# --- 5.2 TP: the live progress file (see the module docstring) ---------------------------------------------------------
PROGRESS_KEYS = ("done", "total", "failed", "run_s", "paced")  # the served `progress` object's keys, in order
# (the user, 2026-12-01: under load the history is too short, so a run that moves reads by its own pace) run_s: whole
# seconds the counts took (the file's start to its last update); paced: the counts are enough to time the rest by
PACE_MIN_PCT = 5  # at least this percent done (whole numbers, no float edge) before the run's own rate times the rest
PACE_MIN_S = 30  # ... and at least this long measured (the first tests are often the quick ones)
PACE_STALL_S = 90  # counts unmoved this long: no pace (the words go back to the history's; never a frozen "left")
PROGRESS_DIR = ".mc"
PROGRESS_NAME_RX = re.compile(r"test-progress-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json")
PROGRESS_VERSION = 1  # tools/test_record_pytest.PROGRESS_VERSION (a test checks they match)
PROGRESS_SUITE = "pytest"
PROGRESS_STALE_S = 90.0  # not updated for longer than this: no progress (the writer writes every 5 s while tests report)
PROGRESS_FUTURE_S = 60.0  # updated this far after the reader's clock: a clock jump, not a live file
PROGRESS_EARLY_S = 5.0  # a file may start this long before its item (the two clocks are one machine's; a little slack)
PROGRESS_LATE_S = 120.0  # ... and this long after it (the interpreter and the plugins load before the session starts)
PROGRESS_SCAN_S = 2.0  # the folders are listed again at most this often (the views ask per row and per poll)
MAX_PROGRESS_BYTES = 2048  # a bigger file is not the recorder's: refused unread
STOPPED_KEEP_S = 3600.0  # (5.2 SL) a stopped run's file is still read (for `stopped` only) this long
MAX_STOPPED_FILES = 4  # ... at most this many per folder, after the live ones
MAX_PROGRESS_FILES = 64  # files read per scan at most
MAX_PROGRESS_WORKTREES = 256  # side-session worktrees looked in per scan at most
MAX_TESTS = 10_000_000  # a count above this is not a real run's
WORKTREES = (".claude", "worktrees")  # projects.WORKTREES: the side-session folder under a checkout
CODE_ROOT = Path(__file__).resolve().parents[2]  # the checkout this code runs from (core/agents/eta.py -> the repo)


def main_checkout(root: Path) -> Path:
    """`root`'s main checkout: the folder above `.claude/worktrees/<name>` when `root` is such a side-session
    worktree, else `root` itself. Pure path work (no git, no file read)."""
    parts = root.parts
    if len(parts) >= 3 and tuple(p.lower() for p in parts[-3:-1]) == WORKTREES:
        return root.parents[2]
    return root


def _plain_dir(entry) -> bool:
    """A real folder (never a link or a junction)."""
    try:
        if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
            return False
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _plain_path(path: Path) -> bool:
    """(Review) a folder that is no link or junction (a missing one is fine: nothing is read from it)."""
    try:
        if os.path.islink(path) or getattr(os.path, "isjunction", lambda _p: False)(path):
            return False
    except OSError:
        return False
    return True


def _alive(pid: int) -> bool:
    """Whether process `pid` is running (winsec.process_state; None, not openable, is gone)."""
    from . import winsec
    try:
        state = winsec.process_state(pid)
    except Exception:  # noqa: BLE001 - a pid ctypes cannot take (ArgumentError, OverflowError) is no live writer
        return False
    if state is None:
        return os.name != "nt" and _posix_alive(pid)
    return bool(state[1])


def _posix_alive(pid: int) -> bool:  # pragma: no cover - the project runs on Windows
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def progress_folders(roots):
    """(a `.mc` folder, the `where` word of its checkout) for each checkout in `roots` and its side-session worktrees:
    "main" for a root, the worktree's digest (5.2 SL). The one directory walk every progress finder uses (this reader
    and tools/run_watch.py, 5.2 RW). A linked or junctioned worktrees folder is not listed."""
    for root in roots:
        root = Path(root)
        yield root / PROGRESS_DIR, test_scope.WHERE_MAIN
        base = root.joinpath(*WORKTREES)
        if not _plain_path(base):
            continue
        try:
            with os.scandir(base) as entries:
                shown = 0
                for entry in entries:
                    if shown >= MAX_PROGRESS_WORKTREES:
                        break
                    if _plain_dir(entry):
                        shown += 1
                        yield Path(entry.path) / PROGRESS_DIR, test_scope.worktree_where(entry.name)
        except OSError:
            continue


def _count(value, high: int = MAX_TESTS) -> bool:
    return type(value) is int and 0 <= value <= high


def parse_progress(raw: bytes) -> dict | None:
    """One progress file's facts {"started": epoch, "updated": epoch, "pid", "scope", "total", "done", "failed"}, or
    None when it is not exactly what the recorder writes (a version, a suite, the keys, bounded counts, two ts)."""
    try:
        body = json.loads(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None
    keys = {"v", "suite", "run", "pid", "started", "tested", "moved", "updated", "scope", "total", "done", "failed"}
    if not isinstance(body, dict) or set(body) != keys or body["v"] != PROGRESS_VERSION \
            or body["suite"] != PROGRESS_SUITE or body["scope"] not in SCOPES:
        return None
    pid, total, done, failed = body["pid"], body["total"], body["done"], body["failed"]
    if type(pid) is not int or pid <= 0 or not (total is None or _count(total)) or not _count(done) \
            or not _count(failed):
        return None
    if total is not None and (done > total or failed > total):
        return None
    try:
        started, moved, updated = (pj._parse_ts(body[k]) for k in ("started", "moved", "updated"))
        tested = None if body["tested"] is None else pj._parse_ts(body["tested"])
    except (TypeError, ValueError):
        return None
    if not started <= moved <= updated or (tested is not None and not started <= tested <= moved):
        return None
    return {"started": started, "tested": tested, "moved": moved, "updated": updated, "pid": pid,
            "scope": body["scope"], "total": total, "done": done, "failed": failed}


class ProgressReader:
    """The live progress files of the trusted checkouts (see the module docstring), listed at most every
    PROGRESS_SCAN_S. `roots` are checkouts; each one's `.mc` and its side-session worktrees' `.mc` folders are read.
    `clock` (epoch seconds) and `alive(pid)` are injectable for tests; `active()` False makes every answer null."""

    def __init__(self, roots, *, clock=time.time, alive=_alive, active=None, scan_s: float = PROGRESS_SCAN_S):
        self.roots = tuple(Path(r) for r in roots)
        self.clock = clock
        self.alive = alive
        self.active = active or (lambda: True)
        self.scan_s = scan_s
        self._at: float | None = None
        self._files: list[dict] = []
        self.stats = {"scans": 0, "refused": 0}

    def _folders(self):
        return progress_folders(self.roots)

    def _scan(self, now: float) -> list[dict]:
        """Every readable progress file's facts, its writer's liveness asked once per scan (`alive`). A file whose
        modification time is older than the stale bound is skipped unread and uncounted (review: leftovers of killed
        runs never crowd the live file out of the cap); the rest go newest first."""
        found: list[dict] = []
        for folder, where in self._folders():
            if not _plain_path(folder):
                continue  # (review) a linked or junctioned .mc is refused
            try:
                with os.scandir(folder) as entries:
                    names, old = [], []
                    for e in entries:
                        if not PROGRESS_NAME_RX.fullmatch(e.name):
                            continue
                        try:
                            if e.is_symlink() or not e.is_file(follow_symlinks=False):
                                self.stats["refused"] += 1
                                continue
                            info = e.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if info.st_mtime < now - PROGRESS_STALE_S - PROGRESS_FUTURE_S:
                            if info.st_mtime >= now - STOPPED_KEEP_S:  # (5.2 SL) a run that stopped: only `stopped` reads it
                                old.append((info.st_mtime, info.st_size, e.path))
                            continue  # a leftover: not live whatever it says
                        names.append((info.st_mtime, info.st_size, e.path))
            except OSError:
                continue
            for _mtime, size, path in sorted(names, reverse=True):
                if len(found) >= MAX_PROGRESS_FILES:
                    return found
                if size > MAX_PROGRESS_BYTES:
                    self.stats["refused"] += 1
                    continue
                try:
                    with open(path, "rb") as handle:
                        raw = handle.read(MAX_PROGRESS_BYTES + 1)
                except OSError:
                    continue  # gone between the listing and the read (the run ended), or held for a moment
                facts = parse_progress(raw) if len(raw) <= MAX_PROGRESS_BYTES else None
                if facts is None:
                    self.stats["refused"] += 1
                    continue
                facts["alive"] = bool(self.alive(facts["pid"]))
                facts["where"] = where  # (5.2 SL) the checkout whose `.mc` held it
                found.append(facts)
            kept = 0
            for _mtime, size, path in sorted(old, reverse=True):  # (5.2 SL) never live, never crowd
                if kept >= MAX_STOPPED_FILES:  # (5.2 RW) counted after parsing: another suite's file takes no slot
                    break
                if size > MAX_PROGRESS_BYTES:
                    continue
                try:
                    with open(path, "rb") as handle:
                        raw = handle.read(MAX_PROGRESS_BYTES + 1)
                except OSError:
                    continue
                facts = parse_progress(raw) if len(raw) <= MAX_PROGRESS_BYTES else None
                if facts is not None:
                    facts["alive"], facts["where"] = False, where
                    found.append(facts)
                    kept += 1
        return found

    def files(self) -> list[dict]:
        """The live files' facts: fresh (updated within PROGRESS_STALE_S, not far in the future) and their writer
        running (asked once per listing). Cached for scan_s."""
        if not self.active():
            return []
        now = self.clock()
        return [f for f in self._listing(now) if self._live(f, now)]

    def _listing(self, now: float) -> list[dict]:
        if self._at is None or not 0 <= now - self._at < self.scan_s:
            self._files = self._scan(now)
            self._at = now
            self.stats["scans"] += 1
        return self._files

    @staticmethod
    def _live(f: dict, now: float) -> bool:
        return now - PROGRESS_STALE_S <= f["updated"] <= now + PROGRESS_FUTURE_S and f["alive"]

    def progress(self, tracker: pj.StatusTracker, since: str, scope: str | None, where: str | None = None) -> dict | None:
        """{"done", "total", "failed", "run_s", "paced"} of the live file that belongs to the open test item started at
        `since` with `scope`, or None (the module docstring's rule). 5.2 SL: an item that says WHERE it ran (`where`:
        "main" or a worktree's word) looks only at the live files of that checkout and competes only with the open items
        of that checkout (a file in another folder never matches); an item with no `where` (an older event, a folder
        the reader does not trust) is matched among everything as before. Within the folder (Self-review: the group is
        the open items of the scope that started within a window's length of this one, and the live files of the scope
        (collected or not) that started in the group's span); the k-th started file goes with the k-th started item, and
        only when the counts match and each file is in its own item's window. Anything else (a foreground run's file, a
        file still missing, files that cross) is ambiguous: no progress rather than another run's."""
        try:
            start = pj._parse_ts(since)
        except (TypeError, ValueError):
            return None
        mine = self._match(self.files(), start, tracker, scope, where)
        if mine is None:
            return None
        if not mine["total"]:
            return None  # its collection has not ended yet
        # (self-review) the rate runs from the tests' start (start-up and collection are not test time) to the counts'
        # last move; counts that have not moved for PACE_STALL_S (a hung test, or a very long one) time nothing
        run_s = 0 if mine["tested"] is None else max(0, int(round(mine["moved"] - mine["tested"])))
        moving = self.clock() - mine["moved"] <= PACE_STALL_S
        return {"done": mine["done"], "total": mine["total"], "failed": mine["failed"], "run_s": run_s,
                "paced": moving and paced(mine["done"], mine["total"], run_s)}

    @staticmethod
    def _match(files: list[dict], start: float, tracker: pj.StatusTracker, scope: str | None,
               where: str | None) -> dict | None:
        """The file (of `files`) that belongs to the open item that started at `start`, or None (see progress)."""
        if where is not None:
            files = [f for f in files if f.get("where") == where]
        span = PROGRESS_EARLY_S + PROGRESS_LATE_S
        items = sorted({start} | {o for o in _open_starts(tracker, scope, where) if abs(o - start) <= span})
        low, high = items[0] - PROGRESS_EARLY_S, items[-1] + PROGRESS_LATE_S
        files = sorted((f for f in files if scope in (None, f["scope"]) and low <= f["started"] <= high),
                       key=lambda f: (f["started"], f["pid"]))
        if not files or len(files) != len(items):
            return None
        for item, f in zip(items, files):
            if not item - PROGRESS_EARLY_S <= f["started"] <= item + PROGRESS_LATE_S:
                return None
        return files[items.index(start)]

    def stopped(self, tracker: pj.StatusTracker, since: str, scope: str | None, where: str | None) -> bool:
        """5.2 SL: True when the open item's own run has left a progress file that is no longer live (its writer is gone,
        or it has not been updated for PROGRESS_STALE_S): the run was stopped, so the board has no time to count down or
        to overrun. Only for an item that says where it ran, only for a file that matches it by the same rules as
        `progress` (so another run's leftover never marks it), and only while such a file is still listed (a file not
        touched for longer than the stale bound is skipped unread, as before), and never while a live one matches."""
        if where is None or not self.active():
            return False
        try:
            start = pj._parse_ts(since)
        except (TypeError, ValueError):
            return False
        now = self.clock()
        listing = self._listing(now)
        if self._match([f for f in listing if self._live(f, now)], start, tracker, scope, where) is not None:
            return False
        dead = [f for f in listing if not self._live(f, now)]
        return self._match(dead, start, tracker, scope, where) is not None


def paced(done: int, total: int, run_s: int) -> bool:
    """Whether a run's own counts are enough to time the rest (the page's left = run_s x (total - done) / done): at
    least PACE_MIN_PCT percent of it done and PACE_MIN_S measured. Below that the page keeps the history's words."""
    return total > 0 and 100 * done >= PACE_MIN_PCT * total and run_s >= PACE_MIN_S


def pace_left_s(done: int, total: int | None, run_s: float) -> float | None:
    """5.2 RW: the time still to go by the run's own pace (the page's left = run_s x (total - done) / done), or None
    while `paced` says the counts are not enough to go by. The one estimator: tools/run_watch.py and the spare-PC
    mirror use it too (the page computes the same formula from the served `progress`)."""
    if total is None or done <= 0 or not paced(done, total, int(run_s)):
        return None
    return run_s * (total - done) / done


def _open_starts(tracker: pj.StatusTracker, scope: str | None, where: str | None = None) -> set[float]:
    """The start times (epoch) of the tracker's open test items of `scope` (no stored end): the rivals for a file.
    Planner fix: scope None (an item with no scope) has every open test item as a rival, whatever its scope. 5.2 SL:
    with a `where`, only the items that ran in that checkout are rivals."""
    out: set[float] = set()
    for state in tracker._runs.values():
        for item, (start, end, label) in (state.bg or {}).items():
            if label != "tests" or end or not start:
                continue
            meta = state.bg_meta.get(item) or (None, None)
            if scope is not None and meta[0] != scope:
                continue
            if where is not None and (meta[4] if len(meta) > 4 else None) != where:
                continue
            try:
                out.add(pj._parse_ts(start))
            except (TypeError, ValueError):
                continue
    return out


def _default_active() -> bool:
    return "PYTEST_CURRENT_TEST" not in os.environ  # under pytest the default reader is off (the module docstring)


PROGRESS = ProgressReader([main_checkout(CODE_ROOT)], active=_default_active)  # the views' reader (tests replace it)


def repo_of(tracker: pj.StatusTracker, run_id: str) -> str | None:
    """The run's repo key, api._project_of's rule over the tracker's facts: the launch project of the run or its nearest
    parent first, else the run's own project label, else its nearest parent's (MAX_INHERIT up each). None: no key.
    One known difference: the parent walked is the tracker's first envelope parent (state.first_parent), where the API
    takes the first parent_run_id of any event (a run.info's too); they differ only for a run with no project of its
    own whose only parent link is a desktop index entry's: here it has no key, so no estimate (rather than a guess)."""
    states = tracker._runs
    node = run_id
    for _ in range(MAX_INHERIT):
        owned, project = tracker.launch_project_of(node)
        if owned and project:
            return project
        state = states.get(node)
        node = state.first_parent if state is not None else None
        if node is None:
            break
    node = run_id
    for _ in range(MAX_INHERIT):
        state = states.get(node)
        if state is None:
            return None
        if state.project:
            return state.project
        node = state.first_parent
        if node is None:
            return None
    return None


@functools.lru_cache(maxsize=1 << 16)  # (fix round 3) parsing the two times was most of a rebuild; pure, so memoised
def _seconds(start: str, end: str) -> float | None:
    try:
        return pj._parse_ts(end) - pj._parse_ts(start)
    except (TypeError, ValueError):
        return None


def family_root(tracker: pj.StatusTracker, run_id: str) -> str:
    """The topmost run over `run_id` by first parents (MAX_INHERIT up at most): its session, for a subagent."""
    states, node = tracker._runs, run_id
    for _ in range(MAX_INHERIT):
        state = states.get(node)
        if state is None or state.first_parent is None or state.first_parent not in states:
            return node
        node = state.first_parent
    return node


def closed_before_end(tracker: pj.StatusTracker, run_id: str, state, start: str, end: str) -> bool:
    """True when the view had already closed the item before its stored end came: its top-level run ended after it
    began (the session's exit took it), or (a subagent) its family root (the session) ended after it began (fix round),
    or its parent's agent item for it ended after it began (stopped). Such an end is late, not a measured duration.
    The family root is found by first envelope parents, as repo_of walks them; the page resolves families from run.info
    links too, so a subagent whose only parent link is a desktop index entry keeps such an end here (a known gap)."""
    if state.first_link != "subagent":
        ended = state.ended_outcome[0]
        if ended and start <= ended < end:
            return True
    else:
        root = tracker._runs.get(family_root(tracker, run_id))
        ended = root.ended_outcome[0] if root is not None and root is not state else ""
        if ended and start <= ended < end:
            return True
    stopped = tracker._agent_ends.get(run_id, "")
    return bool(stopped) and start <= stopped < end


def build_history(tracker: pj.StatusTracker) -> dict[tuple[str, str], tuple[float, ...]]:
    """(repo key, scope) -> the durations (s) of its newest LAST_RUNS finished test items, oldest first (by end, item)."""
    return {key: tuple(s for _e, s in runs) for key, runs in build_runs(tracker).items()}


def build_runs(tracker: pj.StatusTracker) -> dict[tuple[str, str], tuple[tuple[str, float], ...]]:
    """(repo key, scope) -> (end ts, duration s) of its newest LAST_RUNS finished test items, oldest first (by end,
    item). One entry per item key: a forked or resumed transcript that copies records gives a second run with the same
    items, and the copy is the same test run (the run with the earliest start keeps it, so the choice is order-free).
    5.2 TL: an item without a scope (an older adapter's) is not history."""
    first: dict[str, tuple] = {}
    for run_id, state in tracker._runs.items():
        for item, (start, end, label) in (state.bg or {}).items():
            if label != "tests" or not start or not end:
                continue  # open, or closed without a stored end (cap, staleness, exit, a parent's stop): not measured
            if (state.bg_meta.get(item) or (None, None))[1] in NOT_MEASURED:
                continue  # (fix round) stopped, or never ran: no measured duration
            held = first.get(item)
            if held is None or (start, run_id) < (held[0], held[1]):
                first[item] = (start, run_id, end, state)
    found: dict[str, list] = {}
    keys: dict[str, str | None] = {}
    for item, (start, run_id, end, state) in first.items():
        seconds = _seconds(start, end)
        if seconds is None or seconds < MIN_MEASURED_S or seconds > pj.BG_CAP_S:
            continue  # a start that failed at once, or past the cap (the view had closed it by then)
        if closed_before_end(tracker, run_id, state, start, end):
            continue
        if run_id not in keys:
            keys[run_id] = repo_of(tracker, run_id)
        if keys[run_id] is None:
            continue
        scope = (state.bg_meta.get(item) or (None, None))[0]
        if scope not in SCOPES:
            continue  # 5.2 TL: an older item without a scope: a suite or a focused run, nobody knows which
        found.setdefault((keys[run_id], scope), []).append((end, item, seconds))
    return {key: tuple((e, s) for e, _i, s in sorted(heapq.nlargest(LAST_RUNS, done)))
            for key, done in found.items()}


def open_scope(tracker: pj.StatusTracker, run_id: str, since: str) -> str | None:
    """The scope of the run's open test item that started at `since` (pj.bg_tests_since's), or None without one (5.2
    TL: an older adapter's item; on a tie of two items, "suite", the longer kind)."""
    state = tracker._runs.get(run_id)
    if state is None:
        return None
    scopes = {(state.bg_meta.get(item) or (None, None))[0]
              for item, (start, end, label) in state.bg.items() if label == "tests" and start == since and not end}
    return next((s for s in (SUITE, FOCUSED) if s in scopes), None)


def open_where(tracker: pj.StatusTracker, run_id: str, since: str) -> str | None:
    """5.2 SL: the checkout word of the run's open test item that started at `since` (like open_scope), or None."""
    state = tracker._runs.get(run_id)
    if state is None:
        return None
    wheres = set()
    for item, (start, end, label) in state.bg.items():
        if label == "tests" and start == since and not end:
            meta = state.bg_meta.get(item) or ()
            wheres.add(meta[4] if len(meta) > 4 else None)
    wheres.discard(None)
    return min(wheres) if wheres else None


def open_untimed(tracker: pj.StatusTracker, run_id: str, since: str) -> bool:
    """5.2 SL: True when the run's open test item that started at `since` is a test script's run (bg.started.untimed):
    the board gives it no estimate and no pytest child's counts."""
    state = tracker._runs.get(run_id)
    if state is None:
        return False
    return any(label == "tests" and start == since and not end and len(state.bg_meta.get(item) or ()) > 5
               and state.bg_meta[item][5] is True for item, (start, end, label) in state.bg.items())


def estimate(durations) -> dict | None:
    """{"usual_s", "range_s", "runs"} from the newest LAST_RUNS durations, or None with fewer than MIN_RUNS."""
    newest = list(durations)[-LAST_RUNS:]
    if len(newest) < MIN_RUNS:
        return None
    median = statistics.median(newest)
    q1, _q2, q3 = statistics.quantiles(newest, n=4, method="inclusive")
    wide = q3 - q1 > SPREAD * median
    return {"usual_s": int(round(median)), "range_s": [int(round(q1)), int(round(q3))] if wide else None,
            "runs": len(newest)}


def run_eta(row: pj.RunStatus, tracker: pj.StatusTracker, progress: ProgressReader | None = None) -> dict | None:
    """The shared function both views serve (api's live board and run details, the status route's rows): the estimate
    of an idle row whose open background work is a test run (pj.background_of says "tests"), else None. None too when
    the run has no repo key. 5.2 TP: `progress` is the live progress reader (PROGRESS, the module's, when None).
    Planner fix (5.2 TP): progress never rides on the history. A run with no history (its repo has fewer than MIN_RUNS
    finished test runs of the scope, or its item has no scope) but a live progress file gets a history-less estimate:
    usual_s and range_s null, runs 0, recent [], and the counts (HISTORYLESS); with neither, None as before."""
    if pj.background_of(row) != "tests" or not isinstance(row.bg_tests_since, str):
        return None
    repo = repo_of(tracker, row.run_id)
    if repo is None:
        return None
    if open_untimed(tracker, row.run_id, row.bg_tests_since):
        return None  # (5.2 SL) a planted-bug or remote run: a pytest child's progress file is not this item's
    scope = open_scope(tracker, row.run_id, row.bg_tests_since)
    runs = tracker.tests_runs().get((repo, scope), ())[-LAST_RUNS:] if scope is not None else ()
    found = estimate([s for _e, s in runs])
    reader = PROGRESS if progress is None else progress
    where = open_where(tracker, row.run_id, row.bg_tests_since)  # (5.2 SL) the checkout it ran in, or None
    counts = reader.progress(tracker, row.bg_tests_since, scope, where)  # (5.2 TP) the live counts, or None
    stopped = getattr(reader, "stopped", None)
    if counts is None and callable(stopped) and stopped(tracker, row.bg_tests_since, scope, where):
        return None  # (5.2 SL) its own run's file went stale: stopped, so no time to count down or to overrun
    if found is None:
        if counts is None:
            return None
        return {"started": row.bg_tests_since, **HISTORYLESS, "scope": scope, "recent": [], "progress": counts}
    return {"started": row.bg_tests_since, **found, "scope": scope,
            "recent": [[end, int(round(seconds))] for end, seconds in runs],  # (5.2 TL) the runs it rests on
            "progress": counts}


HISTORYLESS = {"usual_s": None, "range_s": None, "runs": 0}  # planner fix (5.2 TP): no history to time it by
