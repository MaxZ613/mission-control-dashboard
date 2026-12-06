"""Stage 4 B7: the Windows process layer of the launcher (ctypes, stdlib only). Named Job Objects, a suspended start, the
pid's creation time, and the autostart-job breakaway check.

Why each piece (docs/briefs/s4-b7-launcher.md, Build step 1):
  * a launched run's whole process tree (its Bash children too) lives in a NAMED Job Object,
    `Local\\MissionControl-launch-<launch_id>`, so Stop and the limits end the tree with one TerminateJobObject, and the job
    can be reopened by name (OpenJobObjectW) after the collector restarts (a B8b script run's job is never adopted, so it
    is anonymous: b9b B3);
  * the process starts SUSPENDED, is put in the job, and only then resumed (NtResumeProcess), so nothing it starts can
    escape the job in the moment before the assignment;
  * a pid is acted on only while its creation time is the one recorded at the start (never by image name, never a pid
    that may have been reused), and a reopened job is trusted only when that process is really in it (IsProcessInJob):
    a job by the same name made by someone else is not ours;
  * the collector may itself run in a job (the A7 logon task, a console host): `breakaway()` reads that job's limit flags
    and says whether a launched tree must ask to break away from it (CREATE_BREAKAWAY_FROM_JOB) or already does (silent
    breakaway), so ending or repairing the task does not end the launched runs. When the job allows neither, the run still
    starts, nested in it, and the health answer says so.

The job is created WITHOUT kill-on-close: launched runs keep running when the collector exits (user answer U5). Nothing
here logs a value; errors carry a fixed text. Tests drive this layer only with python child processes they start
themselves; the launcher tests inject a fake (launcher.FakeJobs)."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass

JOB_PREFIX = "Local\\MissionControl-launch-"
CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000
LIMIT_BREAKAWAY_OK = 0x00000800
LIMIT_SILENT_BREAKAWAY_OK = 0x00001000
LIMIT_KILL_ON_JOB_CLOSE = 0x00002000  # B8b: a script's job ends its tree when its last handle closes (a collector crash)
ERROR_ALREADY_EXISTS = 183


class JobError(Exception):
    """A job or process call failed. The message is a fixed text."""


@dataclass(frozen=True)
class Breakaway:
    in_job: bool
    flag: int  # the creation flag a launched process needs (CREATE_BREAKAWAY_FROM_JOB or 0)
    state: str  # "not in a job" | "silent" | "allowed" | "not allowed"


def job_name(launch_id: str) -> str:
    return JOB_PREFIX + launch_id


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _k = ctypes.WinDLL("kernel32", use_last_error=True)
    _nt = ctypes.WinDLL("ntdll")
    _JOB_ALL = 0x1F001F
    _PROCESS_QUERY_LIMITED = 0x1000
    _SYNCHRONIZE = 0x00100000
    _WAIT_TIMEOUT = 0x102

    _k.CreateJobObjectW.restype = wintypes.HANDLE
    _k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _k.OpenJobObjectW.restype = wintypes.HANDLE
    _k.OpenJobObjectW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _k.AssignProcessToJobObject.restype = wintypes.BOOL
    _k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k.TerminateJobObject.restype = wintypes.BOOL
    _k.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _k.IsProcessInJob.restype = wintypes.BOOL
    _k.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    _k.SetInformationJobObject.restype = wintypes.BOOL
    _k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k.QueryInformationJobObject.restype = wintypes.BOOL
    _k.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD)]
    _k.CloseHandle.argtypes = [wintypes.HANDLE]
    _k.GetCurrentProcess.restype = wintypes.HANDLE
    _k.OpenProcess.restype = wintypes.HANDLE
    _k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k.GetProcessTimes.restype = wintypes.BOOL
    _k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _k.WaitForSingleObject.restype = wintypes.DWORD
    _k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _nt.NtResumeProcess.restype = ctypes.c_long
    _nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _nt.NtQueryInformationProcess.restype = ctypes.c_long
    _nt.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                              ctypes.POINTER(wintypes.ULONG)]

    class _ProcessBasic(ctypes.Structure):  # PROCESS_BASIC_INFORMATION (ProcessBasicInformation = 0)
        _fields_ = [("ExitStatus", ctypes.c_long), ("PebBaseAddress", ctypes.c_void_p),
                    ("AffinityMask", ctypes.c_size_t), ("BasePriority", ctypes.c_long),
                    ("UniqueProcessId", ctypes.c_size_t), ("InheritedFromUniqueProcessId", ctypes.c_size_t)]

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Io(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in ("r", "w", "o", "rt", "wt", "ot")]

    class _Extended(ctypes.Structure):
        _fields_ = [("Basic", _Basic), ("Io", _Io), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    def _created(handle) -> int | None:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not _k.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime


class WindowsJobs:
    """The real layer. Every handle it returns is an int; close() what you no longer need. The job handles the launcher
    keeps are closed when it stops (the jobs live on while their processes run)."""

    def breakaway(self) -> Breakaway:
        inside = wintypes.BOOL()
        if not _k.IsProcessInJob(_k.GetCurrentProcess(), None, ctypes.byref(inside)) or not inside:
            return Breakaway(False, 0, "not in a job")
        info = _Extended()
        if not _k.QueryInformationJobObject(None, 9, ctypes.byref(info), ctypes.sizeof(info), None):
            return Breakaway(True, 0, "not allowed")  # unreadable: assume the strictest case (said in health)
        flags = info.Basic.LimitFlags
        if flags & LIMIT_SILENT_BREAKAWAY_OK:
            return Breakaway(True, 0, "silent")
        if flags & LIMIT_BREAKAWAY_OK:
            return Breakaway(True, CREATE_BREAKAWAY_FROM_JOB, "allowed")
        return Breakaway(True, 0, "not allowed")

    def create(self, name: str, *, named: bool = True) -> int:
        """A new named job. One that already exists (someone made it first) is refused: it would not be ours.
        `named=False` (b9b B3, a script's job: never adopted, so never reopened) makes it anonymous: the code under test
        can not open it by name (same user: it would get every access right) to allow breakaway and leave it."""
        handle = _k.CreateJobObjectW(None, name if named else None)
        error = ctypes.get_last_error()
        if not handle:
            raise JobError("the job could not be created")
        if error == ERROR_ALREADY_EXISTS:
            _k.CloseHandle(handle)
            raise JobError("a job by that name already exists")
        return int(handle)

    def kill_on_close(self, job: int) -> None:
        """B8b: the job's processes end when its last handle closes (a script run lives only as long as its collector).
        Only this flag is set: no breakaway is allowed from the job."""
        info = _Extended()
        info.Basic.LimitFlags = LIMIT_KILL_ON_JOB_CLOSE
        if not _k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
            raise JobError("the job's kill-on-close limit could not be set")

    def open(self, name: str) -> int | None:
        handle = _k.OpenJobObjectW(_JOB_ALL, False, name)
        return int(handle) if handle else None

    def spawn(self, argv: list[str], *, cwd: str, env: dict, stdout, job: int, flags: int,
              before_resume=None) -> "Spawned":
        """Start `argv` (no shell) suspended, put it in `job`, resume it. stdin is a pipe the caller writes and closes;
        stdout goes to the open file `stdout`; stderr to the null device. Returns the process, its pid and creation time.
        `before_resume(pid, created)` (display fix round, second review L1) runs while the process is still suspended."""
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=stdout,
                                   stderr=subprocess.DEVNULL, shell=False, close_fds=True,
                                   creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | flags)
        handle = int(process._handle)
        try:
            if not _k.AssignProcessToJobObject(job, handle):
                raise JobError("the process could not be put in its job")
            created = _created(handle)
            if created is None:
                raise JobError("the process's creation time could not be read")
            if before_resume is not None:
                before_resume(process.pid, created)
            if _nt.NtResumeProcess(handle) < 0:
                raise JobError("the process could not be resumed")
        except BaseException:
            process.kill()  # still suspended and maybe outside the job: end the one process we started (by its handle)
            raise
        return Spawned(process, process.pid, created)

    def created(self, pid: int) -> int | None:
        """The creation time of `pid` while it runs, else None (gone, exited, or not ours to open)."""
        handle = _k.OpenProcess(_PROCESS_QUERY_LIMITED | _SYNCHRONIZE, False, pid)
        if not handle:
            return None
        try:
            if _k.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT:
                return None
            return _created(handle)
        finally:
            _k.CloseHandle(handle)

    def parent_of(self, pid: int) -> int | None:
        """The pid of the process that created `pid` (as Windows recorded it then: that pid may since have ended and been
        reused, so a caller compares creation times), or None (gone, or not ours to open)."""
        handle = _k.OpenProcess(_PROCESS_QUERY_LIMITED, False, pid)
        if not handle:
            return None
        try:
            info, size = _ProcessBasic(), wintypes.ULONG()
            if _nt.NtQueryInformationProcess(handle, 0, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(size)) < 0:
                return None
            parent = int(info.InheritedFromUniqueProcessId)
            return parent if 0 < parent < 2 ** 32 else None
        finally:
            _k.CloseHandle(handle)

    def in_job(self, pid: int, created: int, job: int) -> bool:
        """True only when the process `pid`, created at `created`, runs and is in `job`."""
        handle = _k.OpenProcess(_PROCESS_QUERY_LIMITED | _SYNCHRONIZE, False, pid)
        if not handle:
            return False
        try:
            if _k.WaitForSingleObject(handle, 0) != _WAIT_TIMEOUT or _created(handle) != created:
                return False
            result = wintypes.BOOL()
            return bool(_k.IsProcessInJob(handle, job, ctypes.byref(result))) and bool(result)
        finally:
            _k.CloseHandle(handle)

    def terminate(self, job: int) -> bool:
        return bool(_k.TerminateJobObject(job, 1))

    def close(self, handle: int | None) -> None:
        if handle:
            _k.CloseHandle(handle)


@dataclass
class Spawned:
    process: object  # a subprocess.Popen (or the fake's stand-in): stdin, poll()
    pid: int
    created: int


def real_jobs() -> WindowsJobs:
    if sys.platform != "win32":  # pragma: no cover - the project runs on Windows
        raise JobError("launching needs Windows")
    return WindowsJobs()


def clean_env(env: dict | None = None) -> dict:
    """The environment a launched run gets: the user's, without the dashboard's own variables (MC_*), so nothing of the
    collector's configuration reaches an agent. The app secret is never in the environment anyway (channel doc 3.5)."""
    source = os.environ if env is None else env
    return {k: v for k, v in source.items() if not k.upper().startswith("MC_")}
