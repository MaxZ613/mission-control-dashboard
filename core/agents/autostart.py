"""Stage 3 A7: start the agents collector at logon, per user, with an on/off switch (docs/briefs/s3-a7-autostart.md).

The mechanism is a **Task Scheduler** task for the current user only (decision in docs/briefs/s3-a7-report.md):
- a logon trigger for THIS user's SID, an InteractiveToken principal with RunLevel LeastPrivilege: no admin, no password,
  no highest privileges, no service;
- the action runs the BASE interpreter's ``pythonw.exe`` (no console window) with fixed arguments
  ``-E -s -S -m core.agents.collector --background`` in the checkout folder. The collector is standard-library only, so it
  needs no virtual environment (``-S``: no site-packages at all; ``-E``: no PYTHON* variables; ``-s``: no user site);
- program, arguments and working folder are three separate XML fields, so a project path with spaces needs no quoting
  (the working folder must NOT be quoted; the program path is quoted only when it has a space);
- restart if the launch fails (3 times, 1 minute apart), a 1-minute watchdog repetition (5.2 SF3; it was 10 minutes) that
  brings back a collector that died (ignored while it runs), no time limit, below-normal priority, ignore a second start;
- a fixed name with a per-checkout hash: ``MissionControl-AgentsCollector-<12 hex of sha256(normalised checkout path)>``,
  so a worktree, a test run and the real checkout never share a task.

Everything goes through ``schtasks.exe`` (System32, by absolute path) with an argument list, never a shell string, through
an injectable runner. Nothing in a command comes from a request or from agent data: the command is computed here, from this
checkout and this interpreter. The real runner refuses to run under pytest unless it is built with an explicit opt-in.
``disable`` removes only a task whose action has our shape, and stops a running collector through its own signed
``/shutdown`` (never by image name, never ``schtasks /End``, which would terminate it).

5.2 SF3: a task registered with the old 10-minute watchdog still runs this checkout's collector, so it stays "logon
current" (start now and the in-app restart keep working) but reads "watchdog interval old": the state is stale and setup or
repair re-registers it with the 1-minute watchdog. The installed task changes only then. Start now waits (bounded) for the
logon task's old instance to leave Running before its ``/Run`` (under IgnoreNew a ``/Run`` while it still runs is ignored),
and says "already running" when a collector answers meanwhile.

Stage 5.1 C2b: a second task sits next to the logon task, ``MissionControl-AgentsRestart-<the same checkout id>``. It has
no trigger (on demand only) and runs the collector restart helper (``-E -s -S -m core.agents.restart_helper
--from-request``, the same interpreter, folder, principal and run level), parallel instances, a 10-minute limit, hidden.
The collector's restart job runs it with ``schtasks /Run``, so the helper is started by Task Scheduler, outside the job of
a collector that the logon task started (that job allows no breakaway). Setup and repair register both; "registered and
current" means both match (a setup with only the logon task is out of date: "restart task missing"); disable removes both.
"""

from __future__ import annotations

import csv
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from pathlib import Path

TASK_PREFIX = "MissionControl-AgentsCollector-"
MODULE = "core.agents.collector"
ARGUMENTS = ("-E", "-s", "-S", "-m", MODULE, "--background")
COLLECTOR_FILE = ("core", "agents", "collector.py")  # relative to the working folder: the module the task runs
NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"
RUN_TIMEOUT_S = 20.0
LOGON_DELAY = "PT30S"  # let the desktop settle first
RESTART_INTERVAL = "PT1M"
RESTART_COUNT = 3
# RestartOnFailure only covers a failed launch, not a collector that crashes later. The logon trigger therefore repeats
# (indefinitely, until logoff); with MultipleInstancesPolicy IgnoreNew a repetition does nothing while the task's collector
# runs, and brings it back within this interval after it died. 5.2 SF3: 1 minute (Task Scheduler's shortest), so a watchdog
# exit is back within a minute; each repetition while the collector runs is a no-op.
WATCHDOG_INTERVAL = "PT1M"
OLD_WATCHDOG_INTERVALS = frozenset({"PT10M"})  # 5.2 SF3: earlier setups' interval: still runs, but re-registered on repair
WATCHDOG_OLD = "watchdog interval old"
STOP_WAIT_S = 10.0  # disable: how long to wait for the collector to be gone after /shutdown
START_WAIT_S = 8.0  # start now: how long to wait for the collector to answer
TASK_IDLE_WAIT_S = 15.0  # 5.2 SF3: start now: how long the logon task's old instance may stay Running before the /Run
TASK_POLL_S = 0.5
# 5.2 FX2 (D9 E-L1): start now's whole budget. The app gives the start route 45 s (frontend/src/api/agents.ts
# WIPE_TIMEOUT_MS); with a hung collector each health check costs its full client timeout, so every one is asked only
# when it can answer inside this budget (the re-check before the /Run and the final status keep their room), and the
# answer comes back by then however the collector behaves (the schtasks calls, normally milliseconds, come on top).
START_BUDGET_S = 35.0
HEALTH_BOUND_S = 5.0  # = core/agents/api.py COLLECTOR_TIMEOUT_S, the health client's own timeout (a test pins both)
LOCK_GRACE_S = 3.0  # FX2 review: start now's final status waits for the lock at most this long past START_BUDGET_S
WORKTREE_PARTS = (".claude", "worktrees")

# fixed labels (never a path, never a value from a runner's output)
ACCESS_DENIED = "access denied"
SCHEDULER_FAILED = "task scheduler failed"
TIMED_OUT = "timeout"
NO_SCHTASKS = "schtasks missing"
REFUSED_IN_TESTS = "real task scheduler refused under tests"
UNREADABLE = "task unreadable"
NOT_OURS = "task not ours"
NOT_SUPPORTED = "not supported on this platform"

# C2b: the restart helper's on-demand task (no trigger), registered and removed with the logon task
RESTART_PREFIX = "MissionControl-AgentsRestart-"
RESTART_MODULE = "core.agents.restart_helper"
RESTART_ARGUMENTS = ("-E", "-s", "-S", "-m", RESTART_MODULE, "--from-request")
RESTART_FILE = ("core", "agents", "restart_helper.py")
RESTART_TIME_LIMIT = "PT10M"  # the helper's own bounds add up to about 4 minutes
RESTART_MISSING = "restart task missing"
RESTART_CHANGED = "restart task changed"

PROBLEMS = ("disabled", "settings changed", "interpreter missing", "interpreter changed", "module missing", "working folder changed",
            "arguments changed", "no logon trigger", "runs elevated", "other user", RESTART_MISSING, RESTART_CHANGED,
            WATCHDOG_OLD)
SOFT_PROBLEMS = frozenset({WATCHDOG_OLD})  # 5.2 SF3: stale (setup re-registers it) but the logon task still runs as it should
# (5.2 FX2, the SF3 follow-up: the app's status schema, frontend/src/api/agents.ts AUTOSTART_PROBLEMS, knows every
# label now, WATCHDOG_OLD included, so the labels are served as they are; a test pins both lists.)


