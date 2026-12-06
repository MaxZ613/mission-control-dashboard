"""5.3 E4 items 1 and 2 (docs/briefs/s5-3-e4-test-speed.md): code that only a test's child process runs gets its real
tests in the planted-bug map, and each planted bug's selected tests run likely catchers first.

Small tidy cases for each rule, plus two runs through the real pieces: a child process measured into a copy and read
back as a map, and one planted bug run in both orders on a tiny copy (same word, the catcher found first)."""

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import children
import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("mutation_check_e4", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

pytestmark = pytest.mark.timeout(120)


# --- item 2: the order ----------------------------------------------------------------------------------------------------

SELECTED = ["tests/test_a.py::t1", "tests/test_a.py::t2", "tests/test_b.py::t1", "tests/test_c.py::t1",
            "tests/test_c.py::t2"]


def test_without_catches_or_naming_files_the_order_is_unchanged():
    assert mc.order_focused(list(SELECTED), {}, set()) == SELECTED


def test_earlier_catchers_first_most_catches_first_then_naming_files_then_the_rest():
    ranks = {"tests/test_c.py::t2": 1, "tests/test_b.py::t1": 5, "tests/test_z.py::gone": 9}
    out = mc.order_focused(list(SELECTED), ranks, {"tests/test_c.py"})
    assert out == ["tests/test_b.py::t1", "tests/test_c.py::t2", "tests/test_c.py::t1", "tests/test_a.py::t1",
                   "tests/test_a.py::t2"]
    assert sorted(out) == sorted(SELECTED)  # the same tests: only the order moves


def test_a_whole_file_entry_counts_by_its_tests_catches_and_as_a_naming_file():
    focused = ["tests/test_a.py::t1", "tests/test_b.py", "tests/test_c.py"]
    assert mc.order_focused(focused, {"tests/test_c.py::x": 2}, {"tests/test_b.py"}) == \
        ["tests/test_c.py", "tests/test_b.py", "tests/test_a.py::t1"]


def test_none_and_empty_selections_stay_as_they_are():
    assert mc.order_focused(None, {"tests/test_a.py::t1": 1}) is None
    assert mc.order_focused([], {"tests/test_a.py::t1": 1}) == []


def test_catchers_count_only_a_selections_own_catches():
    c = mc.Catchers()
    c.add_result({"outcome": "caught", "file": "core/x.py", "phases": "focused",
                  "detail": "1 failed in 2s [first failure: tests/test_x.py::test_a[1]]"})
    c.add_result({"outcome": "caught", "file": "core/x.py",  # a carried log line: no phases
                  "detail": "1 failed, 3 passed in 9s [first failure: tests/test_x.py::test_a[1]]"})
    for skipped in ({"outcome": "caught", "file": "core/x.py", "phases": "focused hung (exit None)+full",
                     "detail": "1 failed [first failure: tests/test_budget.py::test_slow]"},  # the whole suite's catch
                    {"outcome": "caught", "file": "core/x.py", "phases": "focused+rerun focused",
                     "detail": "1 failed [first failure: tests/test_flaky.py::t]"},
                    {"outcome": "hung", "file": "core/x.py", "detail": "no result after 900s"},
                    {"outcome": "caught", "file": "core/x.py", "detail": "1 failed in 2s"},  # no test named
                    {"outcome": "caught", "detail": "[first failure: tests/test_x.py::t]"}):  # no file
        c.add_result(skipped)
    c.add("core\\x.py", "tests/test_x.py")  # not a test id
    assert c.ranks("core/x.py") == {"tests/test_x.py::test_a[1]": 2}


def test_catchers_are_stored_beside_the_maps_and_read_back(tmp_path):
    c = mc.Catchers()
    for k in range(mc.CATCHERS_KEEP + 5):
        for _ in range(k + 1):
            c.add("core/x.py", f"tests/test_x.py::t{k:02d}")
    c.save(tmp_path)
    back = mc.Catchers.load(tmp_path)
    kept = back.ranks("core/x.py")
    assert len(kept) == mc.CATCHERS_KEEP and min(kept.values()) == 6  # the ones with most catches are kept
    assert mc.Catchers.load(None).counts == {} and mc.Catchers.load(tmp_path / "none").counts == {}


@pytest.mark.parametrize("text", ["not json", "[]", json.dumps({"v": 2, "files": {}}),
                                  json.dumps({"v": 1, "files": {"core/x.py": {"tests/t.py::a": "3"}}}),
                                  json.dumps({"v": 1, "files": {"core/x.py": ["a"]}})])
def test_a_bad_catchers_file_only_loses_the_order(tmp_path, text):
    (tmp_path / mc.CATCHERS_FILE).write_text(text, encoding="utf-8")
    assert mc.Catchers.load(tmp_path).ranks("core/x.py") == {}


def test_the_test_files_that_name_a_module():
    sources = {
        "tests/test_dotted.py": "from core.agents.loops import check\n",
        "tests/test_from.py": "from core.agents import presence, loops\n",
        "tests/test_import.py": "import os\nimport loops\n",
        "tests/test_loops_c4.py": "x = 1\n",  # named after it
        "tests/test_file.py": "TOOL = 'core/agents/loops.py'\n",  # its file name (referencing_tests' rule)
        "tests/test_other.py": "from core.agents import loopsy\nimport core.agents.loops_extra\nloops = 1\n",
        "tests/test_loopsy.py": "",
    }
    assert mc.naming_test_files("core/agents/loops.py", sources) == {
        "tests/test_dotted.py", "tests/test_from.py", "tests/test_import.py", "tests/test_loops_c4.py",
        "tests/test_file.py"}
    assert mc.naming_test_files("server.py", {"tests/test_s.py": "import server\n", "tests/test_d.py":
                                              "import demo_server\n"}) == {"tests/test_s.py"}


CORE = "def double(x):\n    return x * 2\n"
EARLY = "from core import double\n\n" + "".join(f"def test_ok_{k}():\n    assert double(0) == 0\n" for k in range(5))
LATE = "from core import double\n\ndef test_catches():\n    assert double(3) == 6\n"


def tiny_copy(tmp_path):
    work = tmp_path / "copy"
    (work / "tests").mkdir(parents=True)
    (work / "core.py").write_text(CORE, encoding="utf-8")
    (work / "tests" / "test_early.py").write_text(EARLY, encoding="utf-8")
    (work / "tests" / "test_zlate.py").write_text(LATE, encoding="utf-8")
    (work / "pytest.ini").write_text("[pytest]\ntestpaths = tests\npythonpath = .\n", encoding="utf-8")
    return work


def test_one_planted_bug_in_both_orders_same_word_and_the_catcher_runs_first(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_TEST_QUEUE", "0")
    work = tiny_copy(tmp_path)
    ids = [f"tests/test_early.py::test_ok_{k}" for k in range(5)] + ["tests/test_zlate.py::test_catches"]
    # one more test elsewhere in the map: a selection of every test would run the whole suite at once instead
    test_map = {"core.py": {2: frozenset(ids)}, "other.py": {1: frozenset({"tests/test_early.py::test_ok_0x"})}}
    files = ["tests/test_early.py", "tests/test_zlate.py"]
    order = mc.collection_order(ids)
    mutant = ("core.py", "return x * 2", "return x * 3", "e4 test: doubles by three")
    old = mc.run_mutant(work, mutant, 60, [], test_map, files, mc.all_tests_in(test_map), {}, order)
    catchers = mc.Catchers({"core.py": {"tests/test_zlate.py::test_catches": 1}})
    new = mc.run_mutant(work, mutant, 60, [], test_map, files, mc.all_tests_in(test_map), {}, order,
                        catchers=catchers, naming={})
    assert old["outcome"] == new["outcome"] == "caught" and old["phases"] == new["phases"] == "focused"
    assert "5 passed" in old["detail"]  # the whole suite's order ran the five others first
    assert new["detail"].startswith("1 failed in")  # the catcher alone
    assert catchers.ranks("core.py") == {"tests/test_zlate.py::test_catches": 2}  # this catch added
    assert (work / "core.py").read_text(encoding="utf-8") == CORE  # restored


def test_the_suite_order_flag_and_the_catchers_file_are_wired_into_main():
    text = (ROOT / "tools" / "mutation_check.py").read_text(encoding="utf-8")
    main = text[text.index("def main()"):]
    assert '"--suite-order"' in main and "seed_catchers(" in main and "catchers.save(" in main
    assert "flaky_set, catchers, naming)" in main


# --- item 1: children in the map --------------------------------------------------------------------------------------------

def test_without_the_variable_a_child_env_is_untouched(monkeypatch):
    monkeypatch.delenv(children.ENV_COV_CHILDREN, raising=False)
    env = {"A": "1"}
    assert children.coverage_env([sys.executable, "x.py"], env) is env
    assert children.coverage_env([sys.executable, "x.py"], None) is None


def test_a_python_child_gets_the_coverage_start_and_its_test_as_context(monkeypatch):
    monkeypatch.setenv(children.ENV_COV_CHILDREN, "C:/scratch/child-coverage/children.coveragerc")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_x.py::test_a[p (1)] (call)")
    env = children.coverage_env([sys.executable, "-I", "tools/thing.py"], {"KEEP": "1", children.ENV_COV_CHILDREN: "x"})
    assert env["KEEP"] == "1" and children.ENV_COV_CHILDREN not in env
    assert env["COVERAGE_PROCESS_START"] == "C:/scratch/child-coverage/children.coveragerc"
    assert env[children.ENV_COV_CONTEXT] == "tests/test_x.py::test_a[p (1)]|call"
    inherited = children.coverage_env(["python", "-m", "tools.demo"], None)  # env None: this process's, plus the start
    assert inherited["COVERAGE_PROCESS_START"] and inherited.get("PATH") == os.environ.get("PATH")


@pytest.mark.parametrize("argv", [["git", "status"], ["cmd", "/c", "echo"], [sys.executable, "-m", "pytest", "-q"],
                                  [sys.executable, "-X", "utf8", "-m", "pytest"], ["pytest", "tests"]])
def test_a_pytest_child_or_a_non_python_child_is_left_alone(monkeypatch, argv):
    monkeypatch.setenv(children.ENV_COV_CHILDREN, "rc")
    env = {"A": "1"}
    assert children.coverage_env(argv, env) is env


TOOL = "import sys\n\ndef main():\n    print('ran')\n    return 0\n\nif __name__ == '__main__':\n    sys.exit(main())\n"


def test_a_childs_lines_map_to_the_test_that_started_it(tmp_path, monkeypatch):
    """The real pieces: the config mutation_check writes, the child started through `children` with the coverage hook
    on, and read_coverage_map merging the child's data with the first pass's."""
    work = tmp_path / "copy"
    (work / "tools").mkdir(parents=True)
    (work / "tools" / "tool.py").write_text(TOOL, encoding="utf-8")
    folder = tmp_path / mc.CHILD_COV_DIR
    rc = mc.child_coverage_config(folder, work)
    assert "${MC_COV_CONTEXT}" in rc.read_text(encoding="utf-8")
    monkeypatch.setenv(children.ENV_COV_CHILDREN, str(rc))
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_tool.py::test_main_prints (call)")
    done = children.run([sys.executable, "-I", str(work / "tools" / "tool.py")], capture_output=True, timeout=60)
    assert done.returncode == 0 and b"ran" in done.stdout
    extra = mc.child_data_files(folder)
    assert len(extra) == 1
    from coverage import CoverageData

    empty = tmp_path / ".coverage.first"  # the first pass's own data (here: nothing measured in-process)
    CoverageData(basename=str(empty)).write()
    test_map = mc.read_coverage_map(empty, work, extra)
    assert test_map["tools/tool.py"][4] == frozenset({"tests/test_tool.py::test_main_prints"})  # print('ran')
    mc.clear_child_data(folder)
    assert mc.child_data_files(folder) == []


CHILD_TEST = ("import sys\nfrom pathlib import Path\n\nimport children\n\n\ndef test_main_prints():\n"
              "    tool = Path(__file__).resolve().parents[1] / 'tools' / 'tool.py'\n"
              "    done = children.run([sys.executable, '-I', str(tool)], capture_output=True, timeout=60)\n"
              "    assert done.returncode == 0 and b'ran' in done.stdout\n")


def test_the_real_first_pass_maps_a_childs_lines_with_branch_coverage_and_the_maps_own_data_file(tmp_path):
    """Review 1: the first pass as main runs it (pytest-cov, COVERAGE_FILE set, a .coveragerc with branch = True).
    The child's data must land beside the copy, not in it, and the run must pass (it ended in INTERNALERROR before)."""
    work = tmp_path / "copy"
    (work / "tools").mkdir(parents=True)
    (work / "tests").mkdir()
    (work / "tools" / "tool.py").write_text(TOOL, encoding="utf-8")
    (work / "tests" / "children.py").write_text((ROOT / "tests" / "children.py").read_text(encoding="utf-8"),
                                                encoding="utf-8")
    (work / "tests" / "test_tool.py").write_text(CHILD_TEST, encoding="utf-8")
    (work / "pytest.ini").write_text("[pytest]\ntestpaths = tests\npythonpath = . tests\n", encoding="utf-8")
    (work / ".coveragerc").write_text("[run]\nbranch = True\nsource =\n    tools\n", encoding="utf-8")
    folder = tmp_path / mc.CHILD_COV_DIR
    env = {**os.environ, "COVERAGE_FILE": str(work / mc.MAP_FILE), "COVERAGE_CORE": "ctrace",
           "MC_COV_CHILDREN": str(mc.child_coverage_config(folder, work))}
    cov_args = ["--cov=.", "--cov-context=test", "--cov-report=", "--cov-fail-under=0"]
    outcome, detail, flaky = mc.first_pass(work, 100, [], cov_args, env)
    assert (outcome, flaky) == ("survived", []), detail
    extra = mc.child_data_files(folder)
    assert len(extra) == 1 and not list(work.glob(mc.MAP_FILE + ".*"))  # beside the copy; nothing left inside it
    test_map = mc.read_coverage_map(work / mc.MAP_FILE, work, extra)
    assert test_map["tools/tool.py"][4] == frozenset({"tests/test_tool.py::test_main_prints"})  # print('ran')


def test_a_cut_short_child_file_is_skipped_but_the_first_pass_file_must_read(tmp_path):
    from coverage import CoverageData

    first = tmp_path / ".coverage.first"
    CoverageData(basename=str(first)).write()
    bad = tmp_path / ".coverage.children.host.1.x"
    bad.write_bytes(b"not a database")
    assert mc.read_coverage_map(first, tmp_path, [bad]) == {}
    with pytest.raises(Exception):
        mc.read_coverage_map(bad, tmp_path)


def test_mutant_runs_never_pass_a_measuring_start_on_but_the_first_pass_does(tmp_path, monkeypatch):
    seen = []

    def fake_run(command, cwd, capture_output, text, timeout, env):
        seen.append(env)
        return subprocess.CompletedProcess(command, 0, "1 passed\n", "")

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    monkeypatch.setenv("COVERAGE_PROCESS_START", "inherited.rc")
    monkeypatch.setenv("MC_COV_CONTEXT", "tests/x.py::t|call")
    mc.run_pytest(tmp_path, 10, [])
    mc.run_pytest(tmp_path, 10, [], env={**os.environ, "MC_COV_CHILDREN": "map.rc"})
    plain, first = seen
    assert not {"COVERAGE_PROCESS_START", "MC_COV_CONTEXT", "MC_COV_CHILDREN"} & set(plain)
    assert first["MC_COV_CHILDREN"] == "map.rc" and "COVERAGE_PROCESS_START" not in first
    assert plain["MC_TEST_RECORD"] == first["MC_TEST_RECORD"] == "0"


def test_the_map_cache_version_moved_so_older_maps_without_children_are_rebuilt():
    assert mc.MAP_CACHE_VERSION == 3


def test_the_first_pass_env_names_the_childrens_config_beside_the_copy():
    text = (ROOT / "tools" / "mutation_check.py").read_text(encoding="utf-8")
    main = text[text.index("def main()"):]
    assert 'env["MC_COV_CHILDREN"] = str(child_coverage_config(child_cov, workdirs[0]))' in main
    assert main.count("child_data_files(child_cov)") == 2 and main.count("clear_child_data(child_cov)") == 3


# --- review of the planted bugs: the decisions each needs a test for ------------------------------------------------------

CARRIED = [{"label": "l1", "file": "core/x.py", "outcome": "caught", "carried": True,
            "detail": "1 failed in 1s [first failure: tests/test_x.py::b]"},
           {"label": "l2", "file": "core/y.py", "outcome": "hung", "carried": True, "detail": "no result"}]


def test_the_starting_catches_are_the_stored_ones_or_without_a_file_the_carried_results(tmp_path):
    """Review 8: a --resume carries results whose catches the file already holds: never both."""
    seeded = mc.seed_catchers(tmp_path, CARRIED)  # nothing stored yet: the carried results
    assert seeded.ranks("core/x.py") == {"tests/test_x.py::b": 1} and seeded.ranks("core/y.py") == {}
    seeded.save(tmp_path)  # they were in no file: now they are
    assert mc.Catchers.load(tmp_path).ranks("core/x.py") == {"tests/test_x.py::b": 1}
    resumed = mc.seed_catchers(tmp_path, CARRIED)  # the restart: the file, not the file plus the carried again
    assert resumed.ranks("core/x.py") == {"tests/test_x.py::b": 1}


def test_save_adds_only_this_runs_catches_to_the_file_as_it_is_then(tmp_path):
    """Review 8: two runs sharing the folder (shards on one PC) keep each other's catches; a second save adds nothing."""
    first = mc.Catchers.load(tmp_path)
    first.add("core/x.py", "tests/test_x.py::a")
    first.add("core/x.py", "tests/test_x.py::a")
    first.save(tmp_path)
    run, other = mc.Catchers.load(tmp_path), mc.Catchers.load(tmp_path)
    run.add("core/x.py", "tests/test_x.py::b")
    other.add("core/x.py", "tests/test_x.py::c")
    other.save(tmp_path)
    run.save(tmp_path)
    run.save(tmp_path)
    assert mc.Catchers.load(tmp_path).ranks("core/x.py") == {"tests/test_x.py::a": 2, "tests/test_x.py::b": 1,
                                                             "tests/test_x.py::c": 1}


def test_a_catch_the_whole_suite_made_moves_no_test_up(tmp_path, monkeypatch):
    """Phase 1 (the selected tests) passes, the whole suite catches: the catcher was never in the selection."""
    monkeypatch.setenv("MC_TEST_QUEUE", "0")
    work = tiny_copy(tmp_path)
    early = [f"tests/test_early.py::test_ok_{k}" for k in range(5)]
    test_map = {"core.py": {2: frozenset(early), 1: frozenset({"tests/test_zlate.py::test_catches"})}}
    files = ["tests/test_early.py", "tests/test_zlate.py"]
    catchers = mc.Catchers()
    mutant = ("core.py", "return x * 2", "return x * 3", "e4 test: doubles by three")
    result = mc.run_mutant(work, mutant, 60, [], test_map, files, mc.all_tests_in(test_map), {},
                           mc.collection_order(early + ["tests/test_zlate.py::test_catches"]), catchers=catchers,
                           naming={})
    assert (result["outcome"], result["phases"]) == ("caught", "focused+full")
    assert catchers.counts == {}


def test_a_line_keeps_the_first_passs_tests_and_adds_the_childrens(tmp_path):
    from coverage import CoverageData

    work = tmp_path / "copy"
    (work / "tools").mkdir(parents=True)
    tool = work / "tools" / "tool.py"
    tool.write_text(TOOL, encoding="utf-8")
    first, child = tmp_path / ".coverage.first", tmp_path / ".coverage.children.h.1.x"
    for path, context in ((first, "tests/test_a.py::in_process|run"), (child, "tests/test_b.py::by_child|run")):
        data = CoverageData(basename=str(path))
        data.set_context(context)
        data.add_lines({str(tool): [4]})
        data.write()
        data.close(force=True)
    test_map = mc.read_coverage_map(first, work, [child])
    assert test_map["tools/tool.py"][4] == frozenset({"tests/test_a.py::in_process", "tests/test_b.py::by_child"})


def test_an_inherited_map_variable_never_reaches_a_planted_bugs_run(tmp_path, monkeypatch):
    seen = []

    def fake_run(command, **kw):
        seen.append(kw["env"])
        return subprocess.CompletedProcess(command, 0, "1 passed\n", "")

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    monkeypatch.setenv("MC_COV_CHILDREN", "an-outer-run.rc")  # this tool itself started under an outer map's first pass
    mc.run_pytest(tmp_path, 10, [])
    assert "MC_COV_CHILDREN" not in seen[0]


def test_labels_runs_a_named_sample_and_refuses_an_unknown_label(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mc, "MUTANTS", [("f.py", "o", "n", "e4: one"), ("f.py", "o2", "n2", "e4: two"),
                                        ("f.py", "o3", "n3", "x: three")])
    names = tmp_path / "labels.txt"
    names.write_text("# a sample\n\ne4: two\nx: three\n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["mutation_check.py", "--list", "--labels", str(names)])
    assert mc.main() == 0
    assert capsys.readouterr().out.splitlines() == ["e4: two", "x: three", "2 mutants"]
    monkeypatch.setattr("sys.argv", ["mutation_check.py", "--list", "--labels", str(names), "--prefix", "e4:"])
    assert mc.main() == 0
    assert capsys.readouterr().out.splitlines() == ["e4: two", "1 mutants"]  # both must hold
    names.write_text("e4: gone\n", encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["mutation_check.py", "--list", "--labels", str(names)])
    with pytest.raises(SystemExit):
        mc.main()
    assert "not in the list" in capsys.readouterr().err


def test_mutation_check_asks_the_queue_for_its_workers_cores():
    text = (ROOT / "tools" / "mutation_check.py").read_text(encoding="utf-8")
    assert 'test_queue.acquire("mutation_check", start=REPO, cores=max(1, args.jobs))' in text
