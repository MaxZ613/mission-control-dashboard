"""No test child outlives the pytest process that started it (tests/children.py), however that process ends.

Regression for 2026-11-15: 19 venv-launcher/server pairs from test_main_process.py were found still running (and
listening on ports) days after their pytest runs were killed (pytest-timeout's os._exit, mutation_check's timeout).
The process tests below play pytest's part with a small "parent" script that starts a child the way the suite does,
then kill that parent hard (TerminateProcess: no finally, no fixture teardown) and require the whole family to die.
"""

import ast
import os
import socket
import subprocess
import sys

import children
import psutil
import pytest
from helpers import ROOT, wait_until

pytestmark = pytest.mark.skipif(os.name != "nt", reason="the job object is the Windows backstop; POSIX spawn is plain Popen")

TESTS = ROOT / "tests"

# A child that holds a port, like the leaked servers did: prints its own PID and port, then waits.
LISTENER = ("import os, socket, time; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); "
            "print(os.getpid(), s.getsockname()[1], flush=True); time.sleep(120)")

# Stands in for pytest: starts LISTENER through children.spawn (a venv launcher plus its real interpreter), reports
# every PID and whether each is in its job, then waits to be killed.
PARENT = """
import os, subprocess, sys, time
sys.path.insert(0, {tests!r})
import children, psutil
listener = children.spawn([sys.executable, "-c", {listener!r}], stdout=subprocess.PIPE, text=True)
real_pid, port = listener.stdout.readline().split()
family = [listener.pid] + [p.pid for p in psutil.Process(listener.pid).children(recursive=True)]
job = children.session_job()
print(os.getpid(), port, *("%d:%d" % (pid, job.contains(pid)) for pid in family), flush=True)
time.sleep(120)
"""