class RealSystemRefused(Exception):
    """The real schtasks runner was called from a test without the explicit opt-in."""


class RunnerError(Exception):
    def __init__(self, label: str):
        super().__init__(label)
        self.label = label


@dataclass(frozen=True)
class RunResult:
    code: int
    out: bytes = b""
    err: bytes = b""


def _under_test() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def system32() -> Path:
    """System32 from the OS (never from PATH or an environment variable an agent's shell could set)."""
    if sys.platform != "win32":  # pragma: no cover
        raise RunnerError(NOT_SUPPORTED)
    import ctypes
    buf = ctypes.create_unicode_buffer(260)
    size = ctypes.windll.kernel32.GetSystemDirectoryW(buf, 260)
    if not 0 < size < 260:  # pragma: no cover - the call does not fail on a working Windows
        raise RunnerError(NO_SCHTASKS)
    return Path(buf.value)


class SchtasksRunner:
    """The real runner: ``<System32>\\schtasks.exe`` with an argument list, no window, no shell, a timeout. Under pytest it
    refuses (RealSystemRefused) unless built with ``allow_in_tests=True`` (no test does)."""

    def __init__(self, *, allow_in_tests: bool = False):
        self.allow_in_tests = allow_in_tests

    def __call__(self, args: list[str], timeout: float) -> RunResult:
        if _under_test() and not self.allow_in_tests:
            raise RealSystemRefused(REFUSED_IN_TESTS)
        exe = system32() / "schtasks.exe"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            done = subprocess.run([str(exe), *args], capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
                                  creationflags=flags, check=False)
        except subprocess.TimeoutExpired:
            raise RunnerError(TIMED_OUT) from None
        except FileNotFoundError:
            raise RunnerError(NO_SCHTASKS) from None
        return RunResult(done.returncode, done.stdout or b"", done.stderr or b"")


# --- names and the command -------------------------------------------------------------------------------------------------
def _norm(path) -> str:
    return os.path.normcase(str(Path(path).resolve())).casefold()


def checkout_root() -> Path:
    return Path(__file__).resolve().parents[2]


def checkout_id(root) -> str:
    return hashlib.sha256(_norm(root).encode("utf-8")).hexdigest()[:12]


def task_name(root) -> str:
    return TASK_PREFIX + checkout_id(root)


def restart_task_name(root) -> str:
    """C2b: the restart helper's task, with the logon task's checkout id."""
    return RESTART_PREFIX + checkout_id(root)


def in_worktree(root) -> bool:
    parts = [p.casefold() for p in Path(root).resolve().parts]
    return any(parts[i:i + 2] == list(WORKTREE_PARTS) for i in range(len(parts) - 1))


def base_pythonw() -> Path:
    """The base interpreter's pythonw.exe (a virtual environment's own python.exe is a launcher; the collector needs only
    the standard library)."""
    base = Path(getattr(sys, "_base_executable", None) or sys.executable)
    candidate = base.with_name("pythonw.exe")
    if candidate.is_file():
        return candidate
    return Path(sys.base_prefix) / "pythonw.exe"


@dataclass(frozen=True)
class TaskCommand:
    interpreter: str
    arguments: tuple[str, ...]
    working_dir: str
    logon_user: str | None = None  # the logon trigger's user (None: no logon trigger)
    principal_user: str | None = None
    run_level: str | None = None
    # fields that decide whether the task runs at all (fix round: a task that won't run must never read as "on")
    task_enabled: str | None = "true"  # Settings/Enabled (absent: true)
    trigger_enabled: str | None = "true"  # LogonTrigger/Enabled (absent: true)
    logon_type: str | None = "InteractiveToken"
    repetition: str | None = WATCHDOG_INTERVAL  # LogonTrigger/Repetition/Interval
    time_limit: str | None = "PT0S"  # Settings/ExecutionTimeLimit
    # C2b: read back for the restart task's check (the logon task's values are the defaults)
    instances: str | None = "IgnoreNew"  # Settings/MultipleInstancesPolicy
    triggers: int = 1  # how many triggers of any kind the task has
    # (C2b review L6) what makes `/Run` of the restart task return 0 and start nothing: no start on demand, or no start
    # on battery (Task Scheduler's defaults when absent: true and true; both tasks write "true" and "false")
    on_demand: str | None = "true"  # Settings/AllowStartOnDemand
    battery_start_off: str | None = "false"  # Settings/DisallowStartIfOnBatteries

    def argument_text(self) -> str:
        return subprocess.list2cmdline(list(self.arguments))

    def command_field(self) -> str:
        return f'"{self.interpreter}"' if " " in self.interpreter else self.interpreter

    def lines(self) -> list[str]:
        """What the task runs, for a dry run (the user's own paths, printed to the user's own console)."""
        return [f"program:        {self.interpreter}", f"arguments:      {self.argument_text()}",
                f"working folder: {self.working_dir}"]


def expected_command(root, interpreter, user_sid: str) -> TaskCommand:
    return TaskCommand(str(interpreter), ARGUMENTS, str(Path(root).resolve()), user_sid, user_sid, "LeastPrivilege")


def expected_restart_command(root, interpreter, user_sid: str) -> TaskCommand:
    """C2b: the restart task: the helper, the same interpreter, folder, principal and run level; no trigger at all."""
    return TaskCommand(str(interpreter), RESTART_ARGUMENTS, str(Path(root).resolve()), None, user_sid, "LeastPrivilege",
                       trigger_enabled=None, repetition=None, time_limit=RESTART_TIME_LIMIT, instances="Parallel",
                       triggers=0)


