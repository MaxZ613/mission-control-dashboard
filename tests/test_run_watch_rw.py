"""5.2 RW: one watcher (tools/run_watch.py) for every long run, on the one progress contract (tools/run_progress.py).

Pinned here, on a realistic checkout (a test run in the main checkout, a planted-bug run in a side-session worktree,
a mirrored spare-PC run, a long-gone leftover), with a fake clock and a fake liveness question: each exit reason fires
on its own (an error, a crash, a stall, an overrun); several healthy runs keep it waiting until they end ("all runs
ended", exit 0); a dead run's leftover counts once; a worktree's run is seen; the first problem by the fixed order is
the one line; it finds files only through core/agents/eta.progress_folders (the Agents page's walk); it never removes
a file; and --remote mirrors a spare-PC run whose error ends the watch. The spare PC is a fake (no ssh)."""

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_remote_tests_rt import FakePC, local, ready_for_runs, synced  # noqa: F401 - local is a fixture

from core.agents import eta
from tools import run_progress as rp
from tools import run_watch as rw

T = datetime.now(timezone.utc).replace(microsecond=0)  # the wall clock: file mtimes are real, so the fake clock starts now
NOW = T.timestamp()
PYTEST_RUN = "0a1b2c3d-0000-4000-8000-000000000001"
MUTANTS_RUN = "0a1b2c3d-0000-4000-8000-000000000002"
REMOTE_RUN = "0a1b2c3d-0000-4000-8000-000000000003"
OLD_RUN = "0a1b2c3d-0000-4000-8000-000000000004"
WORKTREE = "agent-a1b2"


def ts(seconds_ago=0.0) -> str:
    return rp.utc_iso_ms(T - timedelta(seconds=seconds_ago))


def put(checkout: Path, body: dict, mtime_ago: float = 1.0) -> Path:
    path = checkout / ".mc" / f"test-progress-{body['run']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="ascii")
    os.utime(path, (NOW - mtime_ago, NOW - mtime_ago))  # on the fake clock (a long suite run must not shift it)
    return path


def pytest_run(pid=101, moved_ago=3, updated_ago=2):
    return {"v": 1, "suite": "pytest", "run": PYTEST_RUN, "pid": pid, "started": ts(900), "tested": ts(860),
            "moved": ts(moved_ago), "updated": ts(updated_ago), "scope": "suite", "total": 5500, "done": 3410,
            "failed": 2}


def mutants_run(pid=202, updated_ago=20, minutes_left=35.0, run=MUTANTS_RUN):
    return {"v": 1, "suite": "mutants", "run": run, "pid": pid, "started": ts(3600), "updated": ts(updated_ago),
            "total": 40, "done": 22, "failed": 1, "caught": 21, "survived": 1, "timed_out": 0,
            "minutes_left": minutes_left}


def remote_run(state="running", pid=303, updated_ago=8):
    return {"v": 1, "suite": "remote", "run": REMOTE_RUN, "pid": pid, "started": ts(1200), "updated": ts(updated_ago),
            "total": None, "done": 0, "failed": 0, "host": "spare", "state": state}


@pytest.fixture
def checkout(tmp_path):
    """The realistic shape: three healthy runs at once (main, a worktree, the spare PC's mirror) and a leftover from
    a run that died hours ago (its mtime past the leftover bound)."""
    main = tmp_path / "main"
    wt = main / ".claude" / "worktrees" / WORKTREE
    wt.mkdir(parents=True)
    put(main, pytest_run())
    put(wt, mutants_run())
    put(main, remote_run())
    put(main, mutants_run(pid=999, updated_ago=4 * 3600, run=OLD_RUN), mtime_ago=rp.LEFTOVER_S + 600)
    return main


LIVE = {101, 202, 303}


def alive(pid):
    return pid in LIVE


class Sleeps:
    """A fake sleep that moves the fake clock (`clock()`: NOW plus the time slept)."""

    def __init__(self, then=None):
        self.calls, self.then, self.slept = [], then, 0.0

    def __call__(self, seconds):
        self.calls.append(seconds)
        self.slept += seconds
        if self.then:
            self.then(len(self.calls))

    def clock(self):
        return NOW + self.slept


