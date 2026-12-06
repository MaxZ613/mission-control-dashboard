"""Stage 5.1 C2: the collector restart helper (docs/v5-stage5-1-plan.md section 3.4; brief
docs/briefs/s5-c2-collector-restart.md; facts docs/briefs/s5-c0-report.md (b)).

    pythonw.exe -E -s -S -m core.agents.restart_helper --from-request
    pythonw.exe -E -s -S -m core.agents.restart_helper --pid N --created FILETIME --task NAME --result PATH --port P

The collector can't restart itself from inside. Stage 5.1 C2b: a collector the logon task started runs in the task's job,
which allows no breakaway, so the helper is started by Task Scheduler instead, through its own on-demand task
(autostart.restart_task_name, registered with the logon task; it runs the first line above with the BASE pythonw.exe).
`schtasks /Run` takes no arguments, so on a Hello-approved restart job the collector writes its fixed values (its own pid
and creation time, its logon task's name, the result file in its own folder, its port, the time) to the request file
beside the result file (atomically), runs the restart task, then shuts down through its normal path. The helper reads the
request and deletes it, refuses one older than 60 s, naming another checkout's logon task, or with any field outside the
argument checks below (fix round: then, and when the file is missing, it still waits until no collector answers on the
default port and brings this checkout's own logon task back as in steps 2-4, then writes "refused"), and runs ONCE:
  1. waits for that collector to exit, by its pid AND creation time (150 s at most; "not that process" means the old one
     is gone, so it counts as exited). It never kills, stops or ends anything;
  2. polls `schtasks /Query /TN <task>` until the task is not Running (30 s at most, then it goes on): the task ignores
     a second start while an instance runs (MultipleInstancesPolicy IgnoreNew);
  3. runs `schtasks /Run /TN <task>` (System32's schtasks.exe by absolute path, an argument list, no shell);
  4. waits up to 60 s for a SIGNED health answer from a NEW collector: a new pid, or the old pid reused by a collector
     whose uptime is shorter than the time since the old one exited (`/Run` exits 0 even when the start is ignored, so
     success is judged by the answer, never by the exit code); C2b fix round: /Run is sent again every 5 s meanwhile (a
     start ignored while the old instance lived on is retried; IgnoreNew never lets a repeat start a second one);
  5. writes one fixed word and the whole seconds it took to the result file, atomically, and exits.
Words: ok | still running (the old collector did not exit, or the task stayed Running and no new collector answered) |
task failed (`/Run` failed) | no health (no verified answer from a new collector) | refused (the request file was
missing, too old or not in its shape; the logon task was still brought back). Any
exception is a fixed word, never a traceback in the file.

The request file needs no secret: the same user could write one, and that is fine, because the helper never stops anything
and at worst runs this checkout's logon task (which the same user can run anyway); a forged pid is only waited on, a
forged port gets a signed /health call nothing can answer without the app key, and the result file is pinned to its folder.

The collector's side lives here too, so the shapes are in one place: the helper's argv, the request file's writer, and
the strict reader the next collector uses for the result file.

Imports: the standard library and ctypes. The real schtasks runner is autostart's (it refuses under tests); the real health
check reads the app key and calls the collector exactly as api.CollectorClient does (imported lazily, only there; nothing
here opens the store). The key is never printed or logged; the helper logs nothing at all.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import re
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

MODULE = "core.agents.restart_helper"
FROM_REQUEST = "--from-request"  # C2b: the restart task's only argument
RESULT_FILE = "restart-result.txt"  # in the collector's own (private) store folder
REQUEST_FILE = "restart-request.json"  # C2b: beside the result file, written by the collector before it runs the task
REFUSED = "refused"  # C2b: the request file was missing, too old or not in its shape (the logon task is still run)
WORDS = ("ok", "still running", "task failed", "no health", REFUSED)
ISOLATED = ("-E", "-s", "-S")  # C2b: the restart task's python: no environment variables, no site-packages, no site
UNREADABLE = "unreadable"  # what the collector makes of a result file that is not exactly one word and a number
RESULT_WORDS = (*WORDS, UNREADABLE)
EXIT_WAIT_S = 150.0  # step 1 (fix round: a normal stop with a large WAL checkpoint can take a while)
# step 2 (C0 b: English status text works here; an unknown status goes on at once). C2b: 30 s (was 10): /Run only once
# the old instance has left Running, and a collector started by the task ends its instance only when it has exited
TASK_WAIT_S = 30.0
REQUEST_MAX_AGE_S = 60.0  # C2b: an older request is refused (the collector writes it just before /Run)
REQUEST_AHEAD_S = 5.0  # C2b: a request written this far "in the future" (a clock step) is still believed; more is refused
MAX_REQUEST_BYTES = 1024
REQUEST_KEYS = frozenset({"pid", "created", "task", "result", "port", "written"})
HEALTH_WAIT_S = 60.0  # step 4
RESEND_S = 5.0  # C2b fix round M1 (b): /Run again this often while no new collector has answered
DEFAULT_PORT = 8766  # C2b fix round M1 (a): channel.DEFAULT_PORT (the only port a restart is allowed from)
POLL_S = 0.5
REPLACE_RETRY_S = 0.5
RUN_TIMEOUT_S = 20.0
HEALTH_TIMEOUT_S = 2.0
MAX_SECONDS = 3600  # a duration outside 0..MAX_SECONDS is never believed
MAX_RESULT_BYTES = 64
TASK_RX = re.compile(r"MissionControl-AgentsCollector-[0-9a-f]{12}")  # autostart.task_name's shape
RESTART_TASK_RX = re.compile(r"MissionControl-AgentsRestart-[0-9a-f]{12}")  # C2b: autostart.restart_task_name's shape
RESULT_RX = re.compile(r"(ok|still running|task failed|no health|refused)\n([0-9]{1,4})\n")
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILETIME_EPOCH = 116444736000000000  # 1601-01-01 -> 1970-01-01, in 100 ns


class RealHelperRefused(RuntimeError):
    """The real helper start, process wait, scheduler or health check was asked for under tests."""


def _under_test() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


# --- the helper's logic (pure: every outside call is injected) --------------------------------------------------------------
@dataclass
class Deps:
    wait: Callable[[int, int, float], str]  # (pid, created, timeout_s) -> "exited" | "not that process" | "still running"
    query: Callable[[str], "str | None"]  # task name -> its status text ("Running", "Ready", ...) or None (unknown)
    run: Callable[[str], int]  # task name -> schtasks /Run's exit code (raises when it could not run at all)
    # a VERIFIED health answer: (pid, uptime_s or None), or a bare pid, or None (no answer, unverified, no pid)
    health: Callable[[], "tuple | int | None"]
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep


def restart(pid: int, created: int, task: str, deps: Deps) -> tuple[str, int]:
    """Steps 1-4: (one of WORDS, whole seconds since the start). Never raises: an exception before `/Run` is "task
    failed" (nothing was started), after it "no health" (a start may have happened, but no new collector was verified)."""
    began = deps.clock()

    def seconds() -> int:
        try:
            return max(0, min(MAX_SECONDS, int(round(deps.clock() - began))))
        except Exception:  # noqa: BLE001 - (a broken clock: the word still goes out)
            return 0

    ran = [False]
    try:
        try:
            gone = deps.wait(pid, created, EXIT_WAIT_S)
        except Exception:  # noqa: BLE001 - not known to be gone: never start a second collector beside it
            gone = "still running"
        if gone not in ("exited", "not that process"):
            return "still running", seconds()
        exited_at = deps.clock()  # fix round 4: a reused pid is believed only with an uptime shorter than this
        return _bring_back(task, deps, pid, exited_at, ran), seconds()
    except Exception:  # noqa: BLE001 - a fixed word, never a traceback
        return ("no health" if ran[0] else "task failed"), seconds()