def task_xml(command: TaskCommand) -> str:
    """The task definition (Task Scheduler schema 1.2). Built with ElementTree, so every value is escaped."""
    ET.register_namespace("", NS)

    def sub(parent, tag, text=None):
        node = ET.SubElement(parent, f"{{{NS}}}{tag}")
        if text is not None:
            node.text = text
        return node

    task = ET.Element(f"{{{NS}}}Task", {"version": "1.2"})
    info = sub(task, "RegistrationInfo")
    sub(info, "Description", "Mission Control: starts the agents collector at logon (per user, no admin). "
                             "Created by the dashboard's autostart switch; remove it there or with "
                             "tools/agents_autostart.py disable.")
    trigger = sub(sub(task, "Triggers"), "LogonTrigger")
    repetition = sub(trigger, "Repetition")  # the watchdog (no Duration: until logoff); Windows' export order
    sub(repetition, "Interval", WATCHDOG_INTERVAL)
    sub(repetition, "StopAtDurationEnd", "false")
    sub(trigger, "Enabled", "true")
    sub(trigger, "UserId", command.logon_user)  # the SID: unambiguous at registration (the read-back may be a name)
    sub(trigger, "Delay", LOGON_DELAY)
    principal = sub(sub(task, "Principals"), "Principal")
    principal.set("id", "Author")
    sub(principal, "UserId", command.principal_user)
    sub(principal, "LogonType", "InteractiveToken")
    sub(principal, "RunLevel", "LeastPrivilege")
    settings = sub(task, "Settings")
    for tag, text in (("MultipleInstancesPolicy", "IgnoreNew"), ("DisallowStartIfOnBatteries", "false"),
                      ("StopIfGoingOnBatteries", "false"), ("AllowHardTerminate", "true"),
                      ("StartWhenAvailable", "false"), ("RunOnlyIfNetworkAvailable", "false")):
        sub(settings, tag, text)
    idle = sub(settings, "IdleSettings")
    sub(idle, "StopOnIdleEnd", "false")
    sub(idle, "RestartOnIdle", "false")
    for tag, text in (("AllowStartOnDemand", "true"), ("Enabled", "true"), ("Hidden", "false"),
                      ("RunOnlyIfIdle", "false"), ("WakeToRun", "false"), ("ExecutionTimeLimit", "PT0S"),
                      ("Priority", "7")):
        sub(settings, tag, text)
    restart = sub(settings, "RestartOnFailure")
    sub(restart, "Interval", RESTART_INTERVAL)
    sub(restart, "Count", str(RESTART_COUNT))
    actions = sub(task, "Actions")
    actions.set("Context", "Author")
    exec_ = sub(actions, "Exec")
    sub(exec_, "Command", command.command_field())
    sub(exec_, "Arguments", command.argument_text())
    sub(exec_, "WorkingDirectory", command.working_dir)  # never quoted: a quoted "Start in" breaks the task
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + ET.tostring(task, encoding="unicode")


def restart_task_xml(command: TaskCommand) -> str:
    """C2b: the restart helper's task (schema 1.2): no trigger (on demand only: the collector's restart job runs it), the
    logon task's principal, parallel instances (a hung earlier helper can't swallow a later run), a 10-minute limit, no
    battery stops, hidden. Built with ElementTree, so every value is escaped."""
    ET.register_namespace("", NS)

    def sub(parent, tag, text=None):
        node = ET.SubElement(parent, f"{{{NS}}}{tag}")
        if text is not None:
            node.text = text
        return node

    task = ET.Element(f"{{{NS}}}Task", {"version": "1.2"})
    sub(sub(task, "RegistrationInfo"), "Description",
        "Mission Control: the agents collector's restart helper, run on demand only (no trigger) by the collector's "
        "restart job. Created with the dashboard's autostart switch; removed with it.")
    account = sub(sub(task, "Principals"), "Principal")  # (the logon task's principal: same user, logon type, level)
    account.set("id", "Author")
    for tag, text in {"UserId": command.principal_user, "LogonType": "InteractiveToken",
                      "RunLevel": "LeastPrivilege"}.items():
        sub(account, tag, text)
    settings = sub(task, "Settings")
    for tag, text in {"MultipleInstancesPolicy": "Parallel", "DisallowStartIfOnBatteries": "false",
                      "StopIfGoingOnBatteries": "false", "AllowHardTerminate": "true",
                      "StartWhenAvailable": "false", "RunOnlyIfNetworkAvailable": "false"}.items():
        sub(settings, tag, text)
    idle = sub(settings, "IdleSettings")
    sub(idle, "StopOnIdleEnd", "false")
    sub(idle, "RestartOnIdle", "false")
    for tag, text in {"AllowStartOnDemand": "true", "Enabled": "true", "Hidden": "true", "RunOnlyIfIdle": "false",
                      "WakeToRun": "false", "ExecutionTimeLimit": RESTART_TIME_LIMIT, "Priority": "7"}.items():
        sub(settings, tag, text)
    actions = sub(task, "Actions")
    actions.set("Context", "Author")
    run = sub(actions, "Exec")
    for tag, text in {"Command": command.command_field(), "Arguments": command.argument_text(),
                      "WorkingDirectory": command.working_dir}.items():  # (never quoted, as the logon task's)
        sub(run, tag, text)
    return '<?xml version="1.0" encoding="UTF-16"?>\n' + ET.tostring(task, encoding="unicode")


def decode_output(data: bytes) -> str:
    """schtasks writes UTF-16 to a file but the console code page to a pipe; accept both."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if len(data) > 1 and b"\x00" in data[:200]:
        return data.decode("utf-16-le", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode("oem")
        except (LookupError, UnicodeDecodeError):
            return data.decode("latin-1")


_LEADING = " \t\r\n" + chr(0xFEFF)  # ElementTree takes a BOM and the UTF-16 declaration, but nothing before them


def split_arguments(text: str) -> tuple[str, ...]:
    """Split an argument string by the Windows command-line rules (the inverse of subprocess.list2cmdline)."""
    out, i, n = [], 0, len(text)
    while i < n:
        while i < n and text[i] in " \t":
            i += 1
        if i >= n:
            break
        token, quoted = [], False
        while i < n and (quoted or text[i] not in " \t"):
            if text[i] == "\\":
                j = i
                while j < n and text[j] == "\\":
                    j += 1
                if j < n and text[j] == '"':
                    token.append("\\" * ((j - i) // 2))
                    if (j - i) % 2:
                        token.append('"')
                        j += 1
                    i = j
                else:
                    token.append("\\" * (j - i))
                    i = j
                continue
            if text[i] == '"':
                quoted = not quoted
            else:
                token.append(text[i])
            i += 1
        out.append("".join(token))
    return tuple(out)


def parse_task_xml(text: str) -> TaskCommand | None:
    """The first Exec action and the logon trigger of a task definition, or None when it has neither shape."""
    try:
        root = ET.fromstring(text.lstrip(_LEADING))
    except ET.ParseError:
        return None

    def find(node, path):
        return node.find("/".join(f"{{{NS}}}{p}" for p in path.split("/"))) if node is not None else None

    def text_of(node, path):
        found = find(node, path)
        return (found.text or "").strip() if found is not None and found.text is not None else None

    exec_ = find(root, "Actions/Exec")
    if exec_ is None:
        return None
    program = text_of(exec_, "Command") or ""
    if len(program) >= 2 and program[0] == program[-1] == '"':
        program = program[1:-1]
    trigger = find(root, "Triggers/LogonTrigger")
    principal = find(root, "Principals/Principal")
    settings = find(root, "Settings")

    def flag(node, path):  # Task Scheduler's default for an absent Enabled is true
        value = text_of(node, path)
        return "true" if value is None else value.casefold()

    return TaskCommand(program, split_arguments(text_of(exec_, "Arguments") or ""), text_of(exec_, "WorkingDirectory") or "",
                       text_of(trigger, "UserId") if trigger is not None else None,
                       text_of(principal, "UserId"), text_of(principal, "RunLevel"),
                       flag(settings, "Enabled"), flag(trigger, "Enabled") if trigger is not None else None,
                       text_of(principal, "LogonType"), text_of(trigger, "Repetition/Interval"),
                       text_of(settings, "ExecutionTimeLimit"), text_of(settings, "MultipleInstancesPolicy"),
                       len(list(find(root, "Triggers"))) if find(root, "Triggers") is not None else 0,
                       flag(settings, "AllowStartOnDemand"), flag(settings, "DisallowStartIfOnBatteries"))


def is_ours(command: TaskCommand) -> bool:
    """A task this module created: our module, run with -m, by a pythonw.exe."""
    args = command.arguments
    runs_module = any(args[i:i + 2] == ("-m", MODULE) for i in range(len(args) - 1))
    return runs_module and Path(command.interpreter).name.casefold() == "pythonw.exe"


def is_restart_ours(command: TaskCommand) -> bool:
    """C2b: a restart task this module created: the helper's module, run with -m, by a pythonw.exe."""
    pairs = zip(command.arguments, command.arguments[1:])
    return Path(command.interpreter).name.casefold() == "pythonw.exe" and ("-m", RESTART_MODULE) in pairs


