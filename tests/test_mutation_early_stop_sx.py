"""5.2 SX: tools/mutation_check.py stops early when its run cannot succeed, and keeps a small progress file.

Behaviour pinned here: a run without planted bugs that takes more than 60% of --timeout stops before any planted bug
(exit 2, a plain message); the first 3 planted bugs to finish all timing out stops the rest (their pytest children are
ended by pid, what finished is saved, exit 2); a timeout mixed with catches, or fewer than 3, keeps going;
--keep-going turns both off; the progress file is written after each planted bug (atomically), its counts add up, its
estimate is null until 3 have finished. (5.2 RW: the file follows tools/run_progress.py's one contract, in the
checkout's .mc with suite "mutants", and is removed when the run ends, however it ends; `final` below is its last
state, read just before the removal.) The decisions use fake
runs of pytest and of the planted bugs; the two end-to-end tests use a tiny fake repo with a slow and a fast test."""

import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import children
import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("mutation_check_sx", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

BASELINE_MESSAGE = "The tests take {n} s without a planted bug, too close to the {m} s limit: pass fewer test files after --, or a longer --timeout."
EARLY_MESSAGE = "The first 3 planted bugs all timed out: the test list is too slow for --timeout."


# --- the pure decisions ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("outcomes, due", [
    ([], False),
    (["hung"], False),
    (["hung", "hung"], False),  # fewer than 3 finished
    (["hung", "hung", "hung"], True),
    (["hung", "hung", "hung", "caught"], True),  # the first three decide; later ones do not matter
    (["hung", "hung", "caught"], False),  # not all
    (["caught", "hung", "hung"], False),  # a catch among the first three: any is not all
    (["hung", "caught", "hung", "hung", "hung"], False),  # three in a row later do not count: it is the first three
    (["survived", "hung", "hung"], False),
])
def test_the_early_stop_needs_the_first_three_to_all_time_out(outcomes, due):
    assert mc.early_stop_due(outcomes) is due


@pytest.mark.parametrize("seconds, timeout, slow", [
    (59.9, 100, False), (60, 100, False),  # the line itself is still fine: more than 60% stops
    (60.1, 100, True), (180, 300, False), (181, 300, True), (5, 5, True),
])
def test_a_baseline_over_sixty_percent_of_the_timeout_is_too_slow(seconds, timeout, slow):
    assert mc.baseline_too_slow(seconds, timeout) is slow


def test_the_messages_are_plain_and_name_the_numbers():
    assert mc.baseline_message(70.4, 100) == BASELINE_MESSAGE.format(n=70, m=100)
    assert mc.baseline_message(5, 7.5) == BASELINE_MESSAGE.format(n=5, m="7.5")
    assert mc.EARLY_STOP_MESSAGE == EARLY_MESSAGE