def _bring_back(task: str, deps: Deps, old_pid: int, exited_at: float, ran: list,
                task_wait: float = TASK_WAIT_S) -> str:
    """Steps 2-4, once the old collector is gone: (bounded) wait for the logon task's old instance to leave Running,
    `/Run` it, then wait for a new collector's signed answer. C2b fix round M1 (b): no give-up while the old instance
    still reads Running (or its status can't be read, say in another language): `/Run` goes anyway, and is sent again
    every RESEND_S until a new collector answers or the health bound ends (under IgnoreNew a repeat can never start a
    second collector; a start ignored while the old instance lived on is retried once it has ended). `ran[0]` says
    whether a /Run was attempted (the caller's word for an exception). `task_wait`: how long the old instance may
    stay Running first (recover passes what is left of its exit budget). No resend that could end past the bound."""
    deadline = deps.clock() + task_wait
    running = _task_running(deps, task)
    while running and deps.clock() < deadline:
        deps.sleep(POLL_S)
        running = _task_running(deps, task)
    ran[0] = True
    try:
        code = deps.run(task)
    except Exception:  # noqa: BLE001 - schtasks missing, timed out, refused
        return "task failed"
    if code != 0:
        return "task failed"
    deadline = deps.clock() + HEALTH_WAIT_S
    resend = deps.clock() + RESEND_S
    while True:
        try:
            answered = deps.health()
        except Exception:  # noqa: BLE001 - no verified answer this time
            answered = None
        if _new_collector(answered, old_pid, deps.clock() - exited_at):
            return "ok"
        if deps.clock() >= deadline:
            break
        if deps.clock() >= resend and deadline - deps.clock() >= RUN_TIMEOUT_S:  # fix round M1 (b): the start may have been ignored: once more
            try:
                deps.run(task)
            except Exception:  # noqa: BLE001 - a failed resend changes nothing: the wait goes on
                pass
            resend = deps.clock() + RESEND_S
        deps.sleep(POLL_S)
    # no new collector answered: with the task still Running when it was first run, the old instance lived on
    return "still running" if running else "no health"


