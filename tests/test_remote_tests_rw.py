"""5.2 RW: tools/remote_tests.py's detached start checks itself, and `watch` mirrors the spare PC's run into the one
progress contract (tools/run_progress.py), on the fake spare PC of tests/test_remote_tests_rt.py (no ssh).

Pinned here: a detached start whose run stops in an error within 90 s exits nonzero with its log tail; one whose run
died outright says so; a healthy start (the run still going) returns 0 after six looks 15 s apart, also through a
moment without an answer; a run that ended well within the check returns 0 without the log. The mirror writes a
`suite: "remote"` file while the run goes, removes it after a good end, keeps it (state "error") after a bad one until
`fetch` brings the result, and mirrors nothing for a run already over at its first look."""

from pathlib import Path

import pytest
import test_remote_tests_rt as trt
from test_remote_tests_rt import FakePC, local, ready_for_runs, synced  # noqa: F401 - local is a fixture

from tools import run_progress as rp

rt = trt.rt


class Sleeps:
    def __init__(self, then=None):
        self.calls, self.then = [], then

    def __call__(self, seconds):
        self.calls.append(seconds)
        if self.then:
            self.then(len(self.calls))


def started(local, tmp_path, monkeypatch, pc, going=True):
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    if going:
        pc.spawn = lambda st: 4242
        pc.alive = lambda pid: pid == 4242
        monkeypatch.setattr(rt, "pid_alive", lambda pid: pid == 4242)
    return remote


def end_run(remote, pc, monkeypatch):
    """The run there ends now: its process gone, its result written (pc's output and exit)."""
    pc.alive = lambda pid: False
    monkeypatch.setattr(rt, "pid_alive", lambda pid: False)
    rt.agent_worker(Path(remote.state), runner=pc.fake_logged)


# --- the self-checking start -----------------------------------------------------------------------------------------
def test_a_detached_start_whose_run_errors_within_90_s_exits_nonzero_with_the_log_tail(local, tmp_path, capsys,
                                                                                       monkeypatch):
    pc = FakePC(pytest_output="ImportError: cannot import name 'x'\n== 1 error in 0.5s ==\n", pytest_exit=2)
    remote = started(local, tmp_path, monkeypatch, pc)
    sleeps = Sleeps(lambda n: end_run(remote, pc, monkeypatch) if n == 2 else None)
    code = rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=sleeps)
    out = capsys.readouterr().out
    assert code != 0 and sleeps.calls == [15, 15]  # found at the second look, 30 s in
    assert "already stopped within 90 s" in out and "  | ImportError: cannot import name 'x'" in out


def test_a_detached_start_whose_run_died_says_so(local, tmp_path, capsys, monkeypatch):
    pc = FakePC()
    remote = started(local, tmp_path, monkeypatch, pc, going=False)
    pc.spawn = lambda st: 4242  # started, then gone at once without a result
    code = rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    out = capsys.readouterr().out
    assert code == rt.EXIT_REMOTE_ERROR and "CRASHED" in out and "died without a result" in out


def test_a_healthy_start_returns_0_after_90_s_of_looks(local, tmp_path, capsys, monkeypatch):
    pc = FakePC()
    remote = started(local, tmp_path, monkeypatch, pc)
    sleeps = Sleeps()
    assert rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=sleeps) == 0
    assert sleeps.calls == [15] * 6 and "after 90 s: the start looks healthy" in capsys.readouterr().out


def test_a_moment_without_an_answer_is_not_an_error(local, tmp_path, monkeypatch):
    pc = FakePC()
    remote = started(local, tmp_path, monkeypatch, pc)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    real = remote.call
    misses = []

    def flaky(verb, request=None, timeout=rt.CALL_TIMEOUT_S):
        if verb == "fetch" and len(misses) < 2:
            misses.append(1)
            raise rt.ToolError(rt.EXIT_UNREACHABLE, "host unreachable")
        return real(verb, request, timeout)
    monkeypatch.setattr(remote, "call", flaky)
    assert rt.self_check(remote, 0, sleep=Sleeps()) == 0 and len(misses) == 2


def test_a_run_that_ended_well_within_the_check_returns_0_without_the_log(local, tmp_path, capsys, monkeypatch):
    pc = FakePC()  # the fake worker runs at once: 3 passed
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    assert rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps()) == 0
    out = capsys.readouterr().out
    assert "PASSED" in out.upper() and "  | " not in out and "already stopped" not in out


# --- the mirror ------------------------------------------------------------------------------------------------------
def mirrored(main):
    return [b for _p, _m, b in rp.list_files(main / ".mc")]


@pytest.mark.parametrize("exit_code, kept", [(0, []), (1, ["error"])], ids=["good-end", "failures"])
def test_watch_mirrors_the_run_and_keeps_only_an_error(local, tmp_path, monkeypatch, exit_code, kept):
    pc = FakePC(pytest_output="== 3 passed in 1.0s ==\n" if exit_code == 0 else "== 1 failed in 1.0s ==\n",
                pytest_exit=exit_code)
    remote = started(local, tmp_path, monkeypatch, pc)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    main = tmp_path / "here"
    seen = []

    def look(n):
        seen.append([(b["suite"], b["host"], b["state"], b["pid"] > 0) for b in mirrored(main)])
        if n == 2:
            end_run(remote, pc, monkeypatch)
    code = rt.cmd_watch(remote, sleep=Sleeps(look), root=main)
    assert seen == [[("remote", "spare", "running", True)]] * 2
    assert code == exit_code and [b["state"] for b in mirrored(main)] == kept