def account_names(sid: str) -> tuple[str, ...]:
    """``DOMAIN\\name`` and the bare name of the account behind a SID (read-only: LookupAccountSidW), or () when it can't
    be resolved. Task Scheduler may keep a trigger's user as a name and read it back that way, not as the SID enable wrote."""
    if sys.platform != "win32":  # pragma: no cover
        return ()
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    advapi.LookupAccountSidW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR, wintypes.LPDWORD,
                                         wintypes.LPWSTR, wintypes.LPDWORD, wintypes.LPDWORD]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    psid = ctypes.c_void_p()
    if not advapi.ConvertStringSidToSidW(sid, ctypes.byref(psid)):
        return ()
    try:
        name, domain = ctypes.create_unicode_buffer(256), ctypes.create_unicode_buffer(256)
        name_len, domain_len, use = wintypes.DWORD(256), wintypes.DWORD(256), wintypes.DWORD()
        if not advapi.LookupAccountSidW(None, psid, name, ctypes.byref(name_len), domain, ctypes.byref(domain_len),
                                        ctypes.byref(use)):
            return ()
        return (f"{domain.value}\\{name.value}", name.value) if domain.value else (name.value,)
    finally:
        kernel.LocalFree(psid)


def account_sid(name: str) -> str | None:
    """The SID of an account name (``DOMAIN\\name``, ``MicrosoftAccount\\…``, ``AzureAD\\…``, a UPN), read-only
    (LookupAccountNameW), or None. Lets a trigger user that Windows reads back by name be compared by SID."""
    if sys.platform != "win32" or not name:  # pragma: no cover - the project runs on Windows
        return None
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.LookupAccountNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPDWORD,
                                          wintypes.LPWSTR, wintypes.LPDWORD, wintypes.LPDWORD]
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    sid_buf = ctypes.create_string_buffer(256)
    domain = ctypes.create_unicode_buffer(256)
    sid_len, domain_len, use = wintypes.DWORD(256), wintypes.DWORD(256), wintypes.DWORD()
    if not advapi.LookupAccountNameW(None, name, sid_buf, ctypes.byref(sid_len), domain, ctypes.byref(domain_len),
                                     ctypes.byref(use)):
        return None
    text = wintypes.LPWSTR()
    if not advapi.ConvertSidToStringSidW(sid_buf, ctypes.byref(text)):  # pragma: no cover - a looked-up SID converts
        return None
    try:
        return text.value
    finally:
        kernel.LocalFree(text)


def same_user(found: str, expected: str, aliases=(), sid_of=None) -> bool:
    """The task's user is this user: the SID enable wrote, one of the account's names, or (``sid_of``: name -> SID) any
    name that resolves to that SID."""
    if found.casefold() in {expected.casefold(), *(a.casefold() for a in aliases if a)}:
        return True
    if sid_of is None or not found or found.upper().startswith("S-1-"):
        return False
    try:
        resolved = sid_of(found)
    except Exception:  # an unresolvable name is simply not this user
        return False
    return bool(resolved) and resolved.casefold() == expected.casefold()


def problems_of(found: TaskCommand, expected: TaskCommand, aliases=(), sid_of=None) -> tuple[str, ...]:
    """Why a registered command no longer runs this checkout's collector the way enable registers it (fixed labels).
    ``aliases``: the user's account names, accepted for the task's user beside the SID; ``sid_of`` resolves other names."""
    out = []
    if found.task_enabled != "true" or found.trigger_enabled not in (None, "true"):
        out.append("disabled")
    old_watchdog = found.repetition != expected.repetition and found.repetition in OLD_WATCHDOG_INTERVALS
    if (found.logon_type != expected.logon_type or (found.repetition != expected.repetition and not old_watchdog)
            or found.time_limit != expected.time_limit
            or (found.principal_user and expected.principal_user
                and not same_user(found.principal_user, expected.principal_user, aliases, sid_of))):
        out.append("settings changed")
    if not Path(found.interpreter).is_file():
        out.append("interpreter missing")
    elif _norm(found.interpreter) != _norm(expected.interpreter):
        out.append("interpreter changed")
    if not found.working_dir or not Path(found.working_dir, *COLLECTOR_FILE).is_file():
        out.append("module missing")
    if not found.working_dir or _norm(found.working_dir) != _norm(expected.working_dir):
        out.append("working folder changed")
    if found.arguments != expected.arguments:
        out.append("arguments changed")
    if found.logon_user is None:
        out.append("no logon trigger")
    elif expected.logon_user and not same_user(found.logon_user, expected.logon_user, aliases, sid_of):
        out.append("other user")
    if found.run_level is not None and found.run_level != "LeastPrivilege":
        out.append("runs elevated")
    if old_watchdog and "settings changed" not in out:
        out.append(WATCHDOG_OLD)
    return tuple(out)


def stale_elsewhere(command: TaskCommand) -> bool:
    """Another checkout's task that can no longer run (the checkout or its interpreter is gone)."""
    return (not Path(command.interpreter).is_file() or not command.working_dir
            or not Path(command.working_dir, *COLLECTOR_FILE).is_file())


def restart_problems_of(task: TaskCommand, want: TaskCommand, aliases=(), sid_of=None) -> tuple[str, ...]:
    """C2b: why a registered restart task no longer runs this checkout's helper the way enable registers it (the logon
    task's labels; "no trigger" is the expected shape here, and any trigger at all is "settings changed")."""
    folder = task.working_dir
    user_ok = bool(task.principal_user and want.principal_user) \
        and same_user(task.principal_user, want.principal_user, aliases, sid_of)  # (review L6: no user is changed too)
    checks = (
        ("disabled", task.task_enabled != "true" or task.on_demand != "true"),  # (/Run would start nothing)
        ("settings changed", (task.logon_type, task.time_limit, task.instances, task.triggers)
         != (want.logon_type, want.time_limit, want.instances, 0) or not user_ok
         or task.battery_start_off != "false"),
        ("interpreter missing", not Path(task.interpreter).is_file()),
        ("interpreter changed", Path(task.interpreter).is_file() and _norm(task.interpreter) != _norm(want.interpreter)),
        ("module missing", not folder or not Path(folder, *RESTART_FILE).is_file()),
        ("working folder changed", not folder or _norm(folder) != _norm(want.working_dir)),
        ("arguments changed", task.arguments != want.arguments),
        ("runs elevated", task.run_level not in (None, "LeastPrivilege")),
    )
    return tuple(label for label, found in checks if found)