def recover(task: str, deps: Deps) -> None:
    """C2b fix round M1 (a): the request was missing or refused, so nothing tells this helper which collector to wait
    for, yet the collector that ran the restart task may be gone already. Wait (bounded) until no collector answers on
    the default port, then bring this checkout's logon task back exactly as a restart does (under IgnoreNew a /Run while
    a collector's instance runs is ignored). A collector still answering after the bound is left alone. Review: a
    collector stops answering early in its stop and may hold its task instance through a long checkpoint, so the old
    instance may stay Running for what is left of the exit budget (at least TASK_WAIT_S). Never raises."""
    try:
        deadline = deps.clock() + EXIT_WAIT_S
        while _answers(deps) and deps.clock() < deadline:
            deps.sleep(POLL_S)
        if _answers(deps):
            return
        left = max(TASK_WAIT_S, deadline - deps.clock())
        _bring_back(task, deps, 0, deps.clock(), [False], left)  # (pid 0: any verified answer is a new collector)
    except Exception:  # noqa: BLE001 - the "refused" word still goes out
        return


def _answers(deps: Deps) -> bool:
    try:
        return _new_collector(deps.health(), 0, 0.0)
    except Exception:  # noqa: BLE001 - no verified answer
        return False


def _new_collector(answered, old_pid: int, since_exit: float) -> bool:
    """A verified answer from a collector started after the old one exited: a positive int pid that differs from the old
    one, or the same pid (Windows reuses pids) with an uptime shorter than the time since the old one was seen gone."""
    new_pid, uptime = answered if isinstance(answered, tuple) and len(answered) == 2 else (answered, None)
    if type(new_pid) is not int or new_pid <= 0:
        return False
    if new_pid != old_pid:
        return True
    return type(uptime) in (int, float) and 0 <= uptime < since_exit


def _task_running(deps: Deps, task: str) -> bool:
    try:
        return deps.query(task) == "Running"
    except Exception:  # noqa: BLE001 - unknown is "not known to be running": go on
        return False