# --- main() with fake runs ---------------------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    """main() on an empty copy with fake pytest runs and fake planted-bug runs. Returns run(outcomes, *argv, first=0,
    seconds=1): `outcomes` is the outcome each planted bug gets, in the order they run (jobs 1: the list's order)."""
    monkeypatch.setattr(mc, "COPY_DIRS", [])
    monkeypatch.setattr(mc, "COPY_FILES", [])
    monkeypatch.setattr(mc, "REPO", mc.REPO)
    monkeypatch.setattr(mc, "PYTEST", mc.PYTEST)
    monkeypatch.setattr(mc, "REQUIRE_TEST_FILES", False)
    monkeypatch.setattr(mc, "read_coverage_map", lambda data, workdir, *extra: {})
    monkeypatch.setattr(mc, "collect_ids", lambda workdir, timeout: [])
    clock = Clock()
    monkeypatch.setattr(mc, "time", types.SimpleNamespace(monotonic=clock.monotonic))
    stopped = []
    monkeypatch.setattr(mc, "stop_children", lambda workdirs: stopped.append(list(workdirs)) or [])
    scratch = tmp_path / "scratch"
    checkout = tmp_path / "checkout"  # 5.2 RW: --progress-root, so the live file never lands in the real checkout
    finals = []
    real_close = mc.Progress.close

    def close(self):
        files = sorted((checkout / ".mc").glob("test-progress-*.json")) if (checkout / ".mc").is_dir() else []
        finals.append(json.loads(files[0].read_text(encoding="utf-8")) if files else None)
        real_close(self)
    monkeypatch.setattr(mc.Progress, "close", close)

    def run(outcomes, *argv, first=0.0, seconds=1.0, on_mutant=None):
        mutants = [("x.py", "a", "b", f"sx: planted bug {i}") for i in range(len(outcomes))]
        monkeypatch.setattr(mc, "MUTANTS", mutants)
        ran = []

        def fake_pytest(workdir, timeout, extra_args, cov_args=None, env=None, **kw):
            if env and "COVERAGE_FILE" in env:
                Path(env["COVERAGE_FILE"]).touch()
            clock.now += first
            return "survived", "1 passed", 0

        def fake_mutant(workdir, mutant, timeout, extra_args, *rest):
            if on_mutant:
                on_mutant(len(ran))
            ran.append(mutant[3])
            return {"label": mutant[3], "file": mutant[0], "outcome": outcomes[len(ran) - 1], "detail": "d",
                    "seconds": seconds}

        monkeypatch.setattr(mc, "run_pytest", fake_pytest)
        monkeypatch.setattr(mc, "run_mutant", fake_mutant)
        monkeypatch.setattr("sys.argv", ["mutation_check.py", str(scratch), "--jobs", "1",
                                         "--progress-root", str(checkout), *argv])
        finals.clear()
        code = mc.main()
        return types.SimpleNamespace(code=code, ran=ran, stopped=stopped, scratch=scratch, checkout=checkout,
                                     final=finals[-1] if finals else None, closes=len(finals))
    return run


def live_files(checkout):
    folder = checkout / ".mc"
    return sorted(folder.glob("test-progress-*.json")) if folder.is_dir() else []


def current(checkout):
    """The live progress file's body while the run goes (exactly one file), else None."""
    files = live_files(checkout)
    assert len(files) <= 1
    return json.loads(files[0].read_text(encoding="utf-8")) if files else None


def progress_of(result):
    """The last state before the end (5.2 RW: the file itself is gone by then)."""
    assert result.closes == 1 and live_files(result.checkout) == []  # removed once, at the end
    return result.final


def test_a_slow_run_without_planted_bugs_stops_before_the_first_one(run_main, capsys):
    result = run_main(["caught"] * 3, "--full", "--timeout", "100", first=70)
    assert (result.code, result.ran) == (2, [])
    assert BASELINE_MESSAGE.format(n=70, m=100) in capsys.readouterr().out
    assert progress_of(result)["done"] == 0  # seen from the start, removed at the stop


def test_a_run_exactly_at_the_line_goes_on(run_main):
    result = run_main(["caught"] * 3, "--full", "--timeout", "100", first=60)
    assert (result.code, len(result.ran)) == (0, 3)


def test_keep_going_skips_the_slow_baseline_check(run_main):
    result = run_main(["caught"] * 3, "--full", "--timeout", "100", "--keep-going", first=70)
    assert (result.code, len(result.ran)) == (0, 3)


def test_the_targeted_mode_first_pass_is_not_held_to_the_limit(run_main):
    """The targeted mode's first pass is a coverage run of the whole suite: it always takes minutes, so the 60% check
    is for the runs whose first pass is the same test list as every planted bug's."""
    result = run_main(["caught"] * 3, "--timeout", "100", first=500)
    assert (result.code, len(result.ran)) == (0, 3)


def test_three_early_timeouts_stop_the_rest(run_main, capsys):
    result = run_main(["hung"] * 3 + ["caught"] * 2, "--timeout", "100")
    assert (result.code, len(result.ran)) == (2, 3)
    assert EARLY_MESSAGE in capsys.readouterr().out
    assert len(result.stopped) == 1  # their pytest children were ended once, by pid
    assert [Path(w).name for w in result.stopped[0]] == ["w0"]
    assert (progress_of(result)["done"], progress_of(result)["timed_out"]) == (3, 3)


def test_two_timeouts_are_not_enough(run_main):
    result = run_main(["hung", "hung", "caught", "caught"])
    assert (result.code, len(result.ran), result.stopped) == (1, 4, [])  # 1: a hung one is a problem, not a stop


@pytest.mark.parametrize("outcomes", [
    ["hung", "hung", "caught", "hung", "hung"],  # a timeout mixed with catches keeps going: any is not all
    ["hung", "caught", "hung", "hung"],
    ["caught", "hung", "hung", "hung"],  # three timeouts, but not the first three
    ["survived", "hung", "hung", "hung"],
])
def test_a_timeout_mixed_with_other_outcomes_keeps_going(run_main, outcomes):
    result = run_main(outcomes)
    assert (len(result.ran), result.stopped) == (len(outcomes), [])
    assert result.code == 1


def test_keep_going_runs_every_planted_bug_though_all_time_out(run_main):
    result = run_main(["hung"] * 5, "--keep-going")
    assert (result.code, len(result.ran), result.stopped) == (1, 5, [])
    assert (progress_of(result)["done"], progress_of(result)["timed_out"]) == (5, 5)


def test_save_holds_the_ones_that_finished_before_the_stop(run_main, tmp_path):
    saved = tmp_path / "saved.json"
    result = run_main(["hung"] * 3 + ["caught"] * 4, "--save", str(saved))
    assert result.code == 2
    results = json.loads(saved.read_text(encoding="utf-8"))
    assert [r["label"] for r in results] == [f"sx: planted bug {i}" for i in range(3)]
    assert {r["outcome"] for r in results} == {"hung"}


def test_a_stop_without_save_writes_no_save_file(run_main, tmp_path):
    run_main(["hung"] * 3 + ["caught"])
    assert not (tmp_path / "saved.json").exists()


def test_a_clean_run_still_exits_zero(run_main):
    assert run_main(["caught"] * 4).code == 0


def test_a_run_after_an_early_stop_in_the_same_process_starts_clean(run_main):
    assert run_main(["hung"] * 3 + ["caught"]).code == 2
    again = run_main(["caught"] * 2)
    assert (again.code, len(again.ran)) == (0, 2)


def test_a_planted_bug_cut_short_by_the_stop_is_not_a_result(run_main):
    """Another worker ended the run while this one's pytest was running: what it returns is a killed run's exit code,
    not a catch, so it is neither logged, counted nor saved."""
    result = run_main(["caught", "caught"], on_mutant=lambda n: mc.STOP.set() if n == 1 else None)
    assert result.code == 2
    assert progress_of(result)["done"] == 1  # only the first finished before the stop


# --- the progress file -------------------------------------------------------------------------------------------
def test_the_final_counts_add_up(run_main):
    outcomes = ["caught", "survived", "caught", "hung", "survived-flaky", "caught"]
    result = run_main(outcomes, "--keep-going")
    final = progress_of(result)
    assert (final["done"], final["total"]) == (6, 6)
    assert (final["caught"], final["survived"], final["timed_out"]) == (3, 2, 1)  # a flaky catch counts as survived
    assert final["failed"] == 3  # survived + timed out: the planted bugs that are a problem
    assert final["started"] <= final["updated"]
    assert (final["v"], final["suite"], final["pid"]) == (1, "mutants", os.getpid())


def test_the_file_exists_after_one_and_before_the_next_one_starts(run_main, tmp_path):
    states = []

    def watch(n):
        states.append(current(tmp_path / "checkout"))

    run_main(["caught", "survived", "caught", "caught"], on_mutant=watch)
    assert (states[0]["done"], states[0]["total"]) == (0, 4)  # 5.2 RW: there from the start, before the first finishes
    assert [(s["done"], s["caught"], s["survived"]) for s in states[1:]] == [(1, 1, 0), (2, 1, 1), (3, 2, 1)]
    assert [s["total"] for s in states[1:]] == [4, 4, 4]


def test_the_estimate_is_null_before_three_have_finished(run_main, tmp_path):
    states = []

    def watch(n):
        states.append(current(tmp_path / "checkout"))

    run_main(["caught"] * 6, on_mutant=watch, seconds=120)
    assert [s["minutes_left"] for s in states] == [None, None, None, 6.0, 4.0, 2.0]
    # (6 - 3 left) * 120 s / 1 job = 6 min after three; every later one takes two minutes off


def test_the_estimate_divides_by_the_jobs_and_uses_the_mean_of_the_finished(tmp_path):
    progress = mc.Progress(tmp_path, total=9, jobs=2, beat_s=None)
    for seconds in (60, 120, 180):
        progress.record({"label": "l", "outcome": "caught", "seconds": seconds})
    state = json.loads(progress.path.read_text(encoding="utf-8"))
    assert state["minutes_left"] == 6.0  # mean 120 s, 6 left, 2 jobs: 360 s


def test_the_estimate_counts_only_what_is_left(tmp_path):
    progress = mc.Progress(tmp_path, total=3, jobs=1, beat_s=None)
    for _ in range(3):
        progress.record({"label": "l", "outcome": "caught", "seconds": 90})
    assert json.loads(progress.path.read_text(encoding="utf-8"))["minutes_left"] == 0.0


def test_the_file_is_the_shared_contracts_and_no_temp_file_is_left(tmp_path):
    """5.2 RW: the planted-bug file is one more file of tools/run_progress.py's contract, in the checkout's .mc."""
    progress = mc.Progress(tmp_path, total=2, jobs=1, beat_s=None)
    progress.start()
    progress.record({"label": "l", "outcome": "caught", "seconds": 1})
    assert progress.path.parent == tmp_path / ".mc" and progress.path.name.startswith("test-progress-")
    assert sorted(p.name for p in (tmp_path / ".mc").iterdir()) == [progress.path.name]
    assert mc._run_progress().read_body(progress.path.read_bytes())["suite"] == "mutants"
    progress.close()
    assert list((tmp_path / ".mc").iterdir()) == []


def test_the_live_file_goes_to_the_checkout_never_the_scratch_copy(run_main):
    result = run_main(["caught"])
    assert not result.scratch.exists()  # the scratch copy is removed whole
    assert progress_of(result)["total"] == 1
    second = run_main(["caught", "caught"])  # the next run may reuse the folder
    assert progress_of(second)["total"] == 2


def test_the_final_state_of_a_stop_has_the_counts_so_far(run_main):
    result = run_main(["hung"] * 3 + ["caught"])
    state = progress_of(result)
    assert (state["done"], state["timed_out"], state["caught"], state["total"]) == (3, 3, 0, 4)


# --- ending the pytest children by pid -------------------------------------------------------------------------
def test_stop_children_ends_only_the_processes_working_in_the_workers_folders(tmp_path):
    import psutil
    mine, other = tmp_path / "w0", tmp_path / "elsewhere"
    mine.mkdir()
    other.mkdir()
    sleeper = [sys.executable, "-c", "import time; time.sleep(120)"]
    inside = children.spawn(sleeper, cwd=mine)
    outside = children.spawn(sleeper, cwd=other)
    try:
        assert psutil.Process(inside.pid).is_running() and psutil.Process(outside.pid).is_running()
        ended = mc.stop_children([mine])
        assert inside.pid in ended and outside.pid not in ended
        inside.wait(timeout=20)
        assert outside.poll() is None  # the unrelated child lives on
    finally:
        for proc in (inside, outside):
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=20)