def restart_stale_elsewhere(command: TaskCommand) -> bool:
    """C2b: another checkout's restart task that can no longer run (the checkout or its interpreter is gone)."""
    folder = command.working_dir
    return not (Path(command.interpreter).is_file() and folder and Path(folder, *RESTART_FILE).is_file())


def classify(result: RunResult) -> str:
    text = (decode_output(result.err) + " " + decode_output(result.out)).casefold()
    if "access is denied" in text or "0x80070005" in text:
        return ACCESS_DENIED
    return SCHEDULER_FAILED


# --- status and the actions ------------------------------------------------------------------------------------------------
@dataclass
class Status:
    name: str
    registered: bool | None = None  # None: unknown (the runner failed)
    current: bool | None = None
    problems: tuple[str, ...] = ()
    ours: bool | None = None
    collector: str = "not_running"  # running | not_running | unverified
    pid: int | None = None
    others: int = 0  # other checkouts' tasks
    others_stale: int = 0
    in_worktree: bool = False
    error: str | None = None
    # C2b: the restart task beside the logon task. `current` above is both tasks matching; `logon_current` the logon
    # task alone (an older setup with only the logon task is logon-current but not current: "restart task missing").
    logon_current: bool | None = None
    restart_name: str = ""
    restart_registered: bool | None = None
    restart_ours: bool | None = None
    restart_current: bool | None = None

    @property
    def state(self) -> str:
        if self.error is not None:
            return "error"
        if not self.registered:
            return "off"
        if self.current and not self.others_stale:
            return "on"
        return "stale"

    def as_json(self) -> dict:
        return {"state": self.state, "registered": self.registered, "current": self.current,
                "problems": list(self.problems), "collector": self.collector, "others": self.others,
                "others_stale": self.others_stale, "in_worktree": self.in_worktree, "error": self.error,
                "name": self.name}


@dataclass
class Outcome:
    ok: bool
    action: str
    changed: bool = False
    note: str = ""
    error: str | None = None
    plan: list[str] = field(default_factory=list)
    status: Status | None = None


def collector_state(answer) -> tuple[str, int | None]:
    """A CollectorClient answer (core/agents/api.py) as running / not_running / unverified, with the collector's pid when
    the signed health carried one. None (no client to ask, e.g. no app key) is unverified: something may be running."""
    if answer is None:
        return "unverified", None
    state = getattr(answer, "state", "down")
    if state == "down":
        return "not_running", None
    if state == "ok":
        body = getattr(answer, "body", None) or {}
        pid = body.get("pid") if isinstance(body, dict) else None
        return "running", pid if type(pid) is int and pid > 0 else None
    return "unverified", None


def shutdown_collector(client):
    """The collector's own stop path: a signed POST /shutdown, its answer verified (api.CollectorClient's signer)."""
    if hasattr(client, "shutdown"):
        return client.shutdown()
    return client._call("POST", "/shutdown", {}, client.timeout_s)  # noqa: SLF001 - the same signed call as wipe