def write_result(path: Path, word: str, seconds: int, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """One fixed word and whole seconds, written to a new temp file beside `path` and moved over it (atomic: the collector
    never reads half a file). Only a word of WORDS and a bounded integer are ever written."""
    if word not in WORDS:
        word = "task failed"
    seconds = seconds if type(seconds) is int and 0 <= seconds <= MAX_SECONDS else 0
    _write_new(path, f"{word}\n{seconds}\n".encode("ascii"), sleep)


def _write_new(path: Path, data: bytes, sleep: Callable[[float], None]) -> None:
    """`data` in a new temp file beside `path`, moved over it (atomic); the temp file never outlives a failure. Shared by
    the result file and (C2b) the request file."""
    path = Path(path)
    temp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(temp, flags, 0o600)
    except FileExistsError:  # review L5: a temp left by a crashed helper with this pid: replace it once
        os.unlink(temp)
        fd = os.open(temp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        try:
            os.replace(temp, path)
        except OSError:  # fix round L-c: the collector (or a scanner) held the old file for a moment: once more
            sleep(REPLACE_RETRY_S)
            os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


# --- the command line ---------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Args:
    pid: int
    created: int
    task: str
    result: Path
    port: int


def _int_arg(text: str, lo: int, hi: int) -> int | None:
    return int(text) if isinstance(text, str) and re.fullmatch(r"[0-9]{1,20}", text) and lo <= int(text) <= hi else None


def parse_args(argv: list[str]) -> Args | None:
    """Exactly the five fixed arguments, each once, each in its shape; anything else is None (the helper then writes
    nothing: a path it can't trust is never written to)."""
    names = ("--pid", "--created", "--task", "--result", "--port")
    if not isinstance(argv, list) or len(argv) != 2 * len(names):
        return None
    given = dict(zip(argv[0::2], argv[1::2]))
    if sorted(given) != sorted(names) or any(not isinstance(v, str) for v in given.values()):
        return None
    pid = _int_arg(given["--pid"], 1, 2 ** 32 - 1)
    created = _int_arg(given["--created"], 1, 2 ** 63 - 1)
    port = _int_arg(given["--port"], 1024, 65535)
    task = given["--task"] if TASK_RX.fullmatch(given["--task"]) else None
    result = Path(given["--result"])
    if None in (pid, created, port, task) or not result.is_absolute() or result.name != RESULT_FILE \
            or "\0" in given["--result"]:
        return None
    return Args(pid, created, task, result, port)


def main(argv: list[str] | None = None, deps: Deps | None = None, *, folder=None,
         now: Callable[[], float] = time.time, task: str | None = None) -> int:
    """One run. 0 when a result was written, 2 for bad arguments (nothing written) or no request file, 3 when a request
    was refused (in --from-request mode both bring the logon task back first and then write "refused"), 1 when the file
    could not be written. Nothing is printed (pythonw has no console)
    and nothing is logged. `folder` (tests) stands in for the default store folder in --from-request mode, `task` for
    this checkout's logon task (the only one a request may name)."""
    argv = sys.argv[1:] if argv is None else argv
    if argv == [FROM_REQUEST]:  # C2b: started by the restart task; the values are in the request file
        try:
            folder = Path(folder) if folder is not None else default_folder()
            task = task if task is not None else own_task()
        except Exception:  # noqa: BLE001 - no folder: nothing to read, nowhere to write
            folder = None
        if folder is None:
            return 2
        args, reason = read_request(folder / REQUEST_FILE, folder, now(), task=task)
        if args is None:
            # fix round M1 (a): the collector that ran this task may be gone: bring this checkout's logon task back
            # anyway (bounded), then answer "refused" (a result nobody waits for is dropped at the next start)
            began = time.monotonic() if deps is None else deps.clock()
            try:
                recover(task, deps if deps is not None else real_deps(DEFAULT_PORT))
            except Exception:  # noqa: BLE001 - the real parts could not be built: nothing was started
                pass
            try:
                spent = int(round((time.monotonic() if deps is None else deps.clock()) - began))
                if reason != "missing" or not os.path.lexists(folder / RESULT_FILE):  # (review: a run by hand never
                    write_result(folder / RESULT_FILE, REFUSED, max(0, min(MAX_SECONDS, spent)))  # replaces a word)
            except Exception:  # noqa: BLE001
                return 1
            return 2 if reason == "missing" else 3
    else:
        args = parse_args(argv)
    if args is None:
        return 2
    try:
        deps = deps if deps is not None else real_deps(args.port)
        word, seconds = restart(args.pid, args.created, args.task, deps)
    except Exception:  # noqa: BLE001 - building the real parts failed: nothing was started
        word, seconds = "task failed", 0
    try:
        write_result(args.result, word, seconds)
    except Exception:  # noqa: BLE001
        return 1
    return 0


# --- C2b: the request file (the collector -> the helper started by the restart task) ----------------------------------------
def default_folder() -> Path | None:
    """The collector's default store folder (api.default_store_path's): the logon task starts the collector there, and
    the launcher refuses a restart from a collector with any other folder (Hooks.default_setup)."""
    from . import api
    path = api.default_store_path()
    return path.parent if path is not None else None


def own_task() -> str:
    """(review L2) This checkout's logon task: the restart task runs this checkout's helper, so a request naming any
    other checkout's logon task is refused."""
    from . import autostart
    return autostart.task_name(autostart.checkout_root())


def request_values(pid: int, created: int, task: str, result: Path, port: int, written: float) -> dict:
    """The request file's content: the collector's own values (never a value from a request) and the wall time."""
    return {"pid": int(pid), "created": int(created), "task": task, "result": str(result), "port": int(port),
            "written": float(written)}


def write_request(path: Path, values: dict, *, sleep: Callable[[float], None] = time.sleep) -> None:
    """The request as JSON in a new temp file beside `path`, moved over it (atomic: the helper never reads half a file).
    Raises when it could not be written (the restart then fails at commit and the collector stays up)."""
    data = json.dumps(values, sort_keys=True).encode("ascii")
    if len(data) > MAX_REQUEST_BYTES:
        raise ValueError("the request is too long")
    _write_new(path, data, sleep)


def _same_folder(a: Path, b: Path) -> bool:
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def read_request(path: Path, folder: Path, now: float, *, task: str | None = None) -> tuple[Args | None, str]:
    """The helper's strict read of the request file: (Args, "") or (None, reason), reason one of "missing" (no file),
    "unreadable" (not a small regular file of JSON), "too old" (more than REQUEST_MAX_AGE_S old, or written ahead of the
    clock by more than REQUEST_AHEAD_S), "bad field" (not exactly the six keys, or a value outside the argument parser's
    checks, or a result file outside `folder`). Never through a link; the file is ALWAYS deleted afterwards."""
    path = Path(path)
    try:
        raw = _read_regular(path, MAX_REQUEST_BYTES)
        if raw is None:
            return None, "missing"
        if raw is _BAD:
            return None, "unreadable"
        try:
            doc = json.loads(raw.decode("ascii"))
        except (UnicodeDecodeError, ValueError):
            return None, "unreadable"
        if not isinstance(doc, dict) or set(doc) != REQUEST_KEYS:
            return None, "bad field"
        written = doc["written"]
        if type(written) not in (int, float) or not -1e12 < written < 1e12:  # (NaN and infinities fail the range)
            return None, "bad field"
        if not -REQUEST_AHEAD_S <= now - written <= REQUEST_MAX_AGE_S:
            return None, "too old"
        if any(type(doc[k]) is not int for k in ("pid", "created", "port")) \
                or any(type(doc[k]) is not str for k in ("task", "result")):
            return None, "bad field"
        args = parse_args(["--pid", str(doc["pid"]), "--created", str(doc["created"]), "--task", doc["task"],
                           "--result", doc["result"], "--port", str(doc["port"])])
        if args is None or not _same_folder(args.result.parent, folder) or (task is not None and args.task != task):
            return None, "bad field"
        return args, ""
    finally:
        with contextlib.suppress(OSError):  # (gone already, or not removable: never read twice either way)
            os.unlink(path)


# --- the real parts (ctypes, schtasks, the signed health call); each refuses under tests -------------------------------------
def wait_for_exit(pid: int, created: int, timeout_s: float) -> str:
    """'exited' | 'not that process' | 'still running' (C0 b). Holding the handle pins the process object, so the pid
    can't be reused while it waits: the creation time is checked once, at open. Read-only: it never ends anything."""
    if _under_test():
        raise RealHelperRefused("the real process wait is not used in tests")
    return _wait_for_exit(pid, created, timeout_s)


def _wait_for_exit(pid: int, created: int, timeout_s: float) -> str:
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.GetProcessTimes.restype = wintypes.BOOL
    k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k.OpenProcess(0x1000 | 0x00100000, False, pid)  # QUERY_LIMITED_INFORMATION | SYNCHRONIZE
    if not handle:
        return "not that process"  # gone already, or not ours to open
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return "not that process"
        if ((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime) != created:
            return "not that process"  # the pid now names another process: the collector is gone
        rc = k.WaitForSingleObject(handle, int(max(0.0, timeout_s) * 1000))
        return "exited" if rc == 0 else "still running"
    finally:
        k.CloseHandle(handle)


def task_status(text: str, task: str) -> str | None:
    """The Status column of `schtasks /Query /TN <task> /FO CSV /NH` output for that task (root folder), or None."""
    for row in csv.reader(io.StringIO(text)):
        if len(row) >= 3 and row[0] == "\\" + task:
            return row[-1].strip()
    return None


def real_deps(port: int) -> Deps:
    if _under_test():
        raise RealHelperRefused("the real helper parts are not used in tests")
    from . import autostart
    runner = autostart.SchtasksRunner()

    def query(task: str) -> str | None:
        done = runner(["/Query", "/TN", task, "/FO", "CSV", "/NH"], RUN_TIMEOUT_S)
        return task_status(autostart.decode_output(done.out), task) if done.code == 0 else None

    def run(task: str) -> int:
        return runner(["/Run", "/TN", task], RUN_TIMEOUT_S).code

    return Deps(wait=wait_for_exit, query=query, run=run, health=signed_health(port))


def signed_health(port: int, *, load_key: Callable[[], bytes] | None = None,
                  client: Callable[..., object] | None = None) -> Callable[[], "tuple | None"]:
    """() -> (pid, uptime_s) from a verified GET /health answer from 127.0.0.1:<port>, made and checked exactly as
    api.CollectorClient does (the app key read with api.load_app_key from the default secret folder, as the clients
    read it), or None. Built lazily on the first call (fix round L-a: a failing import or key read is "no answer", so
    the exit wait and /Run still happen); a failed key read is tried again on the next call. The key is kept in memory
    only, never printed or logged. Tests pass `load_key` and `client`; the real ones refuse under tests."""
    if (load_key is None or client is None) and _under_test():
        raise RealHelperRefused("the real health check is not used in tests")
    holder: dict = {}

    def health() -> tuple | None:
        if "client" not in holder:
            try:
                if load_key is None or client is None:
                    from . import api
                key = load_key() if load_key is not None else api.load_app_key(api.default_secret_dir())
                make = client if client is not None else api.CollectorClient
                holder["client"] = make(key, port, timeout_s=HEALTH_TIMEOUT_S)
            except Exception:  # noqa: BLE001 - no key, no module: no verified answer this time
                return None
        return pid_of(holder["client"].health())
    return health


def pid_of(answer) -> tuple | None:
    """(pid, uptime_s or None) from a CollectorClient answer: only a verified 200 ("ok") whose body names a positive int
    pid; the uptime only when it is a non-negative number."""
    if getattr(answer, "state", None) != "ok":
        return None
    body = getattr(answer, "body", None)
    pid = body.get("pid") if isinstance(body, dict) else None
    if type(pid) is not int or pid <= 0:
        return None
    uptime = body.get("uptime_s")
    return pid, (uptime if type(uptime) in (int, float) and uptime >= 0 else None)


# --- the collector's side ------------------------------------------------------------------------------------------------------
def helper_argv(pythonw, pid: int, created: int, task: str, result: Path, port: int) -> list[str]:
    """The helper's whole command line: the base pythonw.exe, isolated (-E -s -S), the module, the five fixed arguments.
    Every value is the collector's own (never from a request)."""
    return [str(pythonw), "-E", "-s", "-S", "-m", MODULE, "--pid", str(int(pid)), "--created", str(int(created)),
            "--task", task, "--result", str(result), "--port", str(int(port))]


def task_argv(pythonw) -> list[str]:
    """C2b: the restart task's command line (autostart.RESTART_ARGUMENTS after the base pythonw.exe): no value at all
    from the collector or a request; the values go through the request file."""
    return [str(pythonw), *ISOLATED, "-m", MODULE, FROM_REQUEST]


_BAD = object()  # _read_regular: a file that is there but not a small regular file


def _read_regular(path: Path, limit: int):
    """The bytes of a regular file of at most `limit` bytes, None when there is no file, else _BAD (a link, a reparse
    point, a folder, a pipe, too big, or swapped between the check and the open). Shared by the result and request
    reads; deleting the file is the caller's."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError:
        return _BAD
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT \
            or info.st_size > limit:
        return _BAD
    try:
        with open(path, "rb") as handle:
            opened = os.fstat(handle.fileno())  # review L4: the file opened is the one checked (never a pipe)
            if not stat.S_ISREG(opened.st_mode) or (opened.st_ino, opened.st_dev) != (info.st_ino, info.st_dev):
                return _BAD
            raw = handle.read(limit + 1)
    except OSError:
        return _BAD
    return _BAD if len(raw) > limit else raw


def read_result(path: Path) -> tuple[str, int | None] | None:
    """The next collector's strict read: None when there is no file; else (word, seconds) for exactly one WORDS word and
    a whole number of seconds in 0..MAX_SECONDS, each on its own line; anything else is (UNREADABLE, None). Never through
    a link; at most MAX_RESULT_BYTES read; the file is ALWAYS deleted afterwards."""
    path = Path(path)
    try:
        raw = _read_regular(path, MAX_RESULT_BYTES)
        if raw is None:
            return None
        if raw is _BAD:
            return UNREADABLE, None
        try:
            match = RESULT_RX.fullmatch(raw.decode("ascii"))
        except UnicodeDecodeError:
            return UNREADABLE, None
        if match is None or int(match.group(2)) > MAX_SECONDS:
            return UNREADABLE, None
        return match.group(1), int(match.group(2))
    finally:
        try:
            if os.path.lexists(path):
                os.unlink(path)
        except OSError:
            pass


def filetime_text(created: int | None) -> str:
    """A creation FILETIME as local time (for a refusal sentence), or "unknown"."""
    if type(created) is not int or created <= FILETIME_EPOCH:
        return "unknown"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime((created - FILETIME_EPOCH) / 10_000_000))
    except (OverflowError, OSError, ValueError):
        return "unknown"


@dataclass
class Hooks:
    """What the launcher's restart path needs from the collector (core/agents/collector.py builds the real one; tests
    pass fakes). `status` is autostart.Autostart.status; `me` is (this collector's pid, its creation FILETIME);
    C2b: `run_task()` runs this checkout's restart task (autostart.Autostart.run_restart_task: schtasks /Run, its exit
    code; raises when it could not run) after the launcher wrote the request file at `request_path`; `shutdown` asks the
    collector to stop through its normal path; `take_result` reads and deletes the result file (read_result)."""
    status: Callable[[], object]
    me: Callable[[], tuple]
    port: int
    pythonw: Path
    root: Path
    result_path: Path
    request_path: Path
    run_task: Callable[[], int]
    shutdown: Callable[[], object]
    take_result: Callable[[], "tuple | None"]
    # fix round 6 (C2b: and the default store folder): this collector runs on channel.DEFAULT_PORT with the default
    # secret folder and store folder, as the logon task starts it (the helper finds the request in the default folder)
    default_setup: bool = True


if __name__ == "__main__":  # pragma: no cover - the helper's own process
    sys.exit(main())
