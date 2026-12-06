"""Stage 5.2 TQ: one heavy test run at a time on this PC (docs/briefs/s5-2-tq-mp-dev-speed.md); 5.3 E4: test runs
share the PC's cores.

5.3 E4 (docs/briefs/s5-3-e4-test-speed.md), what changed: a run asks for the cores it will use (pytest's -n, 1 without it;
mutation_check's --jobs; the command line's --cores; a caller that names none asks for the whole budget, the old one
slot). The queue hands out cores up to a budget (MC_TEST_QUEUE_CORES, default the PC's logical cores); a run that would
pass the budget waits. Waiting heavy runs go in priority order, then by when they began to wait: MC_TEST_QUEUE_CLASS
`stage-end` before `planner` before `builder` (default: `planner` in the main checkout, `builder` in a linked worktree).
A light run (a focused pytest with -n 2 or less) asks for 1 or 2 cores and waits only when they are not free; it never
waits behind the order. E4 fix round 1: light runs may go LIGHT_EXTRA (2) cores past the budget, so a focused run never
waits behind `pnpm verify` or a stage-end run that fills the budget (heavy runs still stop at the budget). The state is `slot.json`: {"holders": [...], "waiters": [...]}, each entry {"pid", "created",
"started", "label", "cores", "class"}; a waiter that stopped asking for WAITER_STALE_S, or whose process is gone, no
longer counts. An older tool's single-holder record ({"pid", ...}) still counts, as a heavy run holding all cores but
LEGACY_ROOM (it never blocked light runs). `status` lists holders, cores and waiters. The rest below is unchanged.

Builders and the planner used to start full suites, `pnpm verify`, Playwright passes and mutation sets side by side; each
then ran 2-4x slower and load-only failures appeared. Now a heavy run takes the one slot first and waits when it is
taken. The slot is shared by the main checkout and every worktree of the repo: it lives in `<git common dir>/mc-test-queue/`.

  * Heavy: a pytest run of scope "suite" (no test file, node id or -k) or with `-n` above 2; `pnpm verify`; a Playwright
    run of anything but one spec file; a `tools/mutation_check.py` run (the whole run holds the slot, its own per-mutant
    pytest runs inherit it). Light runs (a focused pytest, `-n 1` or `-n 2`, one spec) never wait and never take the slot.
  * The slot is `slot.json`: {"pid", "created", "started", "label"} of its holder. A short OS-held lock on `guard.lock`
    (msvcrt / fcntl, freed by the OS when its owner dies) makes the check-and-take one step. A holder that is gone
    (no such pid, or the pid now belongs to a younger process) no longer holds the slot, so a killed run never blocks.
  * Waiting: one line at once ("waiting for another heavy test run (pid N, started HH:MM)"), then one a minute. No FIFO:
    the waiters poll every POLL_S and the first to see a free slot takes it (a run waits at most a few polls longer than
    its turn; with a few runs on one PC that is simpler and as good).
  * Inheritance: the holder puts its pid in MC_TEST_QUEUE_SLOT. A process that finds that pid is the live holder never
    waits and never takes anything, so test runs started by tests, mutation_check's per-mutant runs and xdist workers
    cannot deadlock on their parent.
  * MC_TEST_QUEUE=0 skips the queue for one command (an emergency escape: no slot, no waiting).
  * The holder is the process that asked (pytest, mutation_check, or for Node the Playwright / pnpm-verify process,
    through this file's command line); its end frees the slot, and release() frees it earlier.

Command line (what the Node side calls): `python tools/test_queue.py acquire --owner-pid N [--label TEXT]` blocks until
the slot is N's (waiting lines on stderr); `release --owner-pid N`; `status`.

Stdlib only (psutil is used for process start times when it is there, as tests/children.py already does), plus pytest
itself for the plugin hook at the bottom (loaded from tests/conftest.py).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ENV_OFF = "MC_TEST_QUEUE"  # "0": skip the queue
ENV_SLOT = "MC_TEST_QUEUE_SLOT"  # the live holder's pid, inherited by everything it starts
ENV_PRIORITY = "MC_TEST_PRIORITY"  # "normal": keep the process priority as it is
ENV_DIR = "MC_TEST_QUEUE_DIR"  # tests: a folder to use instead of the git common dir's
DIR_NAME = "mc-test-queue"
SLOT_FILE = "slot.json"
GUARD_FILE = "guard.lock"
POLL_S = 0.5
ANNOUNCE_EVERY_S = 60.0
GUARD_WAIT_S = 20.0  # the guard is held for a few file operations: past this something is wrong, so go on without it
CREATED_SLACK_S = 2.0  # a pid's start time may differ this much from the recorded one and still be the same process
GIT_TIMEOUT_S = 10.0
REPLACE_TRIES, REPLACE_PAUSE_S = 50, 0.02
HEAVY_WORKERS_ABOVE = 2  # -n above this is heavy
ENV_CORES = "MC_TEST_QUEUE_CORES"  # 5.3 E4: the budget of cores (default: the PC's logical cores)
ENV_CLASS = "MC_TEST_QUEUE_CLASS"  # 5.3 E4: stage-end, planner or builder
CLASSES = ("stage-end", "planner", "builder")  # first = served first
LIGHT_MAX_CORES = 2  # a light run asks for at most this many
LIGHT_EXTRA = 2  # E4 fix round 1 (planner, report item 8 b): light runs may use this many cores past the budget
LEGACY_ROOM = 2  # an older tool's single holder leaves this many cores free (its light runs never waited)
LEGACY_KEYS = ("pid", "created", "started", "label")  # review 2: the top-level record an older tool reads
BUSY_TRIES = 20  # review 9: polls in a row the shared file may refuse a write before acquire gives up
WAITER_STALE_S = 30.0  # a waiter not seen for this long (its poll is every POLL_S) no longer holds its place
SCOPE_SUITE = "suite"
TEST_FILE_EXT = (".py",)  # a positional argument ending so names a test file (the record plugin's rule)


# --- where the slot lives ---------------------------------------------------------------------------------------------

def git_dirs(start: Path) -> tuple[str, str]:
    """(git common dir, git dir) of `start`, absolute, or ("", "") outside git."""
    try:
        done = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir", "--git-dir"],
                              cwd=start, capture_output=True, text=True, timeout=GIT_TIMEOUT_S)
        lines = done.stdout.strip().splitlines() if done.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        lines = []
    return (lines[0], lines[1]) if len(lines) == 2 else ("", "")


def queue_dir(start: Path | None = None, env=None) -> Path:
    """MC_TEST_QUEUE_DIR if set; else `<git common dir>/mc-test-queue` (shared by every worktree); else `<start>/.mc/`."""
    env = os.environ if env is None else env
    override = env.get(ENV_DIR)
    if override:
        return Path(override)
    start = Path(start) if start else Path.cwd()
    text = git_dirs(start)[0]
    if text and Path(text).is_dir():
        return Path(text) / DIR_NAME
    return start / ".mc" / DIR_NAME


def run_class(start: Path | None = None, env=None) -> str:
    """5.3 E4: MC_TEST_QUEUE_CLASS when it names a class; else `planner` in a main checkout (its git dir is the common
    dir, the recorder's rule) and `builder` in a linked worktree or outside git."""
    env = os.environ if env is None else env
    named = (env.get(ENV_CLASS) or "").strip().lower()
    if named in CLASSES:
        return named
    common, own = git_dirs(Path(start) if start else Path.cwd())
    if common and own and os.path.normcase(os.path.abspath(common)) == os.path.normcase(os.path.abspath(own)):
        return "planner"
    return "builder"


def core_budget(env=None) -> int:
    """5.3 E4: MC_TEST_QUEUE_CORES when a positive whole number, else the PC's logical cores."""
    env = os.environ if env is None else env
    text = str(env.get(ENV_CORES) or "").strip()
    if text.isdigit() and int(text) > 0:
        return int(text)
    return os.cpu_count() or 4


# --- is a process alive ---------------------------------------------------------------------------------------------

def process_created(pid: int) -> float | None:
    """The process's start time (epoch seconds), or None when it cannot be told (psutil missing or the pid gone)."""
    try:
        import psutil

        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001 - no psutil, or no such process
        return None


def pid_alive(pid: int) -> bool:
    try:
        import psutil

        return bool(psutil.pid_exists(pid)) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except ImportError:
        pass
    except psutil.AccessDenied:  # alive, only not ours to look at (an elevated holder): its slot is not up for taking
        return True
    except Exception:  # noqa: BLE001 - gone between the two calls
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def holder_alive(info: dict) -> bool:
    """Whether the recorded holder still exists as the same process (its pid is not reused by a younger one)."""
    pid = info.get("pid")
    if not isinstance(pid, int) or pid <= 0 or not pid_alive(pid):
        return False
    recorded, now = info.get("created"), process_created(pid)
    if isinstance(recorded, (int, float)) and now is not None and abs(now - recorded) > CREATED_SLACK_S:
        return False
    return True


# --- the guard: a short OS lock around check-and-take ---------------------------------------------------------------

@contextlib.contextmanager
def guard(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    handle = open(directory / GUARD_FILE, "a+b")
    locked = False
    try:
        deadline = time.monotonic() + GUARD_WAIT_S
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.monotonic() > deadline:
                    break
                time.sleep(0.02)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        handle.close()


def read_state(directory: Path) -> dict:
    """slot.json as {"holders": [...], "waiters": [...]}: a missing or garbled file is empty; an older tool's single
    record ({"pid", ...}) is one holder marked "legacy"."""
    try:
        data = json.loads((directory / SLOT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"holders": [], "waiters": []}
    if not isinstance(data, dict):
        return {"holders": [], "waiters": []}
    if "holders" not in data and "waiters" not in data:
        return {"holders": [{**data, "legacy": True}] if "pid" in data else [], "waiters": []}
    pick = lambda key: [e for e in data.get(key) or [] if isinstance(e, dict)]  # noqa: E731
    return {"holders": pick("holders"), "waiters": pick("waiters")}


def read_slot(directory: Path) -> dict | None:
    """The first live holder's record (the oldest), or None: what the waiting line names."""
    holders = [h for h in read_state(directory)["holders"] if holder_alive(h)]
    return holders[0] if holders else None


def write_state(directory: Path, state: dict) -> None:
    path = directory / SLOT_FILE
    if not state["holders"] and not state["waiters"]:
        path.unlink(missing_ok=True)
        return
    data = {"holders": state["holders"], "waiters": state["waiters"]}
    # Review 2: an older tool (before 5.3 E4) reads only a top-level record. Mirror the holder it must see (an older
    # tool's own record first, else the oldest heavy holder), so it waits while a heavy run holds cores and its own
    # children still inherit. Light holders are left out: the older tool never saw light runs.
    mirror = next((h for h in state["holders"] if h.get("legacy")), None) \
        or next((h for h in state["holders"] if not h.get("light")), None)
    if mirror is not None:
        data.update({k: mirror.get(k) for k in LEGACY_KEYS})
    tmp = directory / f"{SLOT_FILE}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(data), encoding="utf-8")
    for attempt in range(REPLACE_TRIES):  # Windows refuses the replace while a reader (inherited(), status) has it open
        try:
            os.replace(tmp, path)
            break
        except PermissionError:
            if attempt == REPLACE_TRIES - 1:
                raise
            time.sleep(REPLACE_PAUSE_S)


def cores_of(entry: dict, budget: int) -> int:
    if entry.get("legacy"):
        return max(1, budget - LEGACY_ROOM)
    cores = entry.get("cores")
    return min(budget, cores) if isinstance(cores, int) and cores > 0 else budget


def rank_of(entry: dict) -> tuple:
    cls = entry.get("class")
    return (CLASSES.index(cls) if cls in CLASSES else len(CLASSES), float(entry.get("since") or 0.0))


def try_take(directory: Path, pid: int, label: str, cores: int | None = None, cls: str = "builder",
             light: bool = False, budget: int | None = None, now=time.time) -> dict | None:
    """One step: take `cores` (None: the whole budget) for `pid` when they are free and, for a heavy run, no waiting
    heavy run ranks before it; otherwise put (or keep) `pid` among the waiters. A light run's limit is the budget plus
    LIGHT_EXTRA (E4 fix round 1). Returns None when taken now (or already
    held), else the record the waiting line names (the oldest holder, or the waiter ahead)."""
    budget = core_budget() if budget is None else budget
    want = budget if cores is None else max(1, min(int(cores), budget))
    with guard(directory):
        state = read_state(directory)
        t = now()
        holders = [h for h in state["holders"] if holder_alive(h)]
        waiters = [w for w in state["waiters"] if w.get("pid") != pid and holder_alive(w)
                   and t - float(w.get("seen") or 0.0) <= WAITER_STALE_S]
        mine = next((w for w in state["waiters"] if w.get("pid") == pid), None)
        if any(h.get("pid") == pid for h in holders):  # the same owner may ask again
            write_state(directory, {"holders": holders, "waiters": waiters})
            return None
        used = sum(cores_of(h, budget) for h in holders)
        me = {"pid": pid, "created": process_created(pid), "label": label[:80], "cores": want, "class": cls,
              "light": bool(light), "since": (mine or {}).get("since", t), "seen": t}
        ahead = [] if light else sorted((w for w in waiters if not w.get("light") and rank_of(w) < rank_of(me)),
                                        key=rank_of)
        if used + want <= budget + (LIGHT_EXTRA if light else 0) and not ahead:
            holders.append({**{k: me[k] for k in ("pid", "created", "label", "cores", "class", "light")}, "started": t})
            write_state(directory, {"holders": holders, "waiters": waiters})
            return None
        write_state(directory, {"holders": holders, "waiters": [*waiters, me]})
        if holders:
            return holders[0]
        return ahead[0] if ahead else {"pid": None, "started": t}


def leave_waiters(directory: Path, pid: int) -> None:
    """Take `pid` off the waiters (a wait that ended without a take: an interrupt)."""
    try:
        with guard(directory):
            state = read_state(directory)
            state["waiters"] = [w for w in state["waiters"] if w.get("pid") != pid]
            write_state(directory, state)
    except OSError:
        pass


def release_slot(directory: Path, pid: int) -> None:
    """Free `pid`'s cores (never somebody else's)."""
    try:
        with guard(directory):
            state = read_state(directory)
            state["holders"] = [h for h in state["holders"] if h.get("pid") != pid]
            state["waiters"] = [w for w in state["waiters"] if w.get("pid") != pid]
            write_state(directory, state)
    except OSError:
        pass


# --- lower priority: the user's own apps always go first ----------------------------------------------------------

POSIX_NICE = 5


def lower_priority(env=None) -> bool:
    """Put this process at "below normal" priority (Windows: BELOW_NORMAL_PRIORITY_CLASS; elsewhere nice +5). Every process
    it starts (xdist workers, test-started runs, Playwright and Vitest workers, browsers) inherits it. Skipped when
    MC_TEST_PRIORITY=normal. Returns whether it changed anything; never fails a run."""
    env = os.environ if env is None else env
    if env.get(ENV_PRIORITY) == "normal":
        return False
    try:
        import psutil

        me = psutil.Process()
        if os.name == "nt":
            if me.nice() == psutil.BELOW_NORMAL_PRIORITY_CLASS:
                return False
            me.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        else:
            if me.nice() >= POSIX_NICE:
                return False
            me.nice(POSIX_NICE)
        return True
    except Exception:  # noqa: BLE001 - a priority is a courtesy, never a reason to stop a test run
        return False


# --- the public step ------------------------------------------------------------------------------------------------

def inherited(env, directory: Path) -> bool:
    """Whether the environment says a live holder (this process's ancestor) already has the slot."""
    text = env.get(ENV_SLOT)
    if not text or not text.isdigit():
        return False
    return any(h.get("pid") == int(text) and holder_alive(h) for h in read_state(directory)["holders"])


def say_stderr(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def acquire(label: str, *, owner_pid: int | None = None, start: Path | None = None, env=None, say=say_stderr,
            poll_s: float = POLL_S, announce_every_s: float = ANNOUNCE_EVERY_S, clock=time.monotonic, sleep=time.sleep,
            cores: int | None = None, cls: str | None = None, light: bool = False):
    """Take `cores` of the budget (None: all of it, the old one slot) for `owner_pid` (default: this process), waiting
    while they are not free or (a heavy run) a waiting run ranks before it. `cls` (default run_class()) is the rank.

    Returns a Slot (call .release(); the end of the process frees it too), or None when nothing was taken: the queue is
    off (MC_TEST_QUEUE=0) or the slot is inherited from a live parent. On a take, MC_TEST_QUEUE_SLOT is set in os.environ
    when `env` is os.environ (the default), so every child inherits it."""
    real_env = env is None
    env = os.environ if env is None else env
    if env.get(ENV_OFF) == "0":
        return None
    directory = queue_dir(start, env)
    if inherited(env, directory):
        return None
    pid = os.getpid() if owner_pid is None else owner_pid
    cls = cls if cls in CLASSES else run_class(start, env)
    budget = core_budget(env)
    last_said = None
    busy = 0
    try:
        while True:
            try:
                other = try_take(directory, pid, label, cores, cls, light, budget)
                busy = 0
            except OSError:  # review 9: the shared file stayed open elsewhere past the replace's retries
                busy += 1
                if busy >= BUSY_TRIES:
                    raise
                sleep(poll_s)
                continue
            if other is None:
                break
            now = clock()
            if last_said is None or now - last_said >= announce_every_s:
                began = time.strftime("%H:%M", time.localtime(other.get("started") or time.time()))
                say(f"waiting for another heavy test run (pid {other.get('pid')}, started {began})")
                last_said = now
            sleep(poll_s)
    except BaseException:
        leave_waiters(directory, pid)
        raise
    set_dir = False
    if real_env:
        os.environ[ENV_SLOT] = str(pid)
        if ENV_DIR not in os.environ:  # a child in another folder (mutation_check's scratch copy) must find this queue
            os.environ[ENV_DIR] = str(directory)
            set_dir = True
    return Slot(directory, pid, set_dir)


class Slot:
    def __init__(self, directory: Path, pid: int, set_dir: bool = False):
        self.directory, self.pid, self.set_dir = directory, pid, set_dir

    def release(self) -> None:
        release_slot(self.directory, self.pid)
        if os.environ.get(ENV_SLOT) == str(self.pid):
            del os.environ[ENV_SLOT]
        if self.set_dir:
            os.environ.pop(ENV_DIR, None)


# --- the pytest side ----------------------------------------------------------------------------------------------

def is_heavy_pytest(args, keyword, workers) -> bool:
    """A suite-scope run (no test file or node id among the arguments, no -k) or one with more than 2 workers."""
    if workers is not None:
        text = str(workers).strip().lower()
        if text.isdigit():
            if int(text) > HEAVY_WORKERS_ABOVE:
                return True
        elif text not in ("", "0", "no"):  # "auto", "logical": as many as the cores
            return True
    if isinstance(keyword, str) and keyword.strip():
        return False
    for arg in args or ():
        text = str(arg)
        if "::" in text or text.lower().endswith(TEST_FILE_EXT):
            return False
    return True


def cores_for_workers(workers) -> int:
    """5.3 E4: the cores a pytest run uses: -n N gives N, auto or logical the PC's logical cores, none (or 0) 1."""
    text = str(workers if workers is not None else "").strip().lower()
    if text.isdigit():
        return max(1, int(text))
    if text in ("", "no"):
        return 1
    return os.cpu_count() or 4


def pytest_configure(config) -> None:
    """Early in the controller (never an xdist worker, never --collect-only): a run waits here for its cores, before the
    record's start line and the progress file, so the wait is not counted as test time and the ring is not frozen by it.
    5.3 E4: a light run asks too (1 or 2 cores, outside the order), so it waits only when the budget is full."""
    lower_priority()  # every pytest run, light or heavy, and so its workers and children
    if hasattr(config, "workerinput") or getattr(config.option, "collectonly", False):
        return
    if any(getattr(config.option, name, False) for name in ("help", "showfixtures", "markers")):  # prints and exits
        return
    workers = getattr(config.option, "numprocesses", None)
    heavy = is_heavy_pytest(getattr(config, "args", ()), getattr(config.option, "keyword", ""), workers)
    cores = cores_for_workers(workers) if heavy else min(LIGHT_MAX_CORES, cores_for_workers(workers))
    capman = config.pluginmanager.getplugin("capturemanager")

    def say(line: str) -> None:
        if capman is not None:
            with capman.global_and_fixture_disabled():
                say_stderr(line)
        else:
            say_stderr(line)

    slot = acquire("pytest" if heavy else "pytest (light)", start=config.rootpath, say=say, cores=cores,
                   light=not heavy)
    if slot is not None:
        config.add_cleanup(slot.release)


pytest_configure = pytest.hookimpl(tryfirst=True)(pytest_configure)


# --- the command line (the Node side) -------------------------------------------------------------------------------

def status_lines(directory: Path, env=None, now=time.time) -> list[str]:
    """5.3 E4: "free", or one line per live holder ("held by pid N (label): C of B cores, class") and per waiter."""
    budget = core_budget(env)
    state = read_state(directory)
    holders = [h for h in state["holders"] if holder_alive(h)]
    t = now()
    waiters = sorted((w for w in state["waiters"] if holder_alive(w) and t - float(w.get("seen") or 0) <= WAITER_STALE_S),
                     key=rank_of)
    if not holders and not waiters:
        return ["free"]
    lines = [f"held by pid {h['pid']} ({h.get('label', '')}): {cores_of(h, budget)} of {budget} cores, "
             f"{'an older tool' if h.get('legacy') else h.get('class', 'builder')}" for h in holders]
    lines += [f"waiting: pid {w['pid']} ({w.get('label', '')}): {cores_of(w, budget)} cores, {w.get('class', 'builder')}"
              + (", light" if w.get("light") else "") for w in waiters]
    used = sum(cores_of(h, budget) for h in holders)
    lines.append(f"{used} of {budget} cores in use" + (f" (light runs may use {LIGHT_EXTRA} more)" if used > budget else ""))
    return lines


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("acquire", "release"):
        p = sub.add_parser(name)
        p.add_argument("--owner-pid", type=int, required=True, help="the process that holds the slot (its end frees it)")
        p.add_argument("--label", default="", help="what is running (shown nowhere private)")
        if name == "acquire":  # 5.3 E4
            p.add_argument("--cores", type=int, help="cores this run uses (default: the whole budget, the old one slot)")
            p.add_argument("--class", dest="cls", choices=CLASSES, help="rank in the queue (default: MC_TEST_QUEUE_CLASS, "
                           "else planner in the main checkout, builder in a worktree)")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    if args.command == "status":
        for line in status_lines(queue_dir()):
            print(line)
        return 0
    if args.command == "acquire":
        # the caller sets MC_TEST_QUEUE_SLOT itself (this process ends at once): the env is passed so none is set here
        slot = acquire(args.label, owner_pid=args.owner_pid, env=dict(os.environ), cores=args.cores, cls=args.cls)
        print("taken" if slot is not None else "skipped")  # skipped: the queue is off, or a live parent holds the slot
        return 0
    release_slot(queue_dir(), args.owner_pid)
    return 0


if __name__ == "__main__":
    sys.exit(main())