class Autostart:
    """Status, enable, disable, repair and start for this checkout's task. Everything external is injected:
    ``runner`` (schtasks), ``health`` (-> CollectorClient-like answer), ``shutdown`` (-> answer), ``user_sid``,
    ``user_names`` (SID -> the account's names), the interpreter and the clock. One action at a time (a lock)."""

    def __init__(self, root=None, *, runner=None, interpreter=None, user_sid=None, health=None, shutdown=None,
                 user_names=account_names, sid_of=account_sid, sleep=time.sleep, monotonic=time.monotonic):
        self.user_names = user_names
        self.sid_of = sid_of
        self._aliases: tuple[str, ...] | None = None
        self.root = Path(root) if root is not None else checkout_root()
        self.runner = runner if runner is not None else SchtasksRunner()
        self.interpreter = Path(interpreter) if interpreter is not None else base_pythonw()
        self._user_sid = user_sid
        self.health = health
        self.shutdown = shutdown
        self.sleep, self.monotonic = sleep, monotonic
        self.name = task_name(self.root)
        self.restart_name = restart_task_name(self.root)  # C2b
        self._lock = threading.Lock()

    # --- helpers ---
    def user_sid(self) -> str:
        if self._user_sid is None:
            from . import winsec
            self._user_sid = winsec.current_user_sid()
        return self._user_sid

    def aliases(self) -> tuple[str, ...]:
        if self._aliases is None:
            try:
                self._aliases = tuple(self.user_names(self.user_sid()))
            except Exception:  # an unresolvable account: only the SID itself is accepted
                self._aliases = ()
        return self._aliases

    def expected(self) -> TaskCommand:
        return expected_command(self.root, self.interpreter, self.user_sid())

    def expected_restart(self) -> TaskCommand:
        return expected_restart_command(self.root, self.interpreter, self.user_sid())

    def _run(self, args: list[str]) -> RunResult:
        try:
            return self.runner(args, RUN_TIMEOUT_S)
        except RealSystemRefused:
            raise RunnerError(REFUSED_IN_TESTS) from None
        except RunnerError:
            raise
        except OSError:
            raise RunnerError(SCHEDULER_FAILED) from None

    def _list(self) -> set[str]:
        """Every task name at the root folder (locale-independent: CSV, no header)."""
        result = self._run(["/Query", "/FO", "CSV", "/NH"])
        if result.code != 0:
            raise RunnerError(classify(result))
        names = set()
        for row in csv.reader(io.StringIO(decode_output(result.out))):
            if row and row[0].startswith("\\") and row[0].count("\\") == 1:
                names.add(row[0][1:])
        return names

    def _query(self, name: str, names: set[str] | None = None) -> tuple[bool, TaskCommand | None]:
        """(registered, its command) for one task name; RunnerError when it can't be told."""
        result = self._run(["/Query", "/TN", name, "/XML"])
        if result.code == 0:
            command = parse_task_xml(decode_output(result.out))
            if command is None:
                raise RunnerError(UNREADABLE)
            return True, command
        if names is None:
            names = self._list()
        if name in names:
            raise RunnerError(classify(result))
        return False, None

    def _collector(self) -> tuple[str, int | None]:
        if self.health is None:
            return "not_running", None
        try:
            return collector_state(self.health())
        except Exception:  # an unexpected client failure is "unverified", never a crash of the switch
            return "unverified", None

    def _fits(self, end: float | None) -> bool:
        """5.2 FX2 (D9 E-L1): a health check (at most HEALTH_BOUND_S) can still finish by `end` (None: no bound)."""
        return end is None or self.monotonic() + HEALTH_BOUND_S <= end

    def _status(self, end: float | None = None) -> Status:
        """The switch's state. `end` (start now's budget): the collector's health is asked only when it can answer by
        then, else it reads "unverified" (5.2 FX2, D9 E-L1)."""
        status = Status(self.name, in_worktree=in_worktree(self.root), restart_name=self.restart_name)
        status.collector, status.pid = self._collector() if self._fits(end) else ("unverified", None)
        try:
            names = self._list()
            registered, command = self._query(self.name, names) if self.name in names else (False, None)
            status.registered = registered
            found, theirs = self._query(self.restart_name, names) if self.restart_name in names else (False, None)
            status.restart_registered = found
            if theirs is not None:  # C2b: the restart task, checked like the logon task
                status.restart_ours = is_restart_ours(theirs)
                status.restart_current = status.restart_ours and not restart_problems_of(
                    theirs, self.expected_restart(), self.aliases(), self.sid_of)
            if command is not None:
                status.ours = is_ours(command)
                status.problems = problems_of(command, self.expected(), self.aliases(), self.sid_of) if status.ours else (NOT_OURS,)
                status.logon_current = status.ours and not set(status.problems) - SOFT_PROBLEMS
                if status.ours and not found:
                    status.problems += (RESTART_MISSING,)
                elif status.ours and not status.restart_current:
                    status.problems += (RESTART_CHANGED,)
                status.current = status.ours and not status.problems
            for other in sorted(n for n in names if n.startswith(TASK_PREFIX) and n != self.name):
                found, theirs = self._query(other, names)
                if found and theirs is not None and is_ours(theirs):
                    status.others += 1
                    status.others_stale += stale_elsewhere(theirs)
        except RunnerError as error:
            status.error = error.label
        return status

    def _stale_others(self) -> list[str]:
        names = self._list()
        out = []
        for other in sorted(n for n in names if n.startswith(TASK_PREFIX) and n != self.name):
            found, theirs = self._query(other, names)
            if found and theirs is not None and is_ours(theirs) and stale_elsewhere(theirs):
                out.append(other)
        # C2b: another checkout's restart task of our shape that can no longer run goes too
        for other in sorted(n for n in names if n.startswith(RESTART_PREFIX) and n != self.restart_name):
            found, theirs = self._query(other, names)
            if found and theirs is not None and is_restart_ours(theirs) and restart_stale_elsewhere(theirs):
                out.append(other)
        return out

    def _register(self, name: str | None = None, text: str | None = None) -> None:
        """Register one task from its XML (default: this checkout's logon task)."""
        name = self.name if name is None else name
        folder = Path(tempfile.mkdtemp(prefix="mc-autostart-"))  # the user's own temp folder
        try:
            path = folder / "task.xml"
            path.write_text(task_xml(self.expected()) if text is None else text, encoding="utf-16")
            result = self._run(["/Create", "/TN", name, "/XML", str(path), "/F"])
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        if result.code != 0:
            raise RunnerError(classify(result))

    def _register_restart(self) -> None:
        """C2b: the restart helper's on-demand task."""
        self._register(self.restart_name, restart_task_xml(self.expected_restart()))

    def _delete(self, name: str) -> None:
        result = self._run(["/Delete", "/TN", name, "/F"])
        if result.code != 0:
            raise RunnerError(classify(result))

    def _stop_collector(self) -> str:
        """'' when nothing ran; 'stopped'; 'stop not confirmed'; 'unverified collector left running'."""
        state, _ = self._collector()
        if state == "not_running":
            return ""
        if state == "unverified" or self.shutdown is None:
            return "unverified collector left running"
        try:
            answer = self.shutdown()
        except Exception:
            answer = None
        if getattr(answer, "state", None) != "ok":
            return "stop not confirmed"
        deadline = self.monotonic() + STOP_WAIT_S
        while self.monotonic() < deadline:
            if self._collector()[0] == "not_running":
                return "stopped"
            self.sleep(0.25)
        return "stop not confirmed"

    # --- the actions ---
    def status(self) -> Status:
        with self._lock:
            return self._status()

    def enable(self, dry_run: bool = False) -> Outcome:
        with self._lock:
            return self._enable(dry_run, "enable")

    def _enable(self, dry_run: bool, action: str) -> Outcome:
        before = self._status()
        if before.error is not None:
            return Outcome(False, action, error=before.error, status=before)
        if before.registered and before.ours is False:
            return Outcome(False, action, error=NOT_OURS, status=before)
        if before.restart_registered and before.restart_ours is False:  # C2b: never overwrite a task we did not make
            return Outcome(False, action, error=NOT_OURS, status=before)
        if before.registered and before.current:
            return Outcome(True, action, note="already on", status=before)
        # C2b: only what is not current is registered (a current logon task is never replaced under its collector)
        logon = not (before.registered and before.logon_current and not set(before.problems) & SOFT_PROBLEMS)
        restart = not before.restart_current
        plan = []
        if logon:
            plan = [f"register task {self.name} (at logon of this user, no admin)", *self.expected().lines()]
            if before.registered:
                plan[0] = f"re-register task {self.name} (it was stale: {', '.join(before.problems)})"
        if restart:
            plan += [f"register task {self.restart_name} (on demand only, no trigger: the collector's restart helper)",
                     *self.expected_restart().lines()]
        if dry_run:
            return Outcome(True, action, note="dry run", plan=plan, status=before)
        try:
            if logon:
                self._register()
        except RunnerError as error:
            return Outcome(False, action, error=error.label, plan=plan, status=self._status())
        try:
            if restart:
                self._register_restart()
        except RunnerError as error:
            if logon and not before.registered:  # C2b: a fresh enable that failed half way leaves nothing behind
                try:
                    self._delete(self.name)
                except RunnerError:
                    return Outcome(False, action, changed=True, error=error.label, plan=plan, status=self._status())
            return Outcome(False, action, changed=logon and bool(before.registered), error=error.label, plan=plan,
                           status=self._status())
        after = self._status()
        if not after.current:
            if before.registered:  # the old task is replaced either way: say so, but don't claim it was verified
                return Outcome(True, action, changed=True, note="on, unverified", plan=plan, status=after)
            try:  # nothing was registered before: never leave a live task that does not read back as ours
                self._delete(self.name)
                if restart:
                    self._delete(self.restart_name)
            except RunnerError:
                return Outcome(False, action, changed=True, error="registered task does not match", plan=plan,
                               status=self._status())
            return Outcome(False, action, note="rolled back", error="registered task does not match", plan=plan,
                           status=self._status())
        return Outcome(True, action, changed=True, note="repaired" if before.registered else "on", plan=plan,
                       status=after)

    def disable(self, dry_run: bool = False, stop: bool = True) -> Outcome:
        with self._lock:
            before = self._status()
            if before.error is not None:
                return Outcome(False, "disable", error=before.error, status=before)
            if before.registered and not before.ours:
                return Outcome(False, "disable", error=NOT_OURS, status=before)
            plan = []
            # stop first, then delete: the collector shuts down on its own path, never as a task instance Windows ends.
            # With autostart already off, a running collector was started by hand: it is left alone (fix round).
            stop = stop and bool(before.registered)
            if stop and before.collector != "not_running":
                plan.append("stop the running collector (its signed /shutdown)")
            if before.registered:
                plan.append(f"delete task {self.name}")
            restart = bool(before.restart_registered and before.restart_ours)  # C2b: ours only (never another's)
            if restart:
                plan.append(f"delete task {self.restart_name}")
            if dry_run:
                return Outcome(True, "disable", note="dry run", plan=plan, status=before)
            note = self._stop_collector() if stop else ""
            changed = False
            if before.registered:
                try:
                    self._delete(self.name)
                except RunnerError as error:
                    return Outcome(False, "disable", changed=note == "stopped", error=error.label, plan=plan,
                                   status=self._status())
                changed = True
            if restart:
                try:
                    self._delete(self.restart_name)
                except RunnerError as error:
                    return Outcome(False, "disable", changed=changed or note == "stopped", error=error.label,
                                   plan=plan, status=self._status())
                changed = True
            after = self._status()
            return Outcome(True, "disable", changed=changed or note == "stopped",
                           note=note or ("off" if changed else "already off"), plan=plan, status=after)

    def repair(self, dry_run: bool = False) -> Outcome:
        """Re-register this checkout's task if it is registered but stale, and delete other checkouts' tasks of our shape
        that can no longer run (a moved or deleted checkout, a removed interpreter). Never turns autostart on: with no task
        of its own, only the dead ones are removed."""
        with self._lock:
            before = self._status()
            if before.error is not None:
                return Outcome(False, "repair", error=before.error, status=before)
            try:
                stale = self._stale_others()
            except RunnerError as error:
                return Outcome(False, "repair", error=error.label, status=self._status())
            if before.registered:
                outcome = self._enable(dry_run, "repair")
                if not outcome.ok:
                    return outcome
            else:
                outcome = Outcome(True, "repair", note="dry run" if dry_run else "", status=before)
            outcome.plan += [f"delete stale task {name}" for name in stale]
            if dry_run:
                return outcome
            for name in stale:
                try:
                    self._delete(name)
                except RunnerError as error:
                    return Outcome(False, "repair", changed=True, error=error.label, plan=outcome.plan,
                                   status=self._status())
                outcome.changed = True
            if outcome.note in ("", "already on"):
                outcome.note = "repaired" if stale else "nothing to repair"
            outcome.status = self._status()
            return outcome

    def _task_running(self) -> bool:
        """5.2 SF3: whether the logon task's instance reads Running (``/Query /TN <name> /FO CSV /NH``). Unknown (a failed
        query, another language's word) is "not known to be running": the start goes on."""
        from .restart_helper import task_status  # (stdlib only; it imports this module lazily, never at load)
        try:
            result = self._run(["/Query", "/TN", self.name, "/FO", "CSV", "/NH"])
        except RunnerError:
            return False
        return result.code == 0 and task_status(decode_output(result.out), self.name) == "Running"

    def start(self, wait: bool = True) -> Outcome:
        """Start the collector now through the registered task (schtasks /Run): the Task Scheduler starts it, so it is not
        a child of the dashboard (whose sidecar job kills its children on close). 5.2 SF3: first wait (bounded by
        TASK_IDLE_WAIT_S) while the task's old instance still reads Running (a collector that is exiting, or a watchdog
        start under way): a /Run then would be ignored (IgnoreNew). A collector that answers meanwhile is "already running"
        and no /Run is sent; past the bound the /Run goes anyway, and is sent once more if the instance leaves Running
        during the answer wait. Then wait for the collector's signed answer. The waits run outside the lock (SF3 review:
        a status read waits on it, and its client gives up after 10 s); the checks are made again under the lock just
        before the /Run (and before the resend: 5.2 FX2, D9 E-L3), so a switch turned off meanwhile is never run.
        5.2 FX2 (D9 E-L1): the whole start, waits included, answers within START_BUDGET_S, inside the app's 45 s: each
        health check is asked only when it can answer in time (a hung collector costs its full timeout per check)."""
        end = self.monotonic() + START_BUDGET_S
        # (FX2 review: every lock wait is bounded too, so a status read stuck on a hung collector, or a slow enable or
        # disable, cannot hold the answer past the budget: a lock not had by then answers "timeout" before the /Run,
        # skips the resend, and gives the final status without a fresh look)
        if not self._acquire_by(end - HEALTH_BOUND_S):
            return Outcome(False, "start", error=TIMED_OUT)
        try:
            before = self._status(end)
            refused = self._start_refusal(before)
            if refused is not None:
                return refused
            waiting = self._task_running()
        finally:
            self._lock.release()
        held = False  # the old instance still read Running at the bound
        if waiting:
            deadline = self.monotonic() + TASK_IDLE_WAIT_S
            while True:
                if not self._fits(end - 2 * HEALTH_BOUND_S - TASK_POLL_S):  # (room left after this check and its
                    # pause for the re-check, and after that for the final status)
                    held = True
                    break
                if self._collector()[0] == "running":  # the old instance was a collector coming up: no /Run needed
                    return Outcome(True, "start", note="already running", status=self._final_status(end, before))
                if self.monotonic() >= deadline:
                    held = True  # (bounded: the /Run goes anyway, and the answer wait below says what happened)
                    break
                self.sleep(TASK_POLL_S)
                if not self._task_running():
                    break
        if not self._acquire_by(end - HEALTH_BOUND_S):
            return Outcome(False, "start", error=TIMED_OUT, status=before)  # (no /Run sent)
        try:
            if waiting:  # the switch may have changed during the wait: the same checks again before the /Run
                before = self._status(end - HEALTH_BOUND_S)
                refused = self._start_refusal(before)
                if refused is not None:
                    return refused
            try:
                result = self._run(["/Run", "/TN", self.name])
            except RunnerError as error:
                return Outcome(False, "start", error=error.label, status=before)
            if result.code != 0:
                return Outcome(False, "start", error=classify(result), status=before)
        finally:
            self._lock.release()
        note = "started"
        if wait:
            deadline = self.monotonic() + START_WAIT_S
            while True:
                if not self._fits(end - HEALTH_BOUND_S):
                    note = "start requested"  # (no time left for another check: the final status keeps its room)
                    break
                if self._collector()[0] == "running":
                    break
                if self.monotonic() >= deadline:
                    note = "start requested"
                    break
                if held and not self._task_running():  # the ignored /Run's instance is gone now: once more
                    held = False
                    refused = self._resend(end)
                    if refused is not None:
                        return refused  # turned off (or gone stale) during the wait: no second /Run
                self.sleep(0.25)
        return Outcome(True, "start", changed=True, note=note, status=self._final_status(end, before))

    def _resend(self, end: float) -> Outcome | None:
        """The second /Run after an ignored first one (5.2 SF3), after the switch's checks again (5.2 FX2, D9 E-L3). An
        Outcome when the switch was turned off (or went stale) meanwhile: start now answers that. None otherwise, sent or
        not: a scheduler error in the re-check, or a lock still busy at the budget (FX2 review), skips the resend, and
        the answer wait goes on, as a failed resend always did."""
        if not self._acquire_by(end - HEALTH_BOUND_S):
            return None
        try:
            again = self._status(end - HEALTH_BOUND_S)
            refused = self._start_refusal(again)
            if refused is not None and refused.error in ("autostart off", "autostart stale"):
                return refused
            if refused is None:
                try:
                    self._run(["/Run", "/TN", self.name])
                except RunnerError:  # a failed resend changes nothing
                    pass
            return None
        finally:
            self._lock.release()

    def _acquire_by(self, deadline: float) -> bool:
        """The lock, waiting no later than `deadline` (start now's clock); False when it was not had by then (FX2 review)."""
        left = deadline - self.monotonic()
        return self._lock.acquire(timeout=left) if left > 0 else self._lock.acquire(blocking=False)

    def _final_status(self, end: float, before: Status) -> Status:
        """status() with start now's budget (5.2 FX2, D9 E-L1). The lock is waited for at most LOCK_GRACE_S past the
        budget (FX2 review); not had by then, the answer is the earlier look with the collector "unverified"."""
        if not self._acquire_by(end + LOCK_GRACE_S):
            return replace(before, collector="unverified", pid=None)
        try:
            return self._status(end)
        finally:
            self._lock.release()

    @staticmethod
    def _start_refusal(status: Status) -> Outcome | None:
        """Why start now does nothing (an Outcome), or None: the task is registered, logon-current, no collector runs."""
        if status.error is not None:
            return Outcome(False, "start", error=status.error, status=status)
        if not status.registered:
            return Outcome(False, "start", error="autostart off", status=status)
        if not status.logon_current:  # C2b: the logon task alone (it is the one run here; the restart task isn't)
            return Outcome(False, "start", error="autostart stale", status=status)
        if status.collector == "running":
            return Outcome(True, "start", note="already running", status=status)
        return None

    def run_restart_task(self) -> int:
        """C2b: ``schtasks /Run /TN <this checkout's restart task>`` (the collector's restart job, after it wrote the
        request file): its exit code. RunnerError when it could not run at all (the real runner refuses under tests).
        Only this checkout's own restart task name is ever run; nothing in the call comes from a request."""
        with self._lock:
            return self._run(["/Run", "/TN", self.restart_name]).code


