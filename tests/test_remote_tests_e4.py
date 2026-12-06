"""5.3 E4 item 5: `remote_tests.py stop --run NAME` ends the run going on the spare PC (tools/remote_tests.py).

The run's worker starts each command in a job object of its own and ends the job when a stop request names its run. Here
the worker's run_logged runs a real process tree (a Python parent with a sleeping child) and the stop ends both; the agent
and command-line sides run against a state folder, as the spare PC's would be."""

import json
import os
import sys
import time
from pathlib import Path

import children
import psutil
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import remote_tests as rt  # noqa: E402

pytestmark = pytest.mark.timeout(120)

TREE = r"""
import subprocess, sys, time
kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
print("KID", kid.pid, flush=True)
time.sleep(300)
"""


def gone(pid, within=10.0):
    """Whether the process has ended, allowing `within` seconds: TerminateJobObject returns before every process in
    the job has exited (E4 fix 1: the stage-end suite caught the grandchild still alive at once)."""
    deadline = time.monotonic() + within
    while not ended(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    return ended(pid)


def ended(pid):
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def kid_pid(log_path):
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("KID "):
            return int(line.split()[1])
    return None


@pytest.mark.skipif(os.name != "nt", reason="the job object is Windows-only; elsewhere the process group is killed")
def test_a_stop_request_ends_the_runs_whole_process_tree(tmp_path):
    log_path, asked = tmp_path / "run.log", {"stop": False}
    started = time.monotonic()
    with open(log_path, "w", encoding="utf-8") as log:
        import threading

        def ask_when_the_child_runs():
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline and kid_pid(log_path) is None:
                time.sleep(0.1)
            asked["kid"] = kid_pid(log_path)
            asked["stop"] = True

        threading.Thread(target=ask_when_the_child_runs, daemon=True).start()
        code, timed_out = rt.run_logged([sys.executable, "-c", TREE], tmp_path, log, dict(os.environ),
                                        deadline=time.monotonic() + 90, stop=lambda: asked["stop"])
    assert (code, timed_out) == (None, False)
    assert time.monotonic() - started < 60
    kid = asked["kid"]
    assert kid is not None
    assert gone(kid)  # the grandchild too


@pytest.mark.skipif(os.name != "nt", reason="the job object is Windows-only")
def test_a_timeout_ends_the_whole_tree_through_the_job_not_taskkill(tmp_path, monkeypatch):
    monkeypatch.setattr(rt, "kill_tree", lambda pid: (_ for _ in ()).throw(AssertionError("taskkill used")))
    log_path = tmp_path / "run.log"
    with open(log_path, "w", encoding="utf-8") as log:
        code, timed_out = rt.run_logged([sys.executable, "-c", TREE], tmp_path, log, dict(os.environ),
                                        deadline=time.monotonic() + 6)
    assert (code, timed_out) == (None, True)
    kid = kid_pid(log_path)
    assert kid is not None and gone(kid)


def test_a_run_that_ends_by_itself_keeps_its_exit_code(tmp_path):
    with open(tmp_path / "run.log", "w", encoding="utf-8") as log:
        assert rt.run_logged([sys.executable, "-c", "import sys; sys.exit(3)"], tmp_path, log, dict(os.environ),
                             deadline=time.monotonic() + 60, stop=lambda: False) == (3, False)


# --- the agent's side ------------------------------------------------------------------------------------------------------

def running_state(tmp_path, token="tok", log="mutants-20261204-101500.log"):
    state = tmp_path / "state"
    state.mkdir()
    lock = rt.Lock(state, alive=lambda pid: True)
    assert lock.acquire({"token": token, "kind": "mutants", "pid": os.getpid(), "started": "2026-12-04 10:15:00"})
    rt.write_json(state / "run.json", {"token": token, "kind": "mutants", "log": log})
    return state


def test_stop_names_the_run_going_and_writes_the_request_with_its_token(tmp_path, monkeypatch):
    state = running_state(tmp_path)
    monkeypatch.setattr(rt, "pid_alive", lambda pid: True)
    answer = rt.agent_stop(state, {"run": "mutants-20261204-101500"}, sleep=lambda s: None, wait_s=0)
    assert answer == {"stopping": True, "run": "mutants-20261204-101500"}
    request = json.loads((state / rt.STOP_FILE).read_text())
    assert request["token"] == "tok" and request["run"] == "mutants-20261204-101500"
    assert rt.stop_requested(state, "tok") and not rt.stop_requested(state, "other")


def test_stop_accepts_the_name_with_its_log_ending_and_waits_for_the_end(tmp_path, monkeypatch):
    state = running_state(tmp_path)
    monkeypatch.setattr(rt, "pid_alive", lambda pid: True)
    ticks = iter(range(100))

    def worker_ends(_seconds):
        (state / "run.lock").unlink()  # the worker ended the job and released its lock

    answer = rt.agent_stop(state, {"run": "mutants-20261204-101500.log"}, sleep=worker_ends,
                           clock=lambda: float(next(ticks)), wait_s=30)
    assert answer == {"stopped": True, "run": "mutants-20261204-101500"}


@pytest.mark.parametrize("name", ["mutants-20261204-090000", "", "pytest-20261204-101500"])
def test_stop_never_stops_another_run_than_the_one_named(tmp_path, monkeypatch, name):
    state = running_state(tmp_path)
    monkeypatch.setattr(rt, "pid_alive", lambda pid: True)
    answer = rt.agent_stop(state, {"run": name}, sleep=lambda s: None, wait_s=0)
    assert answer["code"] == rt.EXIT_REMOTE_ERROR and "nothing was stopped" in answer["error"]
    assert not (state / rt.STOP_FILE).exists()


def test_stop_with_no_run_going_says_so(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    answer = rt.agent_stop(state, {"run": "mutants-20261204-101500"}, sleep=lambda s: None, wait_s=0)
    assert answer["code"] == rt.EXIT_REMOTE_ERROR and "no run is going" in answer["error"]


def test_the_worker_marks_a_stopped_run_and_clears_the_request(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    rt.write_json(state / "run.json", {"token": "tok", "kind": "pytest", "repo": str(repo), "started": "2026-12-04 10:15:00",
                                       "timeout_s": 60, "args": [], "cpus": 2, "plan": {}})
    seen = {}

    def runner(command, cwd, log, env, deadline, stop=None):
        rt.write_json(state / rt.STOP_FILE, {"token": "tok", "run": "x"})  # `stop` asked while it ran
        seen["stop"] = stop()
        log.write("== 1 passed in 1.0s ==\n")
        return None, False

    rt.agent_worker(state, runner=runner)
    result = json.loads((state / "result.json").read_text())
    assert seen["stop"] is True and result["outcome"] == "stopped" and result["exit"] is None
    assert rt.result_code(result) == rt.EXIT_STOPPED
    assert not (state / rt.STOP_FILE).exists()


def test_a_request_for_an_earlier_run_does_not_mark_this_one(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    rt.write_json(state / "run.json", {"token": "new", "kind": "pytest", "repo": str(tmp_path), "timeout_s": 60,
                                       "args": [], "cpus": 2, "plan": {}, "started": "2026-12-04 10:15:00"})
    rt.write_json(state / rt.STOP_FILE, {"token": "old", "run": "x"})
    rt.agent_worker(state, runner=lambda command, cwd, log, env, deadline, stop=None: (None, False))
    assert json.loads((state / "result.json").read_text())["outcome"] == "crashed"


# --- this side --------------------------------------------------------------------------------------------------------------

class FakeRemote:
    host = "spare-pc"

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def call(self, verb, request=None, timeout=0):
        self.calls.append((verb, request))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_the_command_line_sends_the_named_stop_and_reports_it(capsys):
    remote = FakeRemote({"stopped": True, "run": "mutants-20261204-101500"})
    assert rt.cmd_stop(remote, "mutants-20261204-101500") == rt.EXIT_STOPPED
    assert remote.calls == [("stop", {"run": "mutants-20261204-101500"})]
    assert "stopped on spare-pc: mutants-20261204-101500" in capsys.readouterr().out
    assert rt.cmd_stop(FakeRemote({"stopping": True, "run": "r"}), "r") == rt.EXIT_RUNNING


def test_stop_needs_a_run_name():
    with pytest.raises(SystemExit):
        rt.build_parser().parse_args(["stop"])
    assert rt.build_parser().parse_args(["stop", "--run", "x"]).run == "x"


def test_a_refused_stop_comes_back_as_the_agents_error(capsys, monkeypatch):
    monkeypatch.setattr(rt, "Remote", lambda *a, **k: FakeRemote(rt.ToolError(rt.EXIT_REMOTE_ERROR, "the run going "
                                                                              "there is a, not b: nothing was stopped")))
    assert rt.main(["stop", "--run", "b"]) == rt.EXIT_REMOTE_ERROR
    assert "nothing was stopped" in capsys.readouterr().out