def test_a_run_stopped_early_starts_no_new_pytest(monkeypatch, tmp_path):
    monkeypatch.setattr(mc, "STOP", mc.threading.Event())
    mc.STOP.set()
    assert mc.run_pytest(tmp_path, 5, []) == ("stopped", "the run was stopped early", None)


# --- end to end on a tiny repo -----------------------------------------------------------------------------------
@pytest.fixture
def tiny_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    for name in ("core", "tests", "modules", "tools", "pipeline-templates", "loop-template"):
        (repo / name).mkdir(parents=True)
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    (repo / "core" / "slow.py").write_text("DELAY = 0\n")
    (repo / "tests" / "test_slow.py").write_text(
        "import sys, time\nsys.path.insert(0, 'core')\nimport slow\n\n\ndef test_waits():\n    time.sleep(slow.DELAY)\n")
    monkeypatch.setattr(mc, "REPO", mc.REPO)
    monkeypatch.setattr(mc, "PYTEST", mc.PYTEST)
    monkeypatch.setattr(mc, "COPY_FILES", ["pytest.ini"])
    return repo


def test_end_to_end_a_slow_baseline_stops_before_any_planted_bug(tiny_repo, tmp_path, monkeypatch, capsys):
    (tiny_repo / "core" / "slow.py").write_text("DELAY = 4\n")
    monkeypatch.setattr(mc, "MUTANTS", [("core/slow.py", "DELAY = 4", "DELAY = 0", "sx: e2e fast")])
    monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / "s"), "--repo", str(tiny_repo), "--full",
                                     "--timeout", "5", "--jobs", "1", "--", "tests/test_slow.py"])
    assert mc.main() == 2
    out = capsys.readouterr().out
    assert "without a planted bug, too close to the 5 s limit: pass fewer test files after --, or a longer --timeout." in out
    assert "sx: e2e fast" not in out  # no planted bug ran
    assert not list(tmp_path.rglob("test-progress-*.json"))  # 5.2 RW: the live file went with the stop


