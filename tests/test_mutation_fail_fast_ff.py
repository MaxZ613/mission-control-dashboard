"""5.2 FF: long runs fail fast and reuse their test map; the spare PC keeps one log per run; the watcher can skip the
builders' worktree runs.

Pinned here:
  * the pre-check (tools/mutation_check.py): before the coverage first pass (or an incremental update) the whole suite
    runs once without coverage, in parallel (-n from --jobs when pytest-xdist is there), with the --deselect list and
    --test-timeout; a failure that stays after one retry stops the run with the first pass's message and the first pass
    never starts; a test that passes on the retry goes on (and counts as flaky); a cache hit runs it too (a failing
    test stops a cache hit there); --no-precheck skips it, except before an update; named test files and --full get
    none; the live progress file names the phase.
  * the incremental map: a stored map that differs only in its tree is updated; for each change shape (a source file,
    a test file, a new test file, a removed test, a data file a test reads, a conftest) the updated map equals a full
    rebuild's map, end to end on a tiny repo through the tool itself (child processes); a conftest or test-settings
    change, other packages or another requirements file mean a full rebuild; at most MAP_CACHE_KEEP entries are kept,
    and an older entry with the same key is still a hit. A realistic model (hundreds of files, a thousand tests, a few
    changed files, renamed, removed and new tests) checks the plan and the merge against a full rebuild, shape only.
  * the spare PC's per-run logs (tools/remote_tests.py): each run its own log named by kind and start, the newest 10
    kept, run.log the current one (a hard link, or a copy at the end), `status` lists them, `fetch --run` reads one.
  * run_watch --main-only ignores a worktree's run.
No real spare PC (the RT fake), no real logs or personal data."""

import hashlib
import importlib.util
import json
import os
import shutil
import sys
import types
from pathlib import Path

import children
import pytest
from helpers import ROOT
from test_remote_tests_rt import FakePC, local, ready_for_runs, rt, synced  # noqa: F401 - local is a fixture

from tools import run_progress as rp
from tools import run_watch as rw

spec = importlib.util.spec_from_file_location("mutation_check_ff", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

A, B, C = "tests/test_x.py::test_a", "tests/test_x.py::test_b", "tests/test_y.py::test_c"
TEST_MAP = {"core/x.py": {1: frozenset({A}), 2: frozenset({A, B})}, "core/y.py": {3: frozenset({C})}}
IDS = [A, B, C]


# --- main() with fake pytest runs ----------------------------------------------------------------------------------------
def phase_now(checkout: Path):
    files = list((checkout / ".mc").glob("test-progress-*.json"))
    return json.loads(files[0].read_text(encoding="ascii")).get("phase") if files else None


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    """main() on a small copy (core/x.py, core/y.py, tests/test_x.py, tests/test_y.py, pytest.ini) with fake pytest and
    fake planted-bug runs. run(*argv, plain=[...]) answers the runs without coverage (the pre-check, its retry, a named
    first pass) from `plain` in order ((outcome, exit code, failing ids)); the coverage runs pass. Returns every pytest
    run (its extra args, whether it had coverage, the progress phase at that moment, the @file it read), the flaky
    set the planted bugs got and the exit code."""
    repo = tmp_path / "repo"
    for name, text in {"core/x.py": "X = 1\n", "core/y.py": "Y = 1\n", "tests/test_x.py": "def test_a(): pass\n",
                       "tests/test_y.py": "def test_c(): pass\n", "pytest.ini": "[pytest]\n"}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(mc, "COPY_DIRS", ["core", "tests"])
    monkeypatch.setattr(mc, "COPY_FILES", ["pytest.ini"])
    monkeypatch.setattr(mc, "REPO", repo)
    monkeypatch.setattr(mc, "PYTEST", mc.PYTEST)
    monkeypatch.setattr(mc, "REQUIRE_TEST_FILES", False)
    monkeypatch.setattr(mc, "stop_children", lambda workdirs: [])
    monkeypatch.setattr(mc._run_progress(), "BEAT_S", None)
    monkeypatch.setattr(mc, "read_coverage_map", lambda data, workdir, *extra: {f: dict(b) for f, b in TEST_MAP.items()})
    monkeypatch.setattr(mc, "collect_ids", lambda workdir, timeout: list(IDS))
    checkout = tmp_path / "checkout"

    def run(*argv, plain=(), mutants=2, covered=()):
        monkeypatch.setattr(mc, "MUTANTS", [("core/x.py", "X = 1", f"X = {i + 2}", f"ff-t: bug {i}")
                                            for i in range(mutants)])
        answers, calls, flaky_seen, cover_answers = list(plain), [], [], list(covered)

        def fake_pytest(workdir, timeout, extra_args, cov_args=None, env=None, stop_first=True, failed=None):
            coverage = bool(env and "COVERAGE_FILE" in env)
            selection = next((a[1:] for a in extra_args if a.startswith("@")), None)
            read = Path(selection).read_text(encoding="utf-8").split() if selection else None
            calls.append(types.SimpleNamespace(args=list(extra_args), coverage=coverage, phase=phase_now(checkout),
                                               selection=read, timeout=timeout, workdir=Path(workdir).name))
            if coverage:
                Path(env["COVERAGE_FILE"]).touch()
                outcome, code, ids = cover_answers.pop(0) if cover_answers else ("survived", 0, [])
                if failed is not None and code:
                    failed.extend(ids)
                return outcome, "3 passed" if not code else f"{len(ids)} failed", code
            outcome, code, ids = answers.pop(0) if answers else ("survived", 0, [])
            if failed is not None and code:
                failed.extend(ids)
            return outcome, f"{len(ids)} failed" if code else "3 passed", code

        def fake_mutant(workdir, mutant, timeout, extra_args, test_map=None, test_files=None, everything=None,
                        referencing=None, order=None, flaky=frozenset(), *rest):
            flaky_seen.append(flaky)
            return {"label": mutant[3], "file": mutant[0], "outcome": "caught", "detail": "1 failed",
                    "phases": "focused", "seconds": 1.0}

        monkeypatch.setattr(mc, "run_pytest", fake_pytest)
        monkeypatch.setattr(mc, "run_mutant", fake_mutant)
        monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / "scratch"), "--jobs", "1",
                                         "--progress-root", str(checkout), *argv])
        code = mc.main()
        return types.SimpleNamespace(code=code, calls=calls, flaky=flaky_seen[0] if flaky_seen else None,
                                     coverage=[c for c in calls if c.coverage])
    run.repo = repo
    return run