def run(main, *, alive_fn=alive, stall_min=20.0, deadline=None, sleep=None, every_s=30.0, busy=lambda: False):
    sleep = sleep or Sleeps()
    return rw.watch([main], stall_min=stall_min, deadline=deadline, every_s=every_s, clock=sleep.clock,
                    sleep=sleep, alive=alive_fn, busy=busy)


def wt(main):
    return main / ".claude" / "worktrees" / WORKTREE


# --- several healthy runs keep it waiting -------------------------------------------------------------------------------
def test_healthy_runs_keep_it_waiting_until_all_have_ended(checkout):
    def end_one_by_one(n):
        gone = {1: checkout / ".mc" / f"test-progress-{PYTEST_RUN}.json",
                2: wt(checkout) / ".mc" / f"test-progress-{MUTANTS_RUN}.json"}
        if n in gone:
            gone[n].unlink()
        if n == 3:
            put(checkout, remote_run(state="ended"))  # a mirrored run that ended well is not a run left
    sleeps = Sleeps(end_one_by_one)
    assert run(checkout, sleep=sleeps) == (rw.EXIT_ENDED, "all runs ended")
    # three looks with runs going; then two empty looks 60 s apart (the gap between queued runs is no end)
    assert sleeps.calls == [30.0] * 5


def test_no_runs_at_all_ends_after_a_minute_of_empty_looks_and_says_none_was_found(tmp_path):
    sleeps = Sleeps()
    assert run(tmp_path, sleep=sleeps) == (rw.EXIT_ENDED, "no run found") and sleeps.calls == [30.0, 30.0]


def test_one_empty_look_is_not_an_end_a_run_that_appears_is_watched(tmp_path):
    sleeps = Sleeps(lambda n: put(tmp_path, mutants_run(pid=999, updated_ago=0)) if n == 1 else None)
    assert run(tmp_path, sleep=sleeps)[0] == rw.EXIT_CRASH  # started (and died) between two looks: seen


def test_a_held_test_queue_keeps_it_waiting(tmp_path):
    held = iter([True, True, True, False, False, False])
    sleeps = Sleeps()
    assert run(tmp_path, sleep=sleeps, busy=lambda: next(held)) == (rw.EXIT_ENDED, "no run found")
    assert sleeps.calls == [30.0] * 5  # three looks while the slot was held, then a minute of free empty looks


def test_the_queue_is_asked_through_its_own_status(monkeypatch, tmp_path):
    from tools import test_queue
    monkeypatch.setattr(test_queue, "queue_dir", lambda start=None, env=None: tmp_path)
    monkeypatch.setattr(test_queue, "read_slot", lambda d: {"pid": 77} if d == tmp_path else None)
    monkeypatch.setattr(test_queue, "holder_alive", lambda info: info["pid"] == 77)
    assert rw.queue_busy() is True
    monkeypatch.setattr(test_queue, "holder_alive", lambda info: False)
    assert rw.queue_busy() is False


# --- each exit reason on its own ------------------------------------------------------------------------------------------
def test_a_mirrored_remote_error_ends_the_watch(checkout):
    put(checkout, remote_run(state="error"))
    code, line = run(checkout)
    assert code == rw.EXIT_ERROR
    assert line == "spare-PC run ended in an error: `remote_tests.py fetch --tail 40` brings its result"


def test_a_dead_writer_is_a_crash(checkout):
    code, line = run(checkout, alive_fn=lambda pid: pid in {202, 303})
    assert (code, line) == (rw.EXIT_CRASH, "test run in the main checkout stopped without finishing: its process is "
                                           "gone (a crash or a kill)")


def test_a_worktree_run_is_seen(checkout):
    code, line = run(checkout, alive_fn=lambda pid: pid in {101, 303})
    assert code == rw.EXIT_CRASH and line.startswith("planted-bug run in worktree ") and "main checkout" not in line