def listening(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
        return True
    except OSError:
        return False


@pytest.mark.parametrize("victim", ["interpreter", "launcher"])
def test_killing_the_pytest_side_parent_hard_kills_every_child_it_started_and_frees_their_port(tmp_path, victim):
    # "interpreter": pytest's own process dies (pytest-timeout's os._exit, a crash, Task Manager).
    # "launcher": only the venv python.exe that started pytest is killed (what subprocess.run(timeout=...) does in
    # tools/mutation_check.py); its job takes the interpreter down with it, and the interpreter's job does the rest.
    script = tmp_path / "parent.py"
    script.write_text(PARENT.format(tests=str(TESTS), listener=LISTENER), encoding="utf-8")
    parent = children.spawn([sys.executable, str(script)], stdout=subprocess.PIPE, text=True)
    watched = []
    try:
        interpreter, port, *members = parent.stdout.readline().split()
        family = {int(pid): flag == "1" for pid, flag in (member.split(":") for member in members)}
        assert len(family) >= 2, family  # the child's venv launcher AND the real interpreter it started
        assert all(family.values()), f"not every member of the child's family is in the parent's job: {family}"
        watched += [psutil.Process(pid) for pid in (int(interpreter), *family)]  # (is_running() is PID-reuse safe)
        assert all(p.is_running() for p in watched) and listening(int(port))

        (psutil.Process(int(interpreter)) if victim == "interpreter" else parent).kill()  # TerminateProcess

        assert wait_until(lambda: not any(p.is_running() for p in watched), timeout=10), \
            [p.pid for p in watched if p.is_running()]
        assert not listening(int(port))
    finally:
        children._kill_family(parent)
        for member in watched:  # if the backstop failed, this test must not leak what it is testing for
            if member.is_running():
                member.kill()
        parent.stdout.close()


@pytest.mark.machine_dependent("the spare PC's run is outside the ssh job, so a process-tree kill does not end the tree the way it does here (a worker can crash)")
def test_a_child_joins_the_job_before_it_runs_so_what_it_starts_is_in_the_job_too(monkeypatch):
    # Joining AFTER it started would race: the venv launcher could start the real interpreter outside the job first.
    # So the child must still be suspended (every thread stopped) at the moment it is assigned.
    states = []
    assign = children.Job.assign
    monkeypatch.setattr(children.Job, "assign", lambda self, proc: (states.append(psutil.Process(proc.pid).status()), assign(self, proc)))
    code = ("import subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "print(c.pid, flush=True); time.sleep(60)")
    proc = children.spawn([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        started = int(proc.stdout.readline())  # a plain Popen inside the child, nothing special
        family = [proc.pid] + [p.pid for p in psutil.Process(proc.pid).children(recursive=True)]
        assert started in family and len(family) >= 3  # launcher -> interpreter -> its own launcher (-> interpreter)
        assert states == [psutil.STATUS_STOPPED]
        job = children.session_job()
        assert [pid for pid in family if not job.contains(pid)] == []
        assert not job.contains(os.getpid())  # the job holds the children only, never pytest itself
    finally:
        children._kill_family(proc)
        proc.stdout.close()


def test_a_child_that_cannot_join_the_job_is_killed_before_it_ran_and_the_error_is_raised(monkeypatch, tmp_path):
    seen = []

    def refuse(self, proc):
        seen.append(proc)
        raise OSError("access denied (test)")

    monkeypatch.setattr(children.Job, "assign", refuse)
    marker = tmp_path / "ran.txt"
    with pytest.raises(OSError, match="access denied"):
        children.spawn([sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"], stdout=subprocess.PIPE)
    (proc,) = seen
    try:
        assert proc.returncode is not None  # killed and reaped before spawn raised
        assert proc.stdout.closed
        assert not marker.exists()  # it never ran a line: it was killed while still suspended
    finally:
        if proc.poll() is None:  # (this child is in no job: if spawn failed to kill it, this test must)
            proc.kill()
            proc.wait(timeout=10)


def test_run_matches_subprocess_run_and_a_timeout_kills_the_whole_family(tmp_path):
    done = children.run([sys.executable, "-c", "import sys; data = sys.stdin.read(); print(data.upper()); sys.exit(3)"],
                        input="hi", capture_output=True, text=True)
    assert (done.returncode, done.stdout.strip(), done.stderr) == (3, "HI", "")
    with pytest.raises(subprocess.CalledProcessError):
        children.run([sys.executable, "-c", "raise SystemExit(4)"], check=True)

    pids = tmp_path / "pids.txt"
    code = ("import os, subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            f"open({str(pids)!r}, 'w').write(str(c.pid)); time.sleep(60)")
    with pytest.raises(subprocess.TimeoutExpired):
        children.run([sys.executable, "-c", code], timeout=5)
    assert pids.exists(), "the child never started its own child (raise the timeout?)"
    grandchild = int(pids.read_text())
    assert wait_until(lambda: not psutil.pid_exists(grandchild), timeout=10)  # killed at the timeout, not at pytest's end


STARTERS = {("subprocess", name) for name in ("Popen", "run", "call", "check_call", "check_output", "getoutput", "getstatusoutput")}
STARTERS |= {("os", name) for name in ("system", "popen", "startfile", "spawnl", "spawnv", "spawnve", "spawnlp", "execv")}
STARTERS |= {("asyncio", "create_subprocess_exec"), ("asyncio", "create_subprocess_shell")}


def test_every_test_starts_its_children_through_children_py():
    """A child started any other way is in no job and can leak again. (Code inside strings, run by a child that is
    itself in the job, is fine: its own children are in the job too.)"""
    offenders = []
    for path in sorted(TESTS.glob("*.py")):
        if path.name == "children.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) \
                    and (node.func.value.id, node.func.attr) in STARTERS:
                offenders.append(f"{path.name}:{node.lineno} {node.func.value.id}.{node.func.attr}")
            if isinstance(node, ast.ImportFrom) and node.module in {"subprocess", "multiprocessing"}:
                offenders.append(f"{path.name}:{node.lineno} from {node.module} import ...")
            if isinstance(node, ast.Import) and any(alias.name == "multiprocessing" for alias in node.names):
                offenders.append(f"{path.name}:{node.lineno} import multiprocessing")
    assert offenders == [], "use children.spawn / children.run instead: " + ", ".join(offenders)