# --- the pre-check -------------------------------------------------------------------------------------------------------
def test_a_failing_test_stops_the_run_in_the_pre_check_and_the_first_pass_never_starts(run_main, capsys):
    got = run_main(plain=[("caught", 1, [A]), ("caught", 1, [A])])  # fails, and fails on the retry
    out = capsys.readouterr().out
    assert got.code == 2 and got.coverage == []  # no coverage first pass
    assert len(got.calls) == 2 and got.calls[1].selection == [A]  # the one retry ran only the failed test
    assert "pre-check: the whole suite once" in out
    assert "the UNMUTATED copy does not pass its own tests (caught:" in out and "unmutated copy passes" not in out
    assert got.calls[0].phase == mc.PHASE_PRECHECK == "checking the base"


def test_too_many_failures_stop_at_once_without_a_retry(run_main):
    got = run_main(plain=[("caught", 1, [f"tests/test_x.py::t{i}" for i in range(mc.MAX_RETRIED + 1)])])
    assert got.code == 2 and len(got.calls) == 1


def test_a_test_that_passes_on_the_retry_goes_on_and_counts_as_flaky(run_main, capsys):
    got = run_main(plain=[("caught", 1, [B]), ("survived", 0, [])])
    out = capsys.readouterr().out
    assert got.code == 0 and len(got.coverage) == 1
    assert f"flaky in the pre-check: 1 test(s), passed on a retry: {B}" in out
    assert got.flaky == frozenset({B})  # a planted bug caught only by it is re-run


def test_no_precheck_goes_straight_to_the_coverage_pass(run_main, capsys):
    got = run_main("--no-precheck", plain=[("caught", 1, [A]), ("caught", 1, [A])])
    assert got.code == 0 and [c.coverage for c in got.calls] == [True]
    assert "pre-check" not in capsys.readouterr().out