def test_a_test_run_whose_counts_stopped_moving_is_a_stall_though_its_heartbeat_goes_on(checkout):
    put(checkout, pytest_run(moved_ago=25 * 60, updated_ago=2))  # one test hangs; the heartbeat still writes
    assert run(checkout) == (rw.EXIT_STALL, "test run in the main checkout has not moved for 25 min (limit 20)")


def test_a_planted_bug_run_that_stopped_updating_is_a_stall(checkout):
    put(wt(checkout), mutants_run(updated_ago=21 * 60))
    code, line = run(checkout)
    assert code == rw.EXIT_STALL and line.endswith("has not moved for 21 min (limit 20)")


def test_quiet_for_just_under_the_limit_is_no_stall(checkout):
    put(wt(checkout), mutants_run(updated_ago=20 * 60 - 1))
    sleeps = Sleeps(lambda n: [p.unlink() for p in checkout.rglob("test-progress-*.json") if OLD_RUN not in p.name])
    assert run(checkout, sleep=sleeps)[0] == rw.EXIT_ENDED


def test_the_stall_limit_is_the_flag(checkout):
    put(wt(checkout), mutants_run(updated_ago=6 * 60))
    assert run(checkout, stall_min=5)[0] == rw.EXIT_STALL


def test_a_run_whose_estimate_ends_past_the_deadline_will_overrun(checkout):
    deadline = NOW + 30 * 60  # the planted-bug run needs about 35 min more
    code, line = run(checkout, deadline=deadline)
    assert code == rw.EXIT_DEADLINE and "will overrun the deadline: about 35 min left, past" in line


def test_an_estimate_inside_the_deadline_is_fine(checkout):
    sleeps = Sleeps(lambda n: [p.unlink() for p in checkout.rglob("test-progress-*.json") if OLD_RUN not in p.name])
    assert run(checkout, deadline=NOW + 40 * 60, sleep=sleeps)[0] == rw.EXIT_ENDED


def test_a_run_with_no_estimate_never_overruns(checkout):
    put(wt(checkout), mutants_run(minutes_left=None))
    put(checkout, {**pytest_run(), "tested": None})  # still collecting: no pace yet
    sleeps = Sleeps(lambda n: [p.unlink() for p in checkout.rglob("test-progress-*.json") if OLD_RUN not in p.name])
    assert run(checkout, deadline=NOW - 60, sleep=sleeps)[0] == rw.EXIT_ENDED


# --- leftovers, order, the finder ----------------------------------------------------------------------------------------
def test_a_long_gone_leftover_is_not_a_run(tmp_path):
    put(tmp_path, mutants_run(pid=999, run=OLD_RUN), mtime_ago=rp.LEFTOVER_S + 600)
    assert run(tmp_path) == (rw.EXIT_ENDED, "no run found")


def test_a_dead_runs_leftover_counts_once(tmp_path):
    put(tmp_path, mutants_run(pid=999, updated_ago=30 * 60))  # dead AND quiet past the limit: one crash, not two
    other = tmp_path / ".claude" / "worktrees" / "agent-c3d4"
    other.mkdir(parents=True)
    put(other, mutants_run(pid=999, updated_ago=30 * 60))  # the same run id seen twice (a copied folder)
    runs = rw.find_runs([tmp_path], clock=lambda: NOW)
    assert len(runs) == 1
    found = [rw.problem(r, NOW, alive, 20 * 60, None) for r in runs]
    assert found == [(rw.EXIT_CRASH, "planted-bug run in the main checkout stopped without finishing: its process "
                                     "is gone (a crash or a kill)")]


def test_the_first_problem_by_the_fixed_order_is_the_line(checkout):
    put(checkout, pytest_run(moved_ago=40 * 60))  # stall
    put(wt(checkout), mutants_run(pid=555))  # crash
    put(checkout, remote_run(state="error"))  # error
    assert run(checkout, deadline=NOW)[0] == rw.EXIT_ERROR
    put(checkout, remote_run())
    assert run(checkout, deadline=NOW)[0] == rw.EXIT_CRASH
    put(wt(checkout), mutants_run())
    assert run(checkout, deadline=NOW)[0] == rw.EXIT_STALL
    put(checkout, pytest_run())
    assert run(checkout, deadline=NOW)[0] == rw.EXIT_DEADLINE


