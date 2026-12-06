"""Every child process a test starts goes through `spawn`, so no child can outlive the pytest process that started it.

Why this exists: a test's `finally` / fixture teardown (`kill_tree`) only runs when pytest itself gets to run it. It
does not when pytest dies first: pytest-timeout's thread method ends the whole run with os._exit, and
tools/mutation_check.py's subprocess.run(timeout=...) kills a hung pytest outright. Those children then lived on for
days (found 2026-11-15: 19 launcher/server pairs from test_main_process.py, each still listening on a port).

The venv's python.exe is a launcher that runs the real interpreter in a kill-on-close job of its own, but that job
lets children break away silently, so a test's child is in no job at all and nothing ties it to pytest.

The fix, on Windows (the same design as the Tauri sidecar, frontend/src-tauri/src/job.rs): one job object per pytest
process with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE. Each child starts SUSPENDED, joins the job, and only then runs, so
everything it starts (the venv launcher's real interpreter, a server's workers) is created inside the job. The job's
only handle lives in this process and is never closed by hand: when pytest exits for any reason, the OS closes the
handle and kills whatever is still in the job. `kill_tree` stays the per-test cleanup; the job is the backstop.

On POSIX `spawn` is plain Popen (the suite runs on Windows; nothing here is needed for its correctness elsewhere).
"""

import os
import subprocess
import threading

IS_WINDOWS = os.name == "nt"
CREATE_SUSPENDED = 0x00000004
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9  # JobObjectExtendedLimitInformation


class Job:
    """A Windows job object that kills every process in it when its last handle closes (when this process ends)."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes as w

        class BasicLimits(ctypes.Structure):  # JOBOBJECT_BASIC_LIMIT_INFORMATION
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", w.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", w.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", w.DWORD), ("SchedulingClass", w.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in ("ReadOps", "WriteOps", "OtherOps", "ReadBytes", "WriteBytes", "OtherBytes")]

        class ExtendedLimits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
            _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = w.HANDLE
        kernel32.CreateJobObjectW.argtypes = [w.LPVOID, w.LPCWSTR]
        kernel32.SetInformationJobObject.restype = w.BOOL
        kernel32.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD]
        kernel32.AssignProcessToJobObject.restype = w.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        kernel32.IsProcessInJob.restype = w.BOOL
        kernel32.IsProcessInJob.argtypes = [w.HANDLE, w.HANDLE, ctypes.POINTER(w.BOOL)]
        kernel32.OpenProcess.restype = w.HANDLE
        kernel32.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        kernel32.CloseHandle.argtypes = [w.HANDLE]
        self._ctypes, self._w, self._kernel32 = ctypes, w, kernel32

        handle = kernel32.CreateJobObjectW(None, None)  # not inheritable: no child ever holds the job open
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                                                ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            kernel32.CloseHandle(handle)
            raise error
        self.handle = handle

    def assign(self, proc):
        """Put a (suspended) Popen child in the job; from then on everything it starts is in the job too."""
        if not self._kernel32.AssignProcessToJobObject(self.handle, int(proc._handle)):
            raise self._ctypes.WinError(self._ctypes.get_last_error())

    def contains(self, pid):
        """Whether the process with this PID is in the job (False if it is gone)."""
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        process = self._kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not process:
            return False
        try:
            inside = self._w.BOOL()
            if not self._kernel32.IsProcessInJob(process, self.handle, self._ctypes.byref(inside)):
                raise self._ctypes.WinError(self._ctypes.get_last_error())
            return bool(inside.value)
        finally:
            self._kernel32.CloseHandle(process)


_job = None
_job_lock = threading.Lock()


def session_job():
    """This process's one job (created on first use, kept until the process ends; never closed by hand)."""
    global _job
    with _job_lock:
        if _job is None:
            _job = Job()
        return _job