def test_a_cache_hit_runs_the_pre_check_but_no_coverage_pass(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    first = run_main("--map-cache", str(cache))
    assert [c.coverage for c in first.calls] == [False, True]
    capsys.readouterr()
    again = run_main("--map-cache", str(cache), plain=[("caught", 1, [B]), ("survived", 0, [])])
    out = capsys.readouterr().out
    assert again.code == 0 and [c.coverage for c in again.calls] == [False, False]  # the pre-check and its retry
    assert again.calls[0].phase == mc.PHASE_PRECHECK and again.calls[0].selection is None
    assert "pre-check: the whole suite once" in out and "test map reused (built " in out
    assert again.flaky == frozenset({B})  # the pre-check's flaky test counts on a cache hit too


def test_a_cache_hit_with_a_failing_test_stops_in_the_pre_check(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    capsys.readouterr()
    got = run_main("--map-cache", str(cache), plain=[("caught", 1, [A]), ("caught", 1, [A])])
    out = capsys.readouterr().out
    assert got.code == 2 and got.coverage == [] and got.flaky is None  # no planted bug ran
    assert len(got.calls) == 2 and got.calls[1].selection == [A]
    assert "the UNMUTATED copy does not pass its own tests (caught:" in out and "test map reused" not in out


def test_no_precheck_skips_the_pre_check_on_a_cache_hit(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    capsys.readouterr()
    got = run_main("--map-cache", str(cache), "--no-precheck", plain=[("caught", 1, [A]), ("caught", 1, [A])])
    out = capsys.readouterr().out
    assert got.code == 0 and got.calls == []
    assert "pre-check" not in out and "test map reused (built " in out


@pytest.mark.parametrize("argv", [["--full"], ["--", "tests/test_x.py"]])
def test_named_tests_and_full_have_no_pre_check_their_first_pass_is_the_plain_run(run_main, capsys, argv):
    got = run_main(*argv)
    assert got.code == 0 and len(got.calls) == 1 and not got.calls[0].coverage
    assert got.calls[0].phase == mc.PHASE_PRECHECK
    assert "pre-check" not in capsys.readouterr().out


def test_the_phases_follow_the_run(run_main, monkeypatch):
    written = []
    real = rp.write_atomic
    monkeypatch.setattr(rp, "write_atomic", lambda path, body: (written.append(body.get("phase")), real(path, body)))
    got = run_main()
    assert [c.phase for c in got.calls] == [mc.PHASE_PRECHECK, mc.PHASE_MAP]
    phases = [p for k, p in enumerate(written) if p and (k == 0 or p != written[k - 1])]
    assert phases == [mc.PHASE_PRECHECK, mc.PHASE_MAP, mc.PHASE_MUTANTS]


def test_the_phase_words_are_the_contracts():
    assert (mc.PHASE_PRECHECK, mc.PHASE_MAP, mc.PHASE_MUTANTS) == rp.PHASES
    body = {"v": 1, "suite": "mutants", "run": "r", "pid": 5, "started": "2026-12-04T10:00:00.000Z",
            "updated": "2026-12-04T10:00:01.000Z", "total": 4, "done": 0, "failed": 0}
    for phase in rp.PHASES:
        assert rp.read_body(json.dumps({**body, "phase": phase}).encode("ascii")) is not None
    assert rp.read_body(json.dumps({**body, "phase": "doing something else"}).encode("ascii")) is None
    assert rp.read_body(json.dumps(body).encode("ascii")) is not None  # optional


@pytest.mark.parametrize("jobs, xdist, expected", [(1, True, []), (4, True, ["-n", "4"]), (4, False, [])])
def test_the_pre_check_runs_in_parallel_when_it_can(monkeypatch, jobs, xdist, expected):
    real = importlib.util.find_spec
    monkeypatch.setattr(mc.importlib.util, "find_spec",
                        lambda name: (real("pytest") if xdist else None) if name == "xdist" else real(name))
    assert mc.precheck_args(jobs) == expected


def test_the_pre_check_command_keeps_the_deselect_list_and_test_timeout_without_coverage_or_x(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(mc, "PYTEST", mc.pytest_base(mc.PYTEST, ["tests/test_x.py::test_a"], 120.0))
    monkeypatch.setattr(mc, "precheck_args", lambda jobs: ["-n", str(jobs)])
    fake_run = lambda command, **kw: (seen.append((command, kw)), types.SimpleNamespace(  # noqa: E731
        returncode=0, stdout="3 passed in 1s\n", stderr=""))[1]
    monkeypatch.setattr(mc, "subprocess", types.SimpleNamespace(run=fake_run, TimeoutExpired=TimeoutError))
    assert mc.precheck(tmp_path, 900, 6) == ("survived", "3 passed in 1s", [])
    command, kw = seen[0]
    assert "--deselect=tests/test_x.py::test_a" in command and "--timeout=120" in command
    assert command[-3:] == ["--maxfail=11", "-n", "6"] and "--no-cov" in command and "-x" not in command
    assert kw["timeout"] == 900 and kw["env"]["MC_TEST_RECORD"] == "0"


# --- the incremental map: plan and merge, tidy cases ---------------------------------------------------------------------
MANIFEST = {"core/x.py": "1", "core/y.py": "1", "tests/test_x.py": "1", "tests/test_y.py": "1", "pytest.ini": "1",
            "tests/data.json": "1"}
SOURCES = {"core/x.py": "X = 1\n", "core/y.py": "Y = 1\n", "tests/test_x.py": "def test_a(): pass\n",
           "tests/test_y.py": "def test_c(): pass\n"}


def plan(changed, new_ids=IDS, sources=SOURCES, manifest=MANIFEST, test_map=TEST_MAP, old_ids=IDS):
    return mc.plan_remap(test_map, list(old_ids), set(changed), list(new_ids), sources, manifest)


def test_a_changed_source_file_remaps_only_the_tests_that_ran_it():
    got = plan({"core/y.py"})
    assert got["remap"] == [C] and got["clear"] == {C} and (got["new"], got["gone"]) == (0, 0)


def test_a_changed_test_file_remaps_its_own_tests():
    assert plan({"tests/test_x.py"})["remap"] == [A, B]


def test_a_new_test_is_mapped_and_a_gone_one_is_cleared():
    d = "tests/test_z.py::test_d"
    got = plan({"tests/test_z.py"}, new_ids=[A, B, C, d], manifest={**MANIFEST, "tests/test_z.py": "1"})
    assert got["remap"] == [d] and got["new"] == 1
    gone = plan({"tests/test_y.py"}, new_ids=[A, B], manifest={k: v for k, v in MANIFEST.items() if k != "tests/test_y.py"})
    assert gone["remap"] == [] and gone["clear"] == {C} and gone["gone"] == 1


def test_a_test_file_naming_a_changed_file_is_remapped_and_so_are_the_readers_of_a_changed_data_file():
    named = {**SOURCES, "tests/test_y.py": "def test_c():\n    run('core/x.py')\n"}  # starts it as a subprocess
    assert plan({"core/x.py"}, sources=named)["remap"] == [A, B, C]
    reader = {**SOURCES, "core/y.py": "DATA = 'tests/data.json'\n"}  # a source file reads the data file
    assert plan({"tests/data.json"}, sources=reader)["remap"] == [C]
    planting = {**SOURCES, "tools/mutants/s9.py": "('core/x.py', 'tests/data.json')\n"}
    loaded = {**TEST_MAP, "tools/mutants/s9.py": {1: frozenset({A})}}  # a test that loads the step files runs it
    assert plan({"tests/data.json"}, sources=planting, test_map=loaded)["remap"] == []  # names files: not a reader


def test_a_new_test_id_in_an_unchanged_test_file_is_mapped():
    new = "tests/test_x.py::test_a[from a new parameter]"  # its parameters come from a changed file nobody ran
    got = plan({"core/params.py"}, new_ids=[A, new, B, C], manifest={**MANIFEST, "core/params.py": "2"})
    assert got["remap"] == [new] and got["new"] == 1


def test_a_mapped_test_that_ran_a_changed_file_loses_those_lines_even_when_it_was_never_collected_by_that_id():
    ghost = "tests/test_x.py::test_ghost[odd id]"  # in the map under an id the collection does not give
    test_map = {**TEST_MAP, "core/y.py": {3: frozenset({C, ghost})}}
    got = plan({"core/y.py"}, test_map=test_map)
    assert got["remap"] == [C] and got["clear"] == {C, ghost}
    assert mc.merge_test_map(test_map, got["clear"], {}) == {"core/x.py": TEST_MAP["core/x.py"]}


def test_a_mapped_test_of_a_removed_file_is_gone_even_under_an_odd_id():
    odd = "tests/test_y.py::test_c[odd id]"  # never in the collected ids, its file now removed
    test_map = {**TEST_MAP, "core/x.py": {**TEST_MAP["core/x.py"], 7: frozenset({odd})}}
    manifest = {k: v for k, v in MANIFEST.items() if k != "tests/test_y.py"}
    got = plan(set(), new_ids=[A, B], manifest=manifest, test_map=test_map, old_ids=[A, B])
    assert got["clear"] == {C, odd} and got["gone"] == 2  # C's file is gone too


def test_the_merge_keeps_the_rest_and_replaces_the_remapped_lines():
    fresh = {"core/y.py": {4: frozenset({C})}, "core/x.py": {9: frozenset({C})}}
    merged = mc.merge_test_map(TEST_MAP, {C}, fresh)
    assert merged == {"core/x.py": {1: frozenset({A}), 2: frozenset({A, B}), 9: frozenset({C})},
                      "core/y.py": {4: frozenset({C})}}
    assert mc.merge_test_map(TEST_MAP, {C}, {}) == {"core/x.py": TEST_MAP["core/x.py"]}  # an empty file is dropped


@pytest.mark.parametrize("path", ["tests/conftest.py", "tests/sub/conftest.py", "pytest.ini", "pyproject.toml",
                                  ".coveragerc", "setup.cfg", "tox.ini"])
def test_a_conftest_or_test_settings_change_means_a_full_rebuild(path):
    assert mc.rebuild_reason({"core/x.py", path}) == f"{path} changed"


def test_other_changes_need_no_full_rebuild():
    assert mc.rebuild_reason({"core/x.py", "tests/test_conftest_like.py", "docs/progress.md"}) is None


def test_changed_files_finds_added_removed_and_edited():
    assert mc.changed_files({"a": "1", "b": "1", "c": "1"}, {"a": "1", "b": "2", "d": "1"}) == {"b", "c", "d"}


# --- the incremental map in main(): which way it goes --------------------------------------------------------------------
def test_a_tree_change_updates_the_stored_map_and_remaps_only_what_changed(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    capsys.readouterr()
    (run_main.repo / "core" / "y.py").write_text("Y = 2\n", encoding="utf-8")
    got = run_main("--map-cache", str(cache))
    out = capsys.readouterr().out
    assert got.code == 0
    assert "test map cache: not reused as is (the copied code and tests changed); updating the map built" in out
    assert "test map: updated: 1 of 3 tests mapped again (1 files changed, 0 new tests, 0 tests gone)" in out
    assert [c.coverage for c in got.calls] == [False, True]  # the pre-check still runs before the update
    assert got.coverage[0].selection == [C] and got.coverage[0].phase == mc.PHASE_MAP
    assert len(list(cache.glob("mutation-testmap*.json"))) == 2  # stored as a new entry
    assert run_main("--map-cache", str(cache), "--no-precheck").calls == []  # and reused as is next time


def test_the_update_takes_only_the_remapped_tests_from_the_new_coverage(run_main, tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    (run_main.repo / "core" / "y.py").write_text("Y = 2\n", encoding="utf-8")
    noisy = {**TEST_MAP, "core/y.py": {5: frozenset({C, A})}}  # A was not asked for: its lines here are not news
    monkeypatch.setattr(mc, "read_coverage_map", lambda data, workdir, *extra: noisy)
    run_main("--map-cache", str(cache), "--no-precheck")
    assert mc.read_map_entry(cache / mc.MAP_CACHE_NAME)["test_map"] == {"core/x.py": TEST_MAP["core/x.py"],
                                                                      "core/y.py": {5: frozenset({C})}}


def test_the_update_keeps_the_stored_flaky_tests_that_still_exist(run_main, tmp_path):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache), plain=[("caught", 1, [B]), ("survived", 0, [])])  # B flaky in the pre-check
    (run_main.repo / "core" / "y.py").write_text("Y = 2\n", encoding="utf-8")
    got = run_main("--map-cache", str(cache))
    assert got.flaky == frozenset({B}) and mc.read_map_entry(cache / mc.MAP_CACHE_NAME)["flaky"] == [B]


def test_a_change_that_remaps_nothing_runs_no_coverage(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    (run_main.repo / "core" / "z.py").write_text("Z = 1\n", encoding="utf-8")  # a new file no test runs yet
    got = run_main("--map-cache", str(cache), "--no-precheck")
    assert got.code == 0 and [c.coverage for c in got.calls] == [False]  # only the whole-suite check of the base
    out = capsys.readouterr().out
    assert "test map: updated: 0 of 3 tests mapped again" in out
    assert "pre-check: --no-precheck ignored: an updated map runs only some tests" in out


def test_an_update_with_no_precheck_still_stops_on_a_broken_base(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    (run_main.repo / "core" / "z.py").write_text("Z = 1\n", encoding="utf-8")  # breaks a test no update would run
    got = run_main("--map-cache", str(cache), "--no-precheck", plain=[("caught", 1, [A]), ("caught", 1, [A])])
    assert got.code == 2 and got.coverage == []
    assert "the UNMUTATED copy does not pass its own tests" in capsys.readouterr().out


def test_a_remap_run_that_fails_alone_falls_back_to_the_whole_map(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    (run_main.repo / "core" / "y.py").write_text("Y = 2\n", encoding="utf-8")
    capsys.readouterr()
    got = run_main("--map-cache", str(cache), covered=[("caught", 1, [C]), ("caught", 1, [C])])
    out = capsys.readouterr().out
    assert got.code == 0  # the pre-check passed the whole suite: a part failing alone is order, not a broken copy
    assert [c.selection for c in got.coverage] == [[C], [C], None]  # the re-map, its retry, then the whole map
    assert "the tests mapped again did not pass on their own" in out and "test map: updated" not in out
    assert mc.read_map_entry(cache / mc.MAP_CACHE_NAME)["updates"] == 0  # a full build


def test_after_a_few_updates_in_a_row_the_next_is_a_full_rebuild(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    for k in range(mc.MAP_MAX_UPDATES):
        (run_main.repo / "core" / "y.py").write_text(f"Y = {k + 10}\n", encoding="utf-8")
        run_main("--map-cache", str(cache))
        assert mc.read_map_entry(cache / mc.MAP_CACHE_NAME)["updates"] == k + 1
    capsys.readouterr()
    (run_main.repo / "core" / "y.py").write_text("Y = 99\n", encoding="utf-8")
    got = run_main("--map-cache", str(cache))
    assert f"(a full rebuild: {mc.MAP_MAX_UPDATES} updates since the last full build)" in capsys.readouterr().out
    assert got.coverage[0].selection is None and mc.read_map_entry(cache / mc.MAP_CACHE_NAME)["updates"] == 0


def test_the_pre_check_runs_in_another_copy_than_the_coverage_pass(run_main):
    got = run_main("--jobs", "2")
    assert [(c.coverage, c.workdir) for c in got.calls] == [(False, "w1"), (True, "w0")]


def test_a_plugin_the_conftest_loads_means_a_full_rebuild():
    sources = {"tests/conftest.py": "import os\nfrom helper_mod import x\npytest_plugins = ['tools.plug']\n"
                                    "def f():\n    import core.lazy\n",
               "tests/helper_mod.py": "x = 1\n", "tools/plug.py": "", "core/lazy.py": "", "tools/__init__.py": ""}
    plugins = mc.conftest_modules(sources)
    assert plugins == {"tests/helper_mod.py", "tools/plug.py"}  # not the import inside a function
    assert mc.rebuild_reason({"tools/plug.py"}, plugins) == "tools/plug.py changed"
    assert mc.rebuild_reason({"core/lazy.py"}, plugins) is None
    assert mc.conftest_modules({"tests/conftest.py": "def broken(:\n"}) == set()


def test_this_repos_conftest_plugins_are_found():
    sources = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in (ROOT / "tests").glob("*.py")}
    sources.update({p.relative_to(ROOT).as_posix(): "" for p in (ROOT / "tools").glob("*.py")})
    assert {"tools/test_record_pytest.py", "tests/xdist_order.py"} <= mc.conftest_modules(sources)


def test_a_second_store_of_the_same_key_pushes_nothing_out(tmp_path):
    folder = tmp_path / "cache"
    key = {"tree": "t", "python": "p", "packages": {}, "deselect": [], "test_timeout": None, "setup": {}}
    mc.save_map_cache(folder, {**key, "tree": "older"}, TEST_MAP, [], IDS, {})
    mc.save_map_cache(folder, key, TEST_MAP, [], IDS, {})
    mc.save_map_cache(folder, key, TEST_MAP, [B], IDS, {})  # another run sharing the folder, a moment later
    assert len(list(folder.iterdir())) == 2 and mc.read_map_entry(folder / mc.MAP_CACHE_NAME)["flaky"] == [B]


def test_a_corrupt_newest_entry_is_skipped_for_an_older_base(tmp_path):
    folder = tmp_path / "cache"
    key = {"tree": "t3", "python": "p", "packages": {}, "deselect": [], "test_timeout": None, "setup": {}}
    mc.save_map_cache(folder, {**key, "tree": "t1"}, TEST_MAP, [], IDS, {"a": "1"})
    mc.save_map_cache(folder, {**key, "tree": "t2"}, TEST_MAP, [], IDS, {"a": "2"})
    (folder / mc.MAP_CACHE_NAME).write_text("{cut", encoding="utf-8")
    assert mc.find_map_base(folder, key)["manifest"] == {"a": "1"}


def test_a_writer_cannot_write_a_phase_outside_the_contract(tmp_path):
    f = rp.RunFile(tmp_path, rp.SUITE_MUTANTS, beat_s=None)
    with pytest.raises(ValueError):
        f.update(phase="thinking")


def test_a_conftest_change_rebuilds_the_whole_map(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    capsys.readouterr()
    (run_main.repo / "tests" / "conftest.py").write_text("X = 1\n", encoding="utf-8")
    got = run_main("--map-cache", str(cache))
    out = capsys.readouterr().out
    assert "not reused (the copied code and tests changed); building it (a full rebuild: tests/conftest.py changed)" in out
    assert got.coverage[0].selection is None  # the whole suite under coverage


@pytest.mark.parametrize("change, why", [("packages", "other test packages"),
                                         ("setup", "requirements.txt or the lockfile changed")])
def test_other_packages_or_requirements_rebuild_the_whole_map(run_main, tmp_path, monkeypatch, capsys, change, why):
    cache = tmp_path / "cache"
    run_main("--map-cache", str(cache))
    capsys.readouterr()
    (run_main.repo / "core" / "y.py").write_text("Y = 2\n", encoding="utf-8")
    if change == "packages":
        monkeypatch.setattr(mc, "package_versions", lambda: {"prefix": "C:/another-venv", "pytest": "99.0"})
    else:
        (run_main.repo / "requirements.txt").write_text("pytest==99\n", encoding="utf-8")
    got = run_main("--map-cache", str(cache))
    out = capsys.readouterr().out
    assert why in out and "; building it" in out and "updating" not in out
    assert got.coverage[0].selection is None


def test_the_cache_keeps_the_newest_few_and_an_older_entry_is_still_a_hit(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    for k in range(mc.MAP_CACHE_KEEP + 2):
        (run_main.repo / "core" / "y.py").write_text(f"Y = {k}\n", encoding="utf-8")
        run_main("--map-cache", str(cache), "--no-precheck")
    assert sorted(p.name for p in cache.iterdir() if p.name != mc.CATCHERS_FILE) == sorted(
        p.name for p in mc.map_cache_files(cache))  # 5.3 E4: the catches are stored beside the maps
    assert (cache / mc.CATCHERS_FILE).is_file()
    (run_main.repo / "core" / "y.py").write_text(f"Y = {mc.MAP_CACHE_KEEP}\n", encoding="utf-8")  # an earlier tree
    capsys.readouterr()
    assert run_main("--map-cache", str(cache), "--no-precheck").calls == []
    assert "test map reused (built " in capsys.readouterr().out
    (run_main.repo / "core" / "y.py").write_text("Y = 0\n", encoding="utf-8")  # long gone from the cache
    assert run_main("--map-cache", str(cache)).coverage[0].selection == [C]


def test_an_older_version_entry_is_never_a_base(tmp_path):
    folder = tmp_path / "cache"
    folder.mkdir()
    key = {"tree": "t2", "python": "p", "packages": {}, "deselect": [], "test_timeout": None, "setup": {}}
    (folder / mc.MAP_CACHE_NAME).write_text(json.dumps({"v": 1, "key": {**key, "tree": "t1"}, "built": "b", "flaky": [],
                                                        "ids": [], "map": mc.encode_test_map({})}), encoding="utf-8")
    assert mc.find_map_base(folder, key) is None
    assert mc.load_map_cache(folder, key)[1] == "a corrupt or partial file was ignored (ValueError)"


def test_an_entry_with_a_broken_manifest_is_ignored(tmp_path):
    folder = tmp_path / "cache"
    key = {"tree": "t2", "python": "p", "packages": {}, "deselect": [], "test_timeout": None, "setup": {}}
    mc.save_map_cache(folder, {**key, "tree": "t1"}, TEST_MAP, [], IDS, {"core/x.py": "1"})
    assert mc.find_map_base(folder, key)["manifest"] == {"core/x.py": "1"}
    data = json.loads((folder / mc.MAP_CACHE_NAME).read_text(encoding="utf-8"))
    (folder / mc.MAP_CACHE_NAME).write_text(json.dumps({**data, "manifest": ["core/x.py"]}), encoding="utf-8")
    assert mc.find_map_base(folder, key) is None


# --- a realistic model: hundreds of files, a few changed (shape only) ----------------------------------------------------
def h(*parts) -> int:
    return int(hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()[:8], 16)


def model_map(tree: dict[str, str], tests: dict[str, list[str]]) -> dict[str, dict[int, frozenset[str]]]:
    """A stand-in for per-test coverage: each test runs its own test function's line, a few lines of each file it calls
    (which lines: from that file's version), and a file whose version ends in an odd digit also calls the next file
    (so a change can make a test reach a file it never ran). A test in a file that names data.json reads it: its lines
    there follow the data's version."""
    contexts: dict[str, dict[int, set]] = {}
    for test, calls in tests.items():
        file = test.split("::")[0]
        reach = [file, *calls]
        reach += [f"core/m{(int(f[6:-3]) + 1) % 300}.py" for f in calls if int(tree[f][-1]) % 2]
        for f in reach:
            for k in range(3):
                line = 1 + h(test, f, tree.get(f, "0"), k) % 40
                if f == file and "data" in test:
                    line = 100 + h(test, tree["tests/data.json"], k) % 5
                contexts.setdefault(f, {}).setdefault(line, set()).add(test)
    return {f: {line: frozenset(t) for line, t in by.items()} for f, by in contexts.items()}


def realistic_tree():
    tree = {f"core/m{i}.py": "v0" for i in range(300)}
    tree.update({f"tests/test_m{i}.py": "v0" for i in range(120)})
    tree.update({"tests/data.json": "v0", "tests/conftest.py": "v0", "docs/progress.md": "v0"})
    tests = {}
    for i in range(120):
        for k in range(10):
            name = f"tests/test_m{i}.py::test_case[{k}-a b]" if k % 3 else f"tests/test_m{i}.py::test_{k}"
            if i == 7:
                name = f"tests/test_m7.py::test_data_{k}"
            tests[name] = [f"core/m{(i * 7 + k * 13 + j) % 300}.py" for j in range(1 + h(i, k) % 4)]
    return tree, tests


def test_the_realistic_update_equals_a_full_rebuild_and_remaps_few():
    old_tree, old_tests = realistic_tree()
    sources = {f: "def test(): pass\n" for f in old_tree if f.endswith(".py")}
    sources["tests/test_m7.py"] = "DATA = 'tests/data.json'\n"
    old_map = model_map(old_tree, old_tests)
    new_tree, new_tests = dict(old_tree), dict(old_tests)
    for f in ("core/m3.py", "core/m40.py", "core/m41.py", "core/m299.py"):
        new_tree[f] = "v1"  # odd: these now also call the next file
    new_tree["core/m100.py"] = "v2"
    del new_tests["tests/test_m9.py::test_case[4-a b]"]  # removed from its file
    new_tree["tests/test_m9.py"] = "v2"
    new_tests["tests/test_m11.py::test_renamed"] = new_tests.pop("tests/test_m11.py::test_3")
    new_tree["tests/test_m11.py"] = "v2"
    new_tests.update({"tests/test_new.py::test_one": ["core/m5.py"], "tests/test_new.py::test_two": ["core/m6.py"]})
    new_tree["tests/test_new.py"] = "v0"
    sources["tests/test_new.py"] = "def test(): pass\n"
    new_tree["tests/data.json"] = "v4"
    new_tree["docs/progress.md"] = "v9"  # a data file nobody names: changes nothing
    changed = mc.changed_files(old_tree, new_tree)
    assert mc.rebuild_reason(changed) is None
    got = mc.plan_remap(old_map, list(old_tests), changed, list(new_tests), sources, new_tree)
    fresh = model_map(new_tree, {t: new_tests[t] for t in got["remap"]})
    assert mc.merge_test_map(old_map, got["clear"], fresh) == model_map(new_tree, new_tests)
    assert 0 < len(got["remap"]) < len(new_tests) // 5  # a few, not the whole suite
    assert (got["new"], got["gone"]) == (3, 2)


# --- end to end: the tool itself on a tiny repo, the update against a full rebuild ---------------------------------------
TINY = {
    "pytest.ini": "[pytest]\ntestpaths = tests\n",
    "requirements.txt": "pytest\n",
    "core/calc.py": "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n",
    "core/neg.py": "def neg(a):\n    return -a\n",
    "core/other.py": "def hello(loud):\n    if loud:\n        return 'HI'\n    return 'hi'\n",
    "tests/conftest.py": "import sys, pathlib\nsys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'core'))\n",
    "tests/test_calc.py": "import calc\n\n\ndef test_add():\n    assert calc.add(2, 3) == 5\n\n\n"
                          "def test_mul():\n    assert calc.mul(2, 3) == 6\n",
    "tests/test_neg.py": "import neg\n\n\ndef test_neg():\n    assert neg.neg(2) == -2\n",
    "tests/data.txt": "quiet\n",
    "tests/test_other.py": "import pathlib\nimport other\n\n\ndef test_hello():\n"
                           "    loud = 'loud' in (pathlib.Path(__file__).parent / 'data.txt').read_text()\n"
                           "    assert other.hello(loud) in ('hi', 'HI')\n",
}
SHAPES = {  # name: (files to write, files to delete, the expected log)
    "a source file changed": ({"core/calc.py": TINY["core/calc.py"].replace("return a * b", "c = a * b\n    return c")},
                              [], "2 of 4 tests mapped again"),
    "a test file changed": ({"tests/test_neg.py": TINY["tests/test_neg.py"] + "    assert neg.neg(0) == 0\n"}, [],
                            "1 of 4 tests mapped again"),
    "a test added": ({"tests/test_more.py": "import calc\n\n\ndef test_more():\n    assert calc.mul(1, 1) == 1\n"}, [],
                     "1 of 5 tests mapped again"),
    "a test removed": ({"tests/test_calc.py": TINY["tests/test_calc.py"].split("\n\n\ndef test_mul")[0] + "\n"}, [],
                       "1 of 3 tests mapped again"),
    "a test file removed": ({}, ["tests/test_neg.py"], "0 of 3 tests mapped again"),
    "a data file changed": ({"tests/data.txt": "loud\n"}, [], "1 of 4 tests mapped again"),
    "a conftest changed": ({"tests/conftest.py": TINY["tests/conftest.py"] + "LOADED = True\n"}, [],
                           "(a full rebuild: tests/conftest.py changed)"),
}


def write_tree(root: Path, files: dict[str, str], delete=()) -> None:
    for name in mc.COPY_DIRS:
        (root / name).mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    for name in delete:
        (root / name).unlink()


def tool_copy(root: Path) -> Path:
    tool = root / "tool"
    (tool / "mutants").mkdir(parents=True)
    for name in ("mutation_check.py", "test_queue.py", "run_progress.py"):
        shutil.copy(ROOT / "tools" / name, tool / name)
    (root / "core").mkdir(exist_ok=True)  # 5.3 FX1: the one safe save, beside the tool as in a checkout
    shutil.copy(ROOT / "core" / "atomic_write.py", root / "core" / "atomic_write.py")
    (tool / "mutants" / "tiny.py").write_text('MUTANTS = [("core/calc.py", "return a + b", "return a - b", '
                                              '"ffe: add subtracts")]\n', encoding="utf-8")
    return tool / "mutation_check.py"


def run_tool(tool: Path, repo: Path, scratch: Path, cache: Path, *argv):
    command = [sys.executable, str(tool), str(scratch), "--repo", str(repo), "--all-tests", "--prefix", "zz-none:",
               "--jobs", "1", "--timeout", "120", "--progress-root", str(scratch.parent / "checkout"),
               "--map-cache", str(cache), *argv]
    done = children.run(command, capture_output=True, text=True, timeout=300,
                        env={**os.environ, "MC_TEST_QUEUE": "0", "MC_TEST_RECORD": "0"})
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-2000:]
    return done.stdout


def newest(cache: Path) -> dict:
    return mc.read_map_entry(cache / mc.MAP_CACHE_NAME)


@pytest.fixture(scope="module")
def tiny_base(tmp_path_factory):
    """The tiny repo and a cache holding its full map (built once for every change shape)."""
    root = tmp_path_factory.mktemp("ff-tiny")
    write_tree(root / "repo", TINY)
    tool = tool_copy(root)
    out = run_tool(tool, root / "repo", root / "s0", root / "cache", "--no-precheck")
    assert "test map cache: stored for later runs" in out
    assert len(mc.all_tests_in(newest(root / "cache")["test_map"])) == 4
    return types.SimpleNamespace(root=root, tool=tool)


@pytest.mark.timeout(600)  # two real runs of the tool on a tiny repo: seconds quiet, minutes under load
@pytest.mark.parametrize("shape", list(SHAPES))
def test_the_updated_map_equals_a_full_rebuild(tiny_base, tmp_path, shape):
    files, delete, expected = SHAPES[shape]
    repo = tmp_path / "repo"
    shutil.copytree(tiny_base.root / "repo", repo)
    write_tree(repo, files, delete)
    shutil.copytree(tiny_base.root / "cache", tmp_path / "cache")
    updated = run_tool(tiny_base.tool, repo, tmp_path / "s1", tmp_path / "cache")
    assert expected in updated, updated[-2000:]
    assert "pre-check passed" in updated  # before the update too
    run_tool(tiny_base.tool, repo, tmp_path / "s2", tmp_path / "fresh", "--no-precheck")
    got, full = newest(tmp_path / "cache"), newest(tmp_path / "fresh")
    assert got["test_map"] == full["test_map"]
    assert (got["ids"], got["flaky"], got["manifest"], got["key"]) == (full["ids"], full["flaky"], full["manifest"],
                                                                      full["key"])


@pytest.mark.timeout(300)
def test_a_tree_with_a_failing_test_stops_within_the_pre_check(tiny_base, tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(tiny_base.root / "repo", repo)
    write_tree(repo, {"tests/test_neg.py": "import neg\n\n\ndef test_neg():\n    assert neg.neg(2) == 2\n"})
    command = [sys.executable, str(tiny_base.tool), str(tmp_path / "s"), "--repo", str(repo), "--all-tests",
               "--prefix", "zz-none:", "--jobs", "2", "--timeout", "120", "--progress-root", str(tmp_path / "checkout")]
    done = children.run(command, capture_output=True, text=True, timeout=240,
                        env={**os.environ, "MC_TEST_QUEUE": "0", "MC_TEST_RECORD": "0"})
    assert done.returncode == 2, done.stdout[-2000:]
    assert "pre-check: the whole suite once" in done.stdout
    assert "the UNMUTATED copy does not pass its own tests" in done.stdout and "test_neg" in done.stdout
    assert not (tmp_path / "s" / "w0" / mc.MAP_FILE).exists()  # the coverage first pass never started


# --- the spare PC's per-run logs -----------------------------------------------------------------------------------------
LOG_A = "collected 3 items\n=========================== short test summary info ============================\n" \
        "FAILED tests/test_a.py::test_one - assert 1 == 2\n======= 1 failed, 2 passed in 1.00s =======\n"
LOG_B = "collected 3 items\n============ 3 passed in 1.00s ============\n"


def test_each_run_keeps_its_own_log_and_run_log_is_the_current_one(local, tmp_path, capsys):
    pc = FakePC(pytest_output=LOG_A, pytest_exit=1)
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    state = Path(remote.state)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    pc.pytest_output, pc.pytest_exit = LOG_B, 0
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    logs = rt.list_logs(state)
    assert len(logs) == 2 and all(rt.LOG_NAME.fullmatch(n) and n.startswith("pytest-") for n in logs)
    assert (state / "logs" / logs[0]).read_text(encoding="utf-8").endswith(LOG_B)
    assert (state / "logs" / logs[1]).read_text(encoding="utf-8").endswith(LOG_A)
    assert (state / "run.log").read_text(encoding="utf-8") == (state / "logs" / logs[0]).read_text(encoding="utf-8")
    assert rt.read_json(state / "result.json")["log"] == logs[0]
    capsys.readouterr()
    rt.cmd_status(remote)
    status = capsys.readouterr().out
    assert "run logs there, newest first (2;" in status and status.index(logs[0]) < status.index(logs[1])
    assert rt.cmd_fetch(remote, wait=False, tail=2, save=None, run=logs[1].removesuffix(".log")) == 0
    older = capsys.readouterr().out
    assert f"remote pytest run {logs[1]}: 1 failed, 2 passed (from its log" in older
    assert "  tests/test_a.py::test_one" in older and "| ======= 1 failed" in older


def test_run_log_is_copied_at_the_end_where_no_link_can_be_made(local, tmp_path, monkeypatch):
    def no_link(*a):
        raise OSError("no links here")
    monkeypatch.setattr(rt.os, "link", no_link)
    pc = FakePC(pytest_output=LOG_B)
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    state = Path(remote.state)
    own = state / "logs" / rt.list_logs(state)[0]
    assert (state / "run.log").read_text(encoding="utf-8") == own.read_text(encoding="utf-8")
    assert not os.path.samefile(state / "run.log", own)
    assert rt.current_log(state) == own  # readers use the run's own log meanwhile


def test_the_newest_ten_logs_are_kept_in_start_order(tmp_path):
    state = tmp_path / "state"
    names = [rt.start_run_log(state, kind, f"2026-12-04 10:{m:02d}:00").name
             for m, kind in enumerate(["setup", "pytest", "mutants"] * 4)]
    assert names[0] == "setup-20261204-100000.log" and names[2] == "mutants-20261204-100200.log"
    assert rt.list_logs(state) == names[::-1][:rt.KEEP_LOGS]
    assert sorted(p.name for p in (state / "logs").iterdir()) == sorted(names[-rt.KEEP_LOGS:])
    assert os.path.samefile(state / "run.log", state / "logs" / names[-1])


def test_two_runs_in_one_second_get_their_own_logs_in_order(tmp_path):
    state = tmp_path / "state"
    first = rt.start_run_log(state, "pytest", "2026-12-04 10:00:00")
    second = rt.start_run_log(state, "pytest", "2026-12-04 10:00:00")
    third = rt.start_run_log(state, "pytest", "2026-12-04 10:00:00")
    assert (first.name, second.name, third.name) == ("pytest-20261204-100000.log", "pytest-20261204-100000-2.log",
                                                     "pytest-20261204-100000-3.log")
    assert rt.list_logs(state) == [third.name, second.name, first.name]


@pytest.mark.parametrize("name", ["pytest-1.log", "../result.json", "../run.log", "pytest-20261204-100000.log.bak",
                                  "run"])
def test_fetch_run_refuses_a_name_that_is_not_a_kept_log(tmp_path, name):
    state = tmp_path / "state"
    rt.start_run_log(state, "pytest", "2026-12-04 10:00:00")
    answer = rt.agent_fetch(state, {"run": name})
    assert answer["code"] == rt.EXIT_REMOTE_ERROR and "`status` lists them" in answer["error"]
    assert rt.agent_fetch(state, {"run": "pytest-20261204-100001"})["code"] == rt.EXIT_REMOTE_ERROR  # not there


def test_run_log_left_linked_to_an_earlier_log_is_replaced_never_written_through(tmp_path):
    state = tmp_path / "state"
    old = rt.start_run_log(state, "pytest", "2026-12-04 10:00:00")
    old.write_text("the earlier run\n", encoding="utf-8")
    rt.keep_current(state, old)  # run.log is already the same file: left as the link
    assert os.path.samefile(state / "run.log", old)
    new = state / "logs" / "pytest-20261204-110000.log"  # a run whose start could not move run.log off the old one
    new.write_text("this run\n", encoding="utf-8")
    rt.keep_current(state, new)
    assert old.read_text(encoding="utf-8") == "the earlier run\n"
    assert (state / "run.log").read_text(encoding="utf-8") == "this run\n"
    assert not (state / "run.log.tmp").exists()


def test_fetch_run_says_so_when_the_answer_holds_no_log(capsys):
    remote = types.SimpleNamespace(call=lambda verb, request, **kw: {"state": "done", "result": {}})
    assert rt.cmd_fetch(remote, wait=False, tail=0, save=None, run="pytest-20261204-100000") == rt.EXIT_REMOTE_ERROR
    assert "keeps no per-run logs yet" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [["--wait"], ["--save", "x.json"]])
def test_fetch_run_goes_alone(capsys, extra):
    with pytest.raises(SystemExit):
        rt.main(["fetch", "--run", "pytest-20261204-100000", *extra])
    assert "--run reads an older run's log" in capsys.readouterr().err


def test_the_mirror_watches_the_current_runs_own_log_grow(tmp_path):
    state = tmp_path / "state"
    own = rt.start_run_log(state, "mutants", "2026-12-04 10:00:00")
    rt.write_json(state / "run.json", {"kind": "mutants", "log": own.name})
    (state / "run.log").unlink()  # even with no run.log name at all
    own.write_text("x" * 7, encoding="utf-8")
    rt.Lock(state, alive=lambda pid: True).acquire({"token": "t", "kind": "mutants", "pid": os.getpid()})
    assert rt.agent_fetch(state, {})["log_bytes"] == 7


# --- the watcher: --main-only --------------------------------------------------------------------------------------------
def test_main_only_ignores_a_dead_worktree_run(tmp_path, capsys):
    main = tmp_path / "main"
    worktree = main / ".claude" / "worktrees" / "agent-ff01" / ".mc"
    worktree.mkdir(parents=True)
    now = rp.utc_iso_ms(__import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    body = {"v": 1, "suite": "pytest", "run": "0a1b2c3d-0000-4000-8000-0000000000f1", "pid": 999999, "started": now,
            "tested": now, "moved": now, "updated": now, "scope": "focused", "total": 10, "done": 2, "failed": 0}
    (worktree / f"test-progress-{body['run']}.json").write_text(json.dumps(body), encoding="ascii")
    dead = lambda pid: False  # noqa: E731
    assert rw.find_runs([main])[0]["where"] != "main"
    assert rw.check(rw.find_runs([main]), 0, dead, 1200, None)[0] == rw.EXIT_CRASH  # seen without the flag
    assert rw.find_runs([main], main_only=True) == []
    slept = []
    clock = lambda: 1_000_000.0 + 30 * len(slept)  # noqa: E731 - each look 30 s after the last
    assert rw.watch([main], every_s=30, clock=clock, sleep=slept.append, alive=dead, busy=lambda: False,
                    main_only=True) == (rw.EXIT_ENDED, "no run found")


def test_main_only_reaches_the_watch_from_the_command_line(monkeypatch, tmp_path, capsys):
    seen = {}
    monkeypatch.setattr(rw, "watch", lambda roots, **kw: (seen.update(kw), (rw.EXIT_ENDED, "no run found"))[1])
    assert rw.main(["--main-only"], roots=[tmp_path]) == rw.EXIT_ENDED and seen["main_only"] is True
    rw.main([], roots=[tmp_path])
    assert seen["main_only"] is False