def test_the_watcher_finds_files_only_through_the_agents_pages_walk(checkout, monkeypatch):
    seen = []
    real = eta.progress_folders
    monkeypatch.setattr(eta, "progress_folders", lambda roots: seen.append(list(roots)) or real(roots))
    assert len(rw.find_runs([checkout], clock=lambda: NOW)) == 3
    assert seen == [[checkout]]
    monkeypatch.setattr(eta, "progress_folders", lambda roots: iter(()))
    assert rw.find_runs([checkout], clock=lambda: NOW) == []


def test_the_watcher_never_removes_a_file(checkout):
    before = sorted(checkout.rglob("test-progress-*.json"))
    put(checkout, remote_run(state="error"))
    run(checkout)
    assert sorted(checkout.rglob("test-progress-*.json")) == before


# --- the command line ----------------------------------------------------------------------------------------------------
def test_main_prints_one_line_and_exits_with_the_reason(checkout, capsys):
    put(wt(checkout), mutants_run(updated_ago=6 * 60))
    code = rw.main(["--root", str(checkout), "--stall-min", "5"], sleep=Sleeps(), clock=lambda: NOW, alive=alive)
    out = capsys.readouterr().out
    assert code == rw.EXIT_STALL and out.count("\n") == 1 and "planted-bug run in worktree" in out


NOON = datetime(2026, 12, 3, 12, 0).timestamp()


@pytest.mark.parametrize("text, hours, minutes", [("18:30", 18, 30), ("2026-12-03T07:05", 7, 5)])
def test_a_deadline_is_a_clock_time_today_or_a_date_and_time(text, hours, minutes):
    when = datetime.fromtimestamp(rw.parse_deadline(text, NOON))
    assert (when.hour, when.minute) == (hours, minutes)
    if len(text) == 5:
        assert when.date() == datetime.fromtimestamp(NOON).date()  # later today


@pytest.mark.parametrize("argv", [["--deadline", "half past six"], ["--stall-min", "0"], ["--every", "-1"]])
def test_bad_flags_are_refused(argv, tmp_path):
    with pytest.raises(SystemExit):
        rw.main(["--root", str(tmp_path), *argv], sleep=Sleeps(), clock=lambda: NOW)


# --- --remote: the spare PC's run, mirrored each round (fake ssh) ---------------------------------------------------------
def test_remote_mirrors_a_spare_pc_run_and_its_error_ends_the_watch(local, tmp_path, monkeypatch, capsys):  # noqa: F811
    import test_remote_tests_rt as trt
    pc = FakePC(pytest_output="== 2 failed, 5 passed in 3.0s ==\n", pytest_exit=1)
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    pc.spawn = lambda st: 4242  # the run goes on there
    pc.alive = lambda pid: pid == 4242
    monkeypatch.setattr(trt.rt, "pid_alive", lambda pid: pid == 4242)
    trt.rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=lambda s: None)
    main = tmp_path / "here"
    main.mkdir()
    looks = []

    def sleep(seconds):
        looks.append(sorted(b["state"] for _p, _m, b in rp.list_files(main / ".mc")))
        if len(looks) == 2:  # the run there ends with failures: no longer alive, its result written
            pc.alive = lambda pid: False
            monkeypatch.setattr(trt.rt, "pid_alive", lambda pid: False)
            trt.rt.agent_worker(Path(remote.state), runner=pc.fake_logged)
    capsys.readouterr()
    code = rw.main(["--root", str(main), "--remote", "--remote-root", remote.root], runner=pc, sleep=sleep,
                   clock=time.time, alive=lambda pid: True)
    assert looks == [["running"], ["running"]]
    assert code == rw.EXIT_ERROR
    assert capsys.readouterr().out.strip().startswith("spare-PC run ended in an error")
    kept = rp.list_files(main / ".mc")
    assert [(b["suite"], b["host"], b["state"]) for _p, _m, b in kept] == [("remote", "spare", "error")]