def test_fetch_clears_a_kept_error_file(local, tmp_path, monkeypatch):
    pc = FakePC(pytest_output="== 1 failed in 1.0s ==\n", pytest_exit=1)
    remote = started(local, tmp_path, monkeypatch, pc)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    main = tmp_path / "here"
    rt.cmd_watch(remote, sleep=Sleeps(lambda n: end_run(remote, pc, monkeypatch)), root=main)
    assert [b["state"] for b in mirrored(main)] == ["error"]
    assert rt.cmd_fetch(remote, wait=False, tail=0, save=None, root=main) == 1
    assert mirrored(main) == []


def test_a_run_already_over_is_reported_never_mirrored(local, tmp_path, capsys, monkeypatch):
    pc = FakePC()
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    main = tmp_path / "here"
    assert rt.cmd_watch(remote, sleep=Sleeps(), root=main) == 0
    assert mirrored(main) == [] and "no run going on the spare PC to mirror" in capsys.readouterr().out


def test_a_new_mirrored_run_clears_an_earlier_runs_error_file(local, tmp_path, monkeypatch):
    main = tmp_path / "here"
    old = rp.RunFile(main, "remote", beat_s=None)
    old.start(host="spare", state="error")
    old.close(keep=True)
    pc = FakePC()
    remote = started(local, tmp_path, monkeypatch, pc)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    mirror = rt.Mirror(remote, main)
    assert mirror.step() is None
    assert [(b["run"] == old.run, b["state"]) for b in mirrored(main)] == [(False, "running")]


def test_no_answer_at_all_is_not_called_healthy(local, tmp_path, capsys, monkeypatch):
    pc = FakePC()
    remote = started(local, tmp_path, monkeypatch, pc)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    capsys.readouterr()

    def silent(verb, request=None, timeout=rt.CALL_TIMEOUT_S):
        raise rt.ToolError(rt.EXIT_UNREACHABLE, "host unreachable")
    monkeypatch.setattr(remote, "call", silent)
    assert rt.self_check(remote, 0, sleep=Sleeps()) == 0
    out = capsys.readouterr().out
    assert "could not ask" in out and "healthy" not in out


def test_the_spare_pcs_copy_stays_stdlib_only(tmp_path):
    """The agent is this file alone on the spare PC: importing it must not pull in the local progress code."""
    import sys as _sys

    import children
    agent = tmp_path / "agent.py"
    agent.write_bytes(Path(rt.__file__).read_bytes())
    probe = ("import importlib.util, sys; s = importlib.util.spec_from_file_location('agent', sys.argv[1]); "
             "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); "
             "print(sorted(n for n in sys.modules if 'run_progress' in n or n == 'tools'))")
    done = children.run([_sys.executable, "-I", "-c", probe, str(agent)], cwd=str(tmp_path), capture_output=True,
                        text=True, timeout=60)
    assert done.returncode == 0 and done.stdout.strip() == "[]"



# --- fix round: the mirror moves only when the run there moves; the self-check's elapsed cap -----------------------------
def test_a_hung_spare_pc_run_stops_moving_though_every_poll_answers(local, tmp_path, monkeypatch):
    pc = FakePC()
    remote = started(local, tmp_path, monkeypatch, pc)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    main = tmp_path / "here"
    log = Path(remote.state) / "run.log"
    log.write_text("collecting\n")
    mirror = rt.Mirror(remote, main)
    times = iter(["2026-12-03T10:00:00.000Z", "2026-12-03T10:05:00.000Z", "2026-12-03T10:10:00.000Z"])
    mirror.step()
    first = mirrored(main)[0]
    mirror.file.now = lambda: rp.datetime.fromisoformat("2026-12-03T10:30:00+00:00")
    mirror.step()  # nothing grew: `updated` is fresh, `moved` is not
    second = mirrored(main)[0]
    assert second["moved"] == first["moved"] and second["updated"] != first["updated"]
    log.write_text("collecting\n.....\n")
    mirror.step()
    assert mirrored(main)[0]["moved"] == second["updated"]
    del times


def test_the_mirror_carries_the_spare_pcs_counts_and_paces_them(local, tmp_path, monkeypatch):
    pc = FakePC()
    remote = started(local, tmp_path, monkeypatch, pc)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    spare = Path(remote.root) / ".mc"
    spare.mkdir(parents=True, exist_ok=True)
    (spare / "test-progress-0a1b2c3d-0000-4000-8000-000000000009.json").write_text(
        '{"v": 1, "suite": "pytest", "run": "x", "pid": 5, "started": "2026-12-03T10:00:00.000Z", '
        '"tested": "2026-12-03T10:01:00.000Z", "moved": "2026-12-03T10:11:00.000Z", "updated": "2026-12-03T10:11:00.000Z", '
        '"scope": "suite", "total": 1000, "done": 400, "failed": 3}')
    main = tmp_path / "here"
    rt.Mirror(remote, main).step()
    body = mirrored(main)[0]
    assert (body["done"], body["total"], body["failed"]) == (400, 1000, 3)
    assert body["minutes_left"] == 15.0  # 600 s for 400: 900 s for the other 600, by the pace rule


def test_the_self_check_is_capped_by_elapsed_time(local, tmp_path, monkeypatch, capsys):
    pc = FakePC()
    remote = started(local, tmp_path, monkeypatch, pc)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=Sleeps())
    now = [0.0]
    timeouts = []

    def slow(verb, request=None, timeout=rt.CALL_TIMEOUT_S):
        timeouts.append(timeout)
        now[0] += timeout  # every ask waits out its whole timeout
        raise rt.ToolError(rt.EXIT_UNREACHABLE, "host unreachable")
    monkeypatch.setattr(remote, "call", slow)

    def sleep(s):
        now[0] += s
    assert rt.self_check(remote, 0, sleep=sleep, clock=lambda: now[0]) == 0
    assert now[0] <= rt.SELF_CHECK_MAX_S and max(timeouts) <= rt.SELF_CHECK_CALL_S