# --- 5.3 E4: coverage of the children, for tools/mutation_check.py's test map ------------------------------------------
# The map's first pass sets ENV_COV_CHILDREN to a coverage config file in its copy. A Python child then measures itself
# into that copy (the coverage package's own subprocess start: the venv's a1_coverage.pth starts coverage in any Python
# process that has COVERAGE_PROCESS_START), under the context of the test that started it, so the code only a child
# runs (a script's main(), a collector the test starts) maps to its real tests. The variable is read by this process
# only; the child gets COVERAGE_PROCESS_START and the context instead (its own children inherit them, so a launcher's
# server is measured too). A pytest child is left alone: it is a test run of its own, with its own coverage settings.
# Without the variable (every normal test run) nothing changes. A child that is killed saves nothing (coverage writes
# its data when the process ends normally): its lines keep the fallback of the files that name the module.
ENV_COV_CHILDREN = "MC_COV_CHILDREN"
COV_ENV_DROP = ("COVERAGE_FILE", "COVERAGE_RCFILE", "COVERAGE_PROCESS_CONFIG")  # the first pass's own settings
ENV_COV_CONTEXT = "MC_COV_CONTEXT"  # the config's `context = ${MC_COV_CONTEXT}`: "<test id>|<phase>", as pytest-cov writes


def coverage_env(args, env):
    """The environment for a child (None: inherit this process's), with the coverage start added when this process
    builds the test map and the child is a Python process that is not pytest. Returns `env` unchanged otherwise."""
    config = os.environ.get(ENV_COV_CHILDREN)
    if not config:
        return env
    argv = [str(a) for a in ([args] if isinstance(args, (str, bytes, os.PathLike)) else args)]
    program = os.path.basename(argv[0]).lower() if argv else ""
    if not program.startswith(("python", "py.exe", "pythonw")):
        return env
    for before, arg in zip(argv[1:], argv[2:]):  # `python [-X utf8 ...] -m pytest` or `python .../pytest...`
        if (before == "-m" and arg.split(".")[0] == "pytest") or os.path.basename(arg).lower().startswith("pytest"):
            return env
    if len(argv) > 1 and os.path.basename(argv[1]).lower().startswith("pytest"):
        return env
    current = os.environ.get("PYTEST_CURRENT_TEST", "")  # "tests/test_x.py::test_a (call)"
    node, _, phase = current.rpartition(" (")
    context = f"{node}|{phase.rstrip(')')}" if node else ""
    child = dict(os.environ if env is None else env)
    child.pop(ENV_COV_CHILDREN, None)
    for name in COV_ENV_DROP:  # review 1: the first pass's COVERAGE_FILE would beat the config's data_file, so the
        child.pop(name, None)  # child's data landed in the copy and pytest-cov's combine stopped the run (exit 3)
    child["COVERAGE_PROCESS_START"] = config
    child[ENV_COV_CONTEXT] = context
    return child


def spawn(args, **kwargs):
    """subprocess.Popen for test children: same arguments and result, but the child (and all it starts) dies with
    this process. Fails closed: if the child cannot be put in the job, it is killed before it ever ran and the error
    is raised, so a test never runs with a child that could leak."""
    if os.environ.get(ENV_COV_CHILDREN):
        env = coverage_env(args, kwargs.get("env"))
        if env is not kwargs.get("env"):
            kwargs["env"] = env
    if not IS_WINDOWS:
        return subprocess.Popen(args, **kwargs)
    import psutil

    job = session_job()
    flags = kwargs.pop("creationflags", 0)
    proc = subprocess.Popen(args, creationflags=flags | CREATE_SUSPENDED, **kwargs)
    try:
        job.assign(proc)
        psutil.Process(proc.pid).resume()  # NtResumeProcess: its first thread starts only now, inside the job
    except BaseException:
        proc.kill()  # still suspended: it has started nothing
        proc.wait(timeout=10)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        raise
    return proc


def run(args, *, input=None, timeout=None, check=False, capture_output=False, **kwargs):
    """subprocess.run on top of `spawn` (same arguments and CompletedProcess). On a timeout the child AND everything
    it started are killed before TimeoutExpired is raised (subprocess.run would kill only the venv launcher)."""
    if capture_output:
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    with spawn(args, **kwargs) as proc:
        try:
            out, err = proc.communicate(input, timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_family(proc)
            proc.communicate()
            raise
        except BaseException:
            _kill_family(proc)
            raise
    result = subprocess.CompletedProcess(args, proc.returncode, out, err)
    if check:
        result.check_returncode()
    return result


def _kill_family(proc):
    import psutil

    try:
        family = psutil.Process(proc.pid).children(recursive=True)
    except psutil.Error:
        family = []
    for member in family:
        try:
            member.kill()
        except psutil.Error:
            pass
    proc.kill()
    proc.wait()