# --- review fixes: a restarted watcher, a stopped mirror, an overnight deadline -------------------------------------------
def test_a_dead_writers_young_file_from_before_the_watch_is_said_once_on_the_first_look(tmp_path):
    # edge case 2: a run that died in a PC restart (its file younger than LEFTOVER_S) is told, not skipped
    put(tmp_path, mutants_run(pid=999, updated_ago=rw.CRASH_RECENT_S + 60))  # died before this watch began
    code, line = run(tmp_path)
    assert code == rw.EXIT_CRASH
    assert "stopped before this watch began" in line
    assert line.startswith("planted-bug run in the main checkout")


def test_a_dead_writers_older_file_is_no_problem_after_the_first_look(tmp_path):
    put(tmp_path, mutants_run(pid=999, updated_ago=rw.CRASH_RECENT_S + 60))
    runs = rw.find_runs([tmp_path], clock=lambda: NOW)
    assert rw.check(runs, NOW, alive, 20 * 60, None, since=NOW, first_look=False) is None
    assert rw.check(runs, NOW, alive, 20 * 60, None, since=NOW, first_look=True)[0] == rw.EXIT_CRASH
    assert not rw.live(runs[0], alive, NOW)  # and it never keeps the watch waiting


def test_a_dead_writers_file_past_the_leftover_bound_is_never_said(tmp_path):
    put(tmp_path, mutants_run(pid=999, updated_ago=rw.CRASH_RECENT_S + 60), mtime_ago=rp.LEFTOVER_S + 60)
    assert run(tmp_path) == (rw.EXIT_ENDED, "no run found")


def test_the_first_look_says_it_even_beside_a_healthy_run(checkout):
    put(checkout, mutants_run(pid=999, run=OLD_RUN, updated_ago=rw.CRASH_RECENT_S + 600))
    assert run(checkout)[0] == rw.EXIT_CRASH


def test_a_writer_that_died_just_before_the_watch_is_still_a_crash(tmp_path):
    put(tmp_path, mutants_run(pid=999, updated_ago=rw.CRASH_RECENT_S - 30))
    assert run(tmp_path)[0] == rw.EXIT_CRASH


def test_a_stopped_mirror_says_so_never_that_the_spare_pc_run_crashed(tmp_path):
    put(tmp_path, remote_run(pid=999))
    code, line = run(tmp_path)
    assert code == rw.EXIT_CRASH and "no longer mirrored" in line and "crash" not in line


def test_a_clock_time_already_past_today_is_tomorrows():
    evening = datetime(2026, 12, 3, 23, 0).timestamp()
    when = datetime.fromtimestamp(rw.parse_deadline("07:00", evening))
    assert (when.day, when.hour) == (4, 7)
    assert datetime.fromtimestamp(rw.parse_deadline("23:30", evening)).day == 3



# --- fix round: the pace estimate, the finished-run race ----------------------------------------------------------------
def test_a_test_run_without_its_own_estimate_overruns_by_the_pages_pace_rule(tmp_path):
    put(tmp_path, pytest_run())  # 3410 of 5500 in 857 s: about 8.8 min to go by its own pace
    code, line = run(tmp_path, deadline=NOW + 5 * 60)
    assert code == rw.EXIT_DEADLINE and "about 9 min left" in line
    from core.agents import eta
    assert rw.minutes_left(rw.find_runs([tmp_path], clock=lambda: NOW)[0]) == pytest.approx(
        eta.pace_left_s(3410, 5500, 857) / 60)


def test_a_test_run_too_early_to_pace_never_overruns(tmp_path):
    put(tmp_path, {**pytest_run(), "done": 10})  # under the pace rule's floor
    assert rw.problem(rw.find_runs([tmp_path], clock=lambda: NOW)[0], NOW, alive, 1200, NOW) is None


def test_a_run_that_removed_its_file_a_moment_ago_is_no_crash(tmp_path):
    path = put(tmp_path, mutants_run(pid=999, updated_ago=0))
    found = rw.find_runs([tmp_path], clock=lambda: NOW)
    path.unlink()  # it finished between the listing and the judgement
    assert rw.check(found, NOW, alive, 1200, None, NOW) is None