# --- a test double --------------------------------------------------------------------------------------------------------------
class MemoryScheduler:
    """An in-memory stand-in for schtasks.exe (tests and the demo server; it never touches the system). It answers the five
    calls Autostart makes, in schtasks' own shapes: /Query /FO CSV /NH, /Query /TN <name> /XML, /Create /TN <name> /XML
    <file> /F, /Delete /TN <name> /F, /Run /TN <name>. `fail` maps a verb ("/Create", "/Delete", "/Run", "/Query",
    "/List") to a RunResult or an exception to give instead; `encoding` is how task XML comes back on the pipe."""

    NOT_FOUND = RunResult(1, b"", b"ERROR: The system cannot find the file specified.\r\n")
    DENIED = RunResult(1, b"", b"ERROR: Access is denied.\r\n")

    def __init__(self, tasks: dict | None = None, *, encoding: str = "utf-16", on_run=None, trigger_user=None):
        self.tasks: dict[str, str] = dict(tasks or {})  # name -> task XML
        self.running: set[str] = set()  # C2b: tasks whose instance runs (the Status column of a CSV listing or query)
        self.fail: dict = {}
        self.calls: list[list[str]] = []
        self.encoding = encoding
        self.on_run = on_run  # called with the name on /Run (the demo marks its collector running)
        # what /Create stores as the logon trigger's user ("HOST\\user"), as Windows may keep a name for the SID given
        self.trigger_user = trigger_user

    def _row(self, name: str) -> str:
        return f'"\\{name}","N/A","{"Running" if name in self.running else "Ready"}"'

    def _store_trigger_user(self, text: str) -> str:
        if self.trigger_user is None or "<LogonTrigger>" not in text:  # (C2b: the restart task has no trigger)
            return text
        start = text.find("<UserId>", text.find("<LogonTrigger>"))
        end = text.find("</UserId>", start)
        return text[:start] + f"<UserId>{self.trigger_user}" + text[end:]

    def __call__(self, args: list[str], timeout: float) -> RunResult:
        self.calls.append(list(args))
        verb = "/List" if args[:2] == ["/Query", "/FO"] else args[0]
        failure = self.fail.get(verb)
        if isinstance(failure, BaseException) or (isinstance(failure, type) and issubclass(failure, BaseException)):
            raise failure
        if failure is not None:
            return failure
        if verb == "/List":
            rows = [self._row(name) for name in sorted(self.tasks)]
            rows += ['"\\Microsoft\\Windows\\Example\\Task","N/A","Ready"']
            return RunResult(0, ("\r\n".join(rows) + "\r\n").encode("utf-8"))
        name = args[args.index("/TN") + 1]
        if verb == "/Query":
            if name not in self.tasks:
                return self.NOT_FOUND
            if "/FO" in args:  # C2b: one task's CSV row (the restart helper's status poll)
                return RunResult(0, (self._row(name) + "\r\n").encode("utf-8"))
            return RunResult(0, self.tasks[name].encode(self.encoding))
        if verb == "/Create":
            text = Path(args[args.index("/XML") + 1]).read_text(encoding="utf-16")
            if name in self.tasks and "/F" not in args:
                return RunResult(1, b"", b"ERROR: Cannot create a file when that file already exists.\r\n")
            self.tasks[name] = self._store_trigger_user(text)
            return RunResult(0, b"SUCCESS: The scheduled task has successfully been created.\r\n")
        if verb == "/Delete":
            if name not in self.tasks:
                return self.NOT_FOUND
            del self.tasks[name]
            return RunResult(0, b"SUCCESS: The scheduled task was successfully deleted.\r\n")
        if verb == "/Run":
            if name not in self.tasks:
                return self.NOT_FOUND
            if self.on_run is not None:
                self.on_run(name)
            return RunResult(0, b"SUCCESS: Attempted to run the scheduled task.\r\n")
        return RunResult(1, b"", b"ERROR: Invalid argument/option.\r\n")