def test_end_to_end_three_timeouts_stop_the_run_and_end_the_slow_runs(tiny_repo, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mc, "MUTANTS", [("core/slow.py", "DELAY = 0", "DELAY = 600", f"sx: e2e slow {i}")
                                        for i in range(5)])
    saved = tmp_path / "saved.json"
    monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / "s"), "--repo", str(tiny_repo), "--full",
                                     "--timeout", "15", "--jobs", "3", "--save", str(saved), "--", "tests/test_slow.py"])
    # a worker's run is also ended by the 40 s limit; the third timeout (all three start together) is what stops the rest
    assert mc.main() == 2
    out = capsys.readouterr().out
    assert "The first 3 planted bugs all timed out" in out
    done = json.loads(saved.read_text(encoding="utf-8"))
    assert len(done) == 3 and {r["outcome"] for r in done} == {"hung"}


def test_the_early_stop_save_is_atomic_a_failed_write_leaves_the_old_file(run_main, monkeypatch, tmp_path):
    # 5.2 DF: the stop's save goes through write_json_atomic, never a bare write_text
    saved = tmp_path / "saved.json"
    saved.write_text("OLD", encoding="utf-8")
    monkeypatch.setattr(mc, "SAVE_PAUSE_S", 0)

    def refuse(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(mc.os, "replace", refuse)
    with pytest.raises(OSError):
        run_main(["hung"] * 3 + ["caught"] * 4, "--save", str(saved))
    assert saved.read_text(encoding="utf-8") == "OLD"
    assert not list(tmp_path.glob("*.tmp"))
