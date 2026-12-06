"""Targeted test selection in tools/mutation_check.py: which tests a mutant runs first, and that a
mutant is only ever reported "survived" after the whole suite passed (the --full outcome)."""

import importlib.util
import re
import subprocess
import types
from pathlib import Path

import children
import pytest
from _needs import missing
from coverage import CoverageData
from helpers import ROOT

spec = importlib.util.spec_from_file_location("mutation_check", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

FILES = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
A1, A2, B1, C1 = "tests/test_a.py::t1", "tests/test_a.py::t2[x-1]", "tests/test_b.py::t1", "tests/test_c.py::t1"


@pytest.mark.parametrize("context, expected", [
    ("tests/test_a.py::test_x|run", "tests/test_a.py::test_x"),
    ("tests/test_a.py::test_x[1-a::b|c]|setup", "tests/test_a.py::test_x[1-a::b|c]"),  # only the last | is pytest-cov's
    ("tests/test_a.py::TestK::test_y|teardown", "tests/test_a.py::TestK::test_y"),
    ("tests\\test_a.py::test_x[a\\b]|run", "tests/test_a.py::test_x[a\\b]"),  # only the path part is normalised
    ("", None),  # import / collection time: no test
    ("tests/test_a.py|run", None),  # not a test node
])
def test_context_node(context, expected):
    assert mc.context_node(context) == expected


def test_build_test_map_keeps_tests_and_drops_import_only_lines():
    test_map = mc.build_test_map({
        "core\\x.py": {1: [""], 2: ["", f"{A1}|run", f"{A1}|setup", f"{A2}|run"], 3: [f"{B1}|setup"]},
        "core/only_imported.py": {1: [""]},
    })
    assert test_map == {"core/x.py": {2: frozenset({A1, A2}), 3: frozenset({B1})}}
    assert mc.all_tests_in(test_map) == {A1, A2, B1}


def test_read_coverage_map_reads_real_coverage_contexts(tmp_path):
    work = tmp_path / "w"
    (work / "core").mkdir(parents=True)
    source = work / "core" / "x.py"
    source.write_text("a = 1\nb = 2\n")
    data = CoverageData(basename=str(tmp_path / ".cov"))
    for context, lines in [("", [1]), (f"{A1}|run", [1, 2]), (f"{B1}|run", [2])]:
        data.set_context(context)
        data.add_lines({str(source): lines})
        data.add_lines({str(tmp_path / "outside.py"): lines})  # not in the copy: ignored
    data.write()
    assert mc.read_coverage_map(tmp_path / ".cov", work) == {"core/x.py": {1: frozenset({A1}), 2: frozenset({A1, B1})}}


@pytest.mark.parametrize("old, expected", [
    ("two", {2}),
    ("two\nthree", {2, 3}),
    ("wo\nth", {2, 3}),  # a piece that starts and ends mid-line
    ("\nthree\n", {2, 3, 4}),
    (("one", "four"), {1, 4}),
    (("one", "not there"), {1}),  # a later piece that only exists after an earlier edit
    ("not there", set()),
])
def test_mutated_lines(old, expected):
    assert mc.mutated_lines("one\ntwo\nthree\nfour\n", old) == expected


MAP = {
    "core/x.py": {10: frozenset({A1}), 11: frozenset({B1, A2}), 20: frozenset({A1})},
    "core/stale.py": {1: frozenset({"tests/test_gone.py::t"})},
    "tests/conftest.py": {5: frozenset({A1, A2, B1, C1})},
    "tests/helpers.py": {3: frozenset({A1, C1})},
}


@pytest.mark.parametrize("file, lines, expected", [
    ("core/x.py", {10}, [A1]),
    ("core/x.py", {10, 11}, [A1, A2, B1]),
    ("core/x.py", {10, 99}, [A1]),  # unmeasured lines (comments) add nothing
    ("core/x.py", {99}, [A1, A2, B1]),  # no test ran the lines: every test that ran the file
    ("core/x.py", set(), [A1, A2, B1]),
    ("core\\x.py", {11}, [A2, B1]),
    ("tests/test_c.py", {1}, ["tests/test_c.py"]),  # a mutated test file runs itself first
    ("tests/helpers.py", {3}, [A1, C1]),
    ("core/unknown.py", {1}, None),  # nothing known: the whole suite
    ("core/stale.py", {1}, None),  # only tests that are no longer collected
    ("tests/conftest.py", {5}, None),  # every test: no point in two phases
])
def test_select_tests(file, lines, expected):
    assert mc.select_tests(file, lines, MAP, FILES) == expected
    assert mc.select_tests(file, lines, MAP, FILES, mc.all_tests_in(MAP)) == expected


@pytest.mark.parametrize("file, expected", [
    ("tools/demo_server.py", ["tests/test_demo.py"]),
    ("server.py", ["tests/test_main.py", "tests/test_runpy.py"]),  # 'demo_server.py' and 'my-server.py' are not 'server.py'
    ("core/cache.py", []),
])
def test_referencing_tests_finds_the_files_that_name_a_script(file, expected):
    sources = {
        "tests/test_demo.py": 'subprocess.Popen([sys.executable, str(ROOT / "tools" / "demo_server.py")])',
        "tests/test_main.py": "the real __main__ of server.py runs in a subprocess",
        "tests/test_runpy.py": 'runpy.run_path(str(ROOT / "server.py"))',
        "tests/test_other.py": "my-server.py, myserver.py, server.pyc? no: server_py",
    }
    assert mc.referencing_tests(file, sources) == expected


@pytest.mark.parametrize("file, lines, referencing, expected", [
    # the demo mutant: a line only the subprocess runs -> the in-process tests of the file plus the files that launch it
    ("tests/helpers.py", {99}, ["tests/test_b.py"], [A1, "tests/test_b.py", C1]),
    ("core/x.py", {99}, ["tests/test_a.py"], ["tests/test_a.py", B1]),  # a whole file replaces its own ids: each test runs once
    ("core/x.py", {99}, ["tests/test_gone.py"], [A1, A2, B1]),  # a file that is no longer collected adds nothing
    ("core/x.py", {99}, ["tests/test_c.py"], None),  # together that is every test: the whole suite at once
    ("core/x.py", {99}, FILES, None),
    ("core/x.py", {10}, ["tests/test_c.py"], [A1]),  # a line some in-process test ran: coverage is enough
])
def test_select_tests_adds_the_referencing_files_when_no_test_ran_the_lines(file, lines, referencing, expected):
    assert mc.select_tests(file, lines, MAP, FILES, None, referencing) == expected


def test_select_tests_for_a_file_coverage_never_saw_uses_the_referencing_files():
    assert mc.select_tests("tools/script.py", {1}, MAP, FILES, None, ["tests/test_b.py"]) == ["tests/test_b.py"]


def test_schedule_starts_the_known_survivors_first_and_keeps_every_mutant_once(monkeypatch):
    monkeypatch.setattr(mc, "EQUIVALENT", {"slow b": "", "slow d": ""})
    mutants = [("f", "o", "n", label) for label in ["a", "slow b", "c", "slow d", "e"]]
    assert mc.schedule(mutants) == [1, 3, 0, 2, 4]


def test_list_test_files(tmp_path):
    for name in ["tests/test_b.py", "tests/a_test.py", "tests/sub/test_c.py", "tests/helpers.py", "tests/conftest.py"]:
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("")
    assert mc.list_test_files(tmp_path) == ["tests/a_test.py", "tests/sub/test_c.py", "tests/test_b.py"]


class FakePytest:
    """Stands in for run_pytest: each call pops the next (outcome, exit code) and records its arguments,
    with an @selection file replaced by the ids it held at call time."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []
        self.options = []  # (cov_args, env, stop_first) of each call

    def __call__(self, workdir, timeout, extra_args, cov_args=None, env=None, stop_first=True, failed=None):
        args = [("@", Path(a[1:]).read_text(encoding="utf-8").splitlines()) if a.startswith("@") else a
                for a in extra_args]
        self.calls.append((args, timeout))
        self.options.append((cov_args, env, stop_first))
        outcome, code, *ids = self.results.pop(0)  # (outcome, exit code[, the failing ids pytest would name])
        if failed is not None and ids:
            failed.extend(ids[0])
        return outcome, f"detail {len(self.calls)}", code


FOCUSED = [B1, "tests/test_c.py::t[ 80]"]
SEL = ("@", FOCUSED)


@pytest.mark.parametrize("focused, results, expected, runs", [
    (None, [("caught", 1)], ("caught", "detail 1", "full"), [["-k", "z"]]),
    (None, [("survived", 0)], ("survived", "detail 1", "full"), [["-k", "z"]]),
    (None, [("hung", None)], ("hung", "detail 1", "full"), [["-k", "z"]]),
    (FOCUSED, [("caught", 1)], ("caught", "detail 1", "focused"), [["-k", "z", SEL]]),
    (FOCUSED, [("caught", 2)], ("caught", "detail 1", "focused"), [["-k", "z", SEL]]),  # collection error: caught, as in a full run
    (FOCUSED, [("survived", 0), ("caught", 1)], ("caught", "detail 2", "focused+full"), [["-k", "z", SEL], ["-k", "z"]]),
    (FOCUSED, [("survived", 0), ("survived", 0)], ("survived", "detail 2", "focused+full"), [["-k", "z", SEL], ["-k", "z"]]),
    (FOCUSED, [("survived", 0), ("hung", None)], ("hung", "detail 2", "focused+full"), [["-k", "z", SEL], ["-k", "z"]]),
    # not a test failure (hung; internal error; a test id not found; nothing collected): the whole suite decides
    (FOCUSED, [("hung", None), ("caught", 1)], ("caught", "detail 2", "focused hung (exit None)+full"),
     [["-k", "z", SEL], ["-k", "z"]]),
    (FOCUSED, [("caught", 3), ("survived", 0)], ("survived", "detail 2", "focused caught (exit 3)+full"),
     [["-k", "z", SEL], ["-k", "z"]]),
    (FOCUSED, [("caught", 4), ("survived", 0)], ("survived", "detail 2", "focused caught (exit 4)+full"),
     [["-k", "z", SEL], ["-k", "z"]]),
    (FOCUSED, [("caught", 5), ("caught", 1)], ("caught", "detail 2", "focused caught (exit 5)+full"),
     [["-k", "z", SEL], ["-k", "z"]]),
])
def test_run_selected_reports_a_focused_failure_or_else_what_the_whole_suite_says(
        monkeypatch, tmp_path, focused, results, expected, runs):
    fake = FakePytest(*results)
    monkeypatch.setattr(mc, "run_pytest", fake)
    assert mc.run_selected(tmp_path, 100, focused, ["-k", "z"]) == expected
    assert [args for args, _ in fake.calls] == runs
    assert [timeout for _, timeout in fake.calls] == [100] * len(runs)  # the whole suite always gets the whole timeout
    assert not (tmp_path / mc.SELECTION_FILE).exists()  # no stray file left in the copy
    if expected[0] != "caught" or expected[2] != "focused":  # anything but a focused failure: the whole suite decided
        assert fake.calls[-1][0] == ["-k", "z"]


def test_run_selected_removes_the_selection_file_even_if_pytest_cannot_be_started(monkeypatch, tmp_path):
    def broken(*args, **kwargs):
        raise OSError("no python")

    monkeypatch.setattr(mc, "run_pytest", broken)
    with pytest.raises(OSError):
        mc.run_selected(tmp_path, 100, [B1], [])
    assert not (tmp_path / mc.SELECTION_FILE).exists()


def test_selection_runs_in_the_whole_suites_order():
    order = mc.collection_order(["tests/test_b.py::t1", "tests/test_a.py::t2[x-1]", "tests/test_a.py::t1",
                                 "tests/test_c.py::t1"])
    assert mc.select_tests("core/x.py", {10, 11}, MAP, FILES, None, (), order) == [B1, A2, A1]
    # a whole file sorts where its first test runs; an id the collection did not list goes last
    assert mc.select_tests("tests/helpers.py", {99}, MAP, FILES, None, ["tests/test_b.py"], order) == \
        ["tests/test_b.py", A1, C1]
    late = {**MAP, "core/y.py": {1: frozenset({"tests/test_a.py::new", A1})}}
    assert mc.select_tests("core/y.py", {1}, late, FILES, None, (), order) == [A1, "tests/test_a.py::new"]


def test_the_real_pytest_reads_the_selection_file_in_order(tmp_path, monkeypatch):
    """End to end on a tiny suite: the real collection order, the @file form with a parametrized id holding
    a space, -x, the fall-through to the whole suite, and the exit code a missing test id gives."""
    # the tool's own subprocess.run, but through children.run: these nested pytest runs die with this one too
    monkeypatch.setattr(mc, "subprocess", types.SimpleNamespace(**{**vars(subprocess), "run": children.run}))
    (tmp_path / "tests").mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    (tmp_path / "tests" / "test_s.py").write_text(
        "import pytest\n\nseen = []\n\ndef test_z_first():\n    seen.append('z')\n\n"
        "@pytest.mark.parametrize('v', [' 80', 'b'])\ndef test_p(v):\n    assert v != 'b'\n\n"
        "def test_a_last():\n    assert seen == ['z']  # passes only if test_z_first ran before it\n\n"
        "def test_bad():\n    assert False\n")
    ids = mc.collect_ids(tmp_path, 120)
    assert ids == ["tests/test_s.py::test_z_first", "tests/test_s.py::test_p[ 80]", "tests/test_s.py::test_p[b]",
                   "tests/test_s.py::test_a_last", "tests/test_s.py::test_bad"]
    test_map = {"core/x.py": {1: frozenset({"tests/test_s.py::test_a_last", "tests/test_s.py::test_z_first",
                                            "tests/test_s.py::test_p[ 80]"})}}
    focused = mc.select_tests("core/x.py", {1}, test_map, ["tests/test_s.py"], frozenset(ids), (),
                              mc.collection_order(ids))
    assert focused == ["tests/test_s.py::test_z_first", "tests/test_s.py::test_p[ 80]", "tests/test_s.py::test_a_last"]
    selection = tmp_path / mc.SELECTION_FILE
    selection.write_text("".join(f"{t}\n" for t in focused), encoding="utf-8")
    assert mc.run_pytest(tmp_path, 120, [f"@{selection}"])[0::2] == ("survived", 0)  # in order, so test_a_last passes
    outcome, detail, phases = mc.run_selected(tmp_path, 120, focused, [])
    assert (outcome, phases) == ("caught", "focused+full")  # the selection passed, so the whole suite ran
    assert detail.startswith("1 failed, 2 passed")  # and -x stopped it at test_p[b]
    assert detail.endswith(" [first failure: tests/test_s.py::test_p[b]]")  # (A8) named, so a flake can be told apart
    selection.write_text("tests/test_s.py::no_such_test\n", encoding="utf-8")
    assert mc.run_pytest(tmp_path, 120, [f"@{selection}"])[2] == 4


# --- MB: the first pass on the unmutated copy (docs/briefs/s5-2-mutation-baseline.md) ----------------------------------
SUMMARY = "=========================== short test summary info ============================"


@pytest.mark.parametrize("lines, expected", [
    ([SUMMARY, "FAILED tests/test_a.py::t1 - assert 1 == 2", "ERROR tests/test_b.py::t1 - OSError",
      "FAILED tests/test_a.py::t1"], [A1, B1]),  # a test that fails and errors in teardown is retried once
    ([SUMMARY, "FAILED tests/test_c.py::t[ 80] - x", "SKIPPED [1] tests/test_a.py:3: no", "1 failed, 2 passed in 1s"],
     ["tests/test_c.py::t[ 80]"]),  # a parametrized id with a space; skips and the count line are not failures
    ([SUMMARY, "ERROR tests/test_a.py - ImportError"], ["tests/test_a.py"]),  # a collection error names a file
    ([SUMMARY, "FAILED", "FAILEDX tests/test_a.py::t1", "XFAIL tests/test_a.py::t1"], []),
    # (review 1) the failures section above the summary: a captured log record and a printed line are not failures
    (["------------------------------ Captured log call -------------------------------",
      "ERROR    core.x:test_l.py:5 proc failed",
      "----------------------------- Captured stdout call -----------------------------",
      "FAILED to spawn tests/foo.py::bar", SUMMARY, "FAILED tests/test_a.py::t1 - x"], [A1]),
    (["FAILED tests/test_a.py::t1 - x"], []),  # no summary (a killed run): nothing is a known failure
])
def test_failing_ids_reads_the_short_summary(lines, expected):
    assert mc.failing_ids(lines) == expected


COV = ["--cov=.", "--cov-context=test"]
ENV = {"COVERAGE_FILE": "map"}
RETRY = [("@", [A1, B1])]
MF = [f"--maxfail={mc.FIRST_PASS_MAXFAIL}"]  # (review 6) a broken copy stops early, past any retriable count
FIVE = [f"tests/test_a.py::t{i}" for i in range(mc.MAX_RETRIED)]


@pytest.mark.parametrize("results, expected, runs", [
    ([("survived", 0)], ("survived", "detail 1", []), [MF]),
    # fails once, passes on a retry of just those tests: the run goes on and names them
    ([("caught", 1, [A1, B1]), ("survived", 0)],
     ("survived", "detail 1 (the 2 failed test(s) passed on a retry)", [A1, B1]), [MF, RETRY]),
    # fails twice: stops as before
    ([("caught", 1, [A1, B1]), ("caught", 1)],
     ("caught", "detail 1; the retry of 2 failed test(s) caught: detail 2", []), [MF, RETRY]),
    ([("caught", 1, [A1, B1]), ("hung", None)],
     ("hung", "detail 1; the retry of 2 failed test(s) hung: detail 2", []), [MF, RETRY]),
    # nothing a retry can settle: a hang, a collection error, no ids, a file id, too many failures
    ([("hung", None)], ("hung", "detail 1", []), [MF]),
    ([("caught", 2, ["tests/test_a.py"])], ("caught", "detail 1", []), [MF]),
    ([("caught", 1)], ("caught", "detail 1", []), [MF]),
    ([("caught", 1, [A1, "tests/test_a.py"])], ("caught", "detail 1", []), [MF]),
    ([("caught", 1, [f"tests/test_a.py::t{i}" for i in range(mc.MAX_RETRIED + 1)])], ("caught", "detail 1", []), [MF]),
    ([("caught", 2, [A1])], ("caught", "detail 1", []), [MF]),  # (review 3) exit 2 (interrupted) even with a test id
    # (review 3) exactly MAX_RETRIED failures are still retried
    ([("caught", 1, FIVE), ("survived", 0)],
     ("survived", f"detail 1 (the {mc.MAX_RETRIED} failed test(s) passed on a retry)", FIVE), [MF, [("@", FIVE)]]),
])
def test_first_pass_retries_only_the_failed_tests_once(monkeypatch, tmp_path, results, expected, runs):
    fake = FakePytest(*results)
    monkeypatch.setattr(mc, "run_pytest", fake)
    assert mc.first_pass(tmp_path, 900, [], COV, ENV) == expected
    assert [args for args, _ in fake.calls] == runs  # the retry runs the failed ids, never the whole suite
    assert [timeout for _, timeout in fake.calls] == [900] * len(runs)  # the retry has the first pass's limit too
    assert fake.options[0] == (COV, ENV, False)  # no -x: a failure does not cut the coverage of the later tests
    if len(runs) == 2:  # appended to the same coverage data, with -x
        assert fake.options[1] == ([*COV, "--cov-append"], ENV, True)
    assert not (tmp_path / mc.SELECTION_FILE).exists()


def test_first_pass_without_coverage_retries_without_it_and_without_the_extra_args(monkeypatch, tmp_path):
    fake = FakePytest(("caught", 1, [A1]), ("survived", 0))
    monkeypatch.setattr(mc, "run_pytest", fake)
    assert mc.first_pass(tmp_path, 60, ["tests/test_a.py", "-k", "t"])[2] == [A1]
    assert [args for args, _ in fake.calls] == [[*MF, "tests/test_a.py", "-k", "t"], [("@", [A1])]]
    assert fake.options == [(None, None, False), (None, None, True)]


def test_a_mutant_run_keeps_stopping_at_the_first_failure(monkeypatch):
    seen = []
    monkeypatch.setattr(mc, "subprocess", types.SimpleNamespace(
        **{**vars(subprocess), "run": lambda command, **kw: seen.append(command) or
           types.SimpleNamespace(returncode=0, stdout="1 passed")}))
    mc.run_pytest(Path("."), 10, ["x"])
    mc.run_pytest(Path("."), 10, ["x"], stop_first=False)
    assert "-x" in seen[0] and "-x" not in seen[1]
    assert seen[1] == [a for a in seen[0] if a != "-x"]


@pytest.mark.parametrize("stderr, expected", [
    ("\n+++++++++++++++++++++ Timeout +++++++++++++++++++++\n~~ Stack of MainThread ~~", True),
    ("", False),
])
def test_a_run_ended_by_the_per_test_timeout_says_so(monkeypatch, stderr, expected):
    # review 2: pytest-timeout's thread method ends the whole run with os._exit: no summary, the last line is dots
    monkeypatch.setattr(mc, "subprocess", types.SimpleNamespace(
        **{**vars(subprocess), "run": lambda command, **kw: types.SimpleNamespace(
            returncode=1, stdout="....................  [ 43%]", stderr=stderr)}))
    failed = []
    outcome, detail, code = mc.run_pytest(Path("."), 10, [], stop_first=False, failed=failed)
    assert (outcome, code, failed) == ("caught", 1, [])
    assert ("pytest-timeout" in detail) is expected


FLAKY_SUITE = (
    "import pathlib\nfrom core import x\n\n"
    "def test_flaky():\n"
    "    mark = pathlib.Path('ran-once')\n"
    "    first = not mark.exists()\n"
    "    mark.write_text('1')\n"
    "    assert x.f() == 1\n"
    "    assert not first\n"
    "    assert x.h() == 3\n\n"
    "def test_after():\n"
    "    assert x.g() == 2\n")


def test_a_real_flaky_first_pass_is_retried_and_the_map_keeps_every_test(tmp_path, monkeypatch):
    """End to end with the real pytest and coverage: the flaky test fails the first time only. The first pass goes on
    past it (the test after it is in the map), the retry adds the flaky test's own run, and the ids are returned."""
    monkeypatch.setattr(mc, "subprocess", types.SimpleNamespace(**{**vars(subprocess), "run": children.run}))
    (tmp_path / "tests").mkdir()
    (tmp_path / "core").mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\npythonpath = .\n")
    (tmp_path / "core" / "__init__.py").write_text("")
    (tmp_path / "core" / "x.py").write_text("def f():\n    return 1\n\n\ndef g():\n    return 2\n\n\ndef h():\n    return 3\n")
    (tmp_path / "tests" / "test_s.py").write_text(FLAKY_SUITE)
    data = tmp_path / ".cov"
    env = {**__import__("os").environ, "COVERAGE_FILE": str(data), "COVERAGE_CORE": "ctrace"}
    cov = ["--cov=.", "--cov-context=test", "--cov-report=", "--cov-fail-under=0"]
    outcome, detail, flaky = mc.first_pass(tmp_path, 120, [], cov, env)
    assert (outcome, flaky) == ("survived", ["tests/test_s.py::test_flaky"]), detail
    test_map = mc.read_coverage_map(data, tmp_path)
    assert test_map["core/x.py"][2] == {"tests/test_s.py::test_flaky"}  # f()'s body: run by the flaky test
    assert test_map["core/x.py"][6] == {"tests/test_s.py::test_after"}  # g()'s body: after the failure, still mapped
    assert test_map["core/x.py"][10] == {"tests/test_s.py::test_flaky"}  # h()'s body: only the retry ran it (review 4)
    (tmp_path / "tests" / "test_s.py").write_text(FLAKY_SUITE.replace("assert not first", "assert False"))
    assert mc.first_pass(tmp_path, 120, [], cov, env)[0::2] == ("caught", [])  # fails on the retry too: stops


@pytest.fixture
def empty_main(monkeypatch, tmp_path):
    """main() on an empty copy (no code, no mutants), so only its first pass and its log are exercised."""
    monkeypatch.setattr(mc, "COPY_DIRS", [])
    monkeypatch.setattr(mc, "COPY_FILES", [])
    monkeypatch.setattr(mc, "MUTANTS", [])
    monkeypatch.setattr(mc, "read_coverage_map", lambda data, workdir, *extra: {})
    monkeypatch.setattr(mc, "collect_ids", lambda workdir, timeout: [])
    monkeypatch.setattr(mc, "REPO", mc.REPO)
    monkeypatch.setattr(mc, "REQUIRE_TEST_FILES", False)  # 5.2 TQ: these exercise the targeted default itself

    def run(fake, *argv):
        def first_run(workdir, timeout, extra_args, cov_args=None, env=None, **kw):
            if env and "COVERAGE_FILE" in env:
                Path(env["COVERAGE_FILE"]).touch()  # the map file main() reads and then deletes
            return fake(workdir, timeout, extra_args, cov_args, env, **kw)

        monkeypatch.setattr(mc, "run_pytest", first_run)
        # 5.2 FF: --no-precheck: these pin the first pass's own runs (tests/test_mutation_fail_fast_ff.py the pre-check)
        monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / "scratch"), "--jobs", "1",
                                         "--no-precheck", *argv])
        return mc.main()
    return run


@pytest.mark.parametrize("argv, limit", [
    ([], 7200), (["--timeout", "7"], 7200), (["--full"], 7200),  # its own default, not a multiple of --timeout
    (["--baseline-timeout", "50", "--timeout", "7"], 50), (["--baseline-timeout", "50", "--full"], 50),
])
def test_main_gives_the_first_pass_its_own_limit(empty_main, argv, limit):
    fake = FakePytest(("hung", None))
    assert empty_main(fake, *argv) == 2  # a first pass past its limit stops the run
    assert [timeout for _, timeout in fake.calls] == [limit]


@pytest.mark.parametrize("argv", [[], ["--full"]])
def test_main_goes_on_after_a_flaky_first_pass_and_names_the_tests(empty_main, capsys, argv):
    fake = FakePytest(("caught", 1, [A1, B1]), ("survived", 0))
    assert empty_main(fake, *argv) == 0
    out = capsys.readouterr().out
    line = next(x for x in out.splitlines() if x.startswith("flaky in the first pass: 2 test(s)"))
    assert "the test map includes the retry" in line and line.endswith(f": {A1}, {B1}")
    assert "0 mutants in" in out


def test_main_stops_when_the_retry_fails_too(empty_main, capsys):
    fake = FakePytest(("caught", 1, [A1]), ("caught", 1))
    assert empty_main(fake) == 2
    out = capsys.readouterr().out
    assert "does not pass its own tests" in out and "flaky" not in out


@pytest.mark.parametrize("old, new, expected_text, expected_focused", [
    ("b = 2", "b = 3", "a = 1\nb = 3\n", [B1]),
    (("a = 1", "b = 2"), ("a = 0", "b = 0"), "a = 0\nb = 0\n", [A1, B1]),
])
def test_run_mutant_plants_the_bug_selects_its_tests_and_restores_the_file(
        monkeypatch, tmp_path, old, new, expected_text, expected_focused):
    (tmp_path / "core").mkdir()
    source = tmp_path / "core" / "x.py"
    source.write_text("a = 1\nb = 2\n", encoding="utf-8")
    seen = {}

    def fake_run_selected(workdir, timeout, focused, extra_args, failed=None):
        seen.update(text=source.read_text(encoding="utf-8"), focused=focused)
        return "caught", "1 failed", "focused"

    monkeypatch.setattr(mc, "run_selected", fake_run_selected)
    test_map = {"core/x.py": {1: frozenset({A1}), 2: frozenset({B1})}, "tests/conftest.py": {1: frozenset({C1})}}
    result = mc.run_mutant(tmp_path, ("core/x.py", old, new, "label"), 60, [], test_map, FILES)
    assert seen == {"text": expected_text, "focused": expected_focused}
    assert source.read_text(encoding="utf-8") == "a = 1\nb = 2\n"
    assert {k: result[k] for k in ("label", "outcome", "phases", "focused")} == \
        {"label": "label", "outcome": "caught", "phases": "focused", "focused": len(expected_focused)}


def test_run_mutant_full_mode_and_not_applied(monkeypatch, tmp_path):
    (tmp_path / "x.py").write_text("a = 1\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(mc, "run_selected", lambda *args: calls.append(args[2]) or ("survived", "ok", "full"))
    assert mc.run_mutant(tmp_path, ("x.py", "a = 1", "a = 2", "l"), 60, [])["phases"] == "full"
    assert calls == [None]  # no test map (--full): the whole suite in one run
    assert mc.run_mutant(tmp_path, ("x.py", "zzz", "a = 2", "l"), 60, [])["outcome"] == "not-applied"
    assert mc.run_mutant(tmp_path, ("nope.py", "a", "b", "l"), 60, [])["outcome"] == "not-applied"
    assert (tmp_path / "x.py").read_text(encoding="utf-8") == "a = 1\n"


def test_select_mutants_by_label_substring_and_prefixes():
    ms = [("f", "o", "n", "a1: x"), ("f", "o", "n", "a3: y"), ("f", "o", "n", "a3b: z"), ("f", "o", "n", "fe0: a3: w")]
    assert mc.select_mutants(ms) == ms
    assert mc.select_mutants(ms, only="a3") == ms[1:]
    assert mc.select_mutants(ms, prefix="a3:") == [ms[1]]  # a prefix, not a substring: "fe0: a3: w" stays out
    assert mc.select_mutants(ms, prefix="a1:, a3b:,") == [ms[0], ms[2]]
    assert mc.select_mutants(ms, only="z", prefix="a3:,a3b:") == [ms[2]]
    assert mc.select_mutants(ms, prefix=",") == []


def test_every_stage_3_prefix_selects_mutants_and_every_label_is_unique():
    stage3 = "a1:,a2:,a3:,a3b:,a3c:,a3d:,a4:,a5:,a6:,a7:,a8:"
    for prefix in stage3.split(","):
        assert mc.select_mutants(mc.MUTANTS, prefix=prefix), prefix
    labels = [m[3] for m in mc.MUTANTS]
    assert len(labels) == len(set(labels))


# --- B9a: --check (docs/briefs/s4-b9-stage-end.md, Draft 2 item 3) -----------------------------------------------------
STAGE_4 = "b1:,b4:,b4d:,b5:,b6a:,b6b:,b7:,b8a:,b8b:,b8c:,b9a:,disp:,fix2:,hca:,hcb:,hcf:,hcl:,perf:"
# Inside a mutation run's copy (its parent holds the tool's marker) a planted bug changes the very text these checks
# count, so they would "catch" every mutant and hide the real survivors: they check the repository only.
def is_a_mutation_copy(root: Path) -> bool:
    """A worker copy made by mutation_check (`<scratch>/w<n>`, the marker in `<scratch>`): never the repository itself
    (B9a fix round N2: a stray marker file next to a checkout must not switch the repo-wide checks off)."""
    return re.fullmatch(r"w\d+", root.name) is not None and (root.parent / mc.MARKER).exists()


in_a_mutation_copy = pytest.mark.skipif(is_a_mutation_copy(ROOT),
                                        reason="a mutation copy: the planted bug is meant to change the counted text")


def left_out(mutants: list) -> tuple[list, int]:
    """(the mutants whose target file is here, how many are not): a public copy leaves some target files out
    (docs, V1, spikes), and a planted bug for a file that is not there has nothing to apply to."""
    gone = set(missing(*{m[0] for m in mutants}))
    return [m for m in mutants if m[0] not in gone], sum(m[0] in gone for m in mutants)


def skip_for_left_out(count: int) -> None:
    if count:
        pytest.skip(f"{count} planted bugs target files this copy leaves out (the rest were checked and passed)")


def test_only_a_worker_copy_beside_the_marker_counts_as_a_mutation_copy(tmp_path):
    (tmp_path / mc.MARKER).write_text("x")
    for name, expected in (("w0", True), ("w12", True), ("Dashboard Project", False), ("w", False), ("wx1", False)):
        (tmp_path / name).mkdir()
        assert is_a_mutation_copy(tmp_path / name) is expected, name
    (tmp_path / mc.MARKER).unlink()
    assert not is_a_mutation_copy(tmp_path / "w0")  # no marker: not a copy


@pytest.mark.parametrize("text, old, new, expected", [
    ("a = 1\n", "a = 1", "a = 2", []),  # exactly once: clean
    ("a = 1\n", "zzz", "a = 2", [(0, 0)]),  # not applied
    ("x\nx\n", "x", "y", [(0, 2)]),  # ambiguous: the first is mutated
    (None, "a", "b", [(0, 0)]),  # the file is missing
    ("a\n", "", "b", [(0, 0)]),  # an empty original is never valid
    ("p q\n", ("p", "q"), ("1", "2"), []),
    ("p q\n", ("p", "zzz", "q"), ("1", "2", "3"), [(1, 0)]),  # the walk stops at the step that does not apply
    ("p\n", ("zzz", "zzz"), ("1", "2"), [(0, 0)]),  # ... and reports nothing after it
    ("p p\n", ("p", "p"), ("1", "1"), [(0, 2)]),  # step 1 sees 2, step 2 then sees the one left (after step 1)
    ("p\n", ("p", "p"), ("1", "2"), [(1, 0)]),  # step 2 runs on step 1's result, as apply_mutant does
    ("p\n", ("p", "1"), ("1x", "y"), []),  # ... so it can match the text step 1 wrote
])
def test_check_mutant_counts_each_step_after_the_earlier_ones(text, old, new, expected):
    assert mc.check_mutant(text, old, new) == expected
    if text is not None and not any(count == 0 for _, count in expected):
        assert mc.apply_mutant(text, old, new) is not None  # the check never calls appliable what a run can't apply


def test_check_mutants_names_the_file_and_the_step_and_never_writes(tmp_path):
    (tmp_path / "x.py").write_text("a = 1\na = 1\nb = 2\n", encoding="utf-8")
    ms = [("x.py", "b = 2", "b = 3", "fine"), ("x.py", "a = 1", "a = 2", "twice"), ("x.py", ("b = 2", "c"), ("b", "d"), "two"),
          ("gone.py", "a", "b", "missing")]
    not_applied, ambiguous = mc.check_mutants(ms, tmp_path)
    assert not_applied == ["two (x.py: step 2 of 2 occurs 0 times)", "missing (gone.py: file missing)"]
    assert ambiguous == ["twice (x.py: the original occurs 2 times; the first is mutated)"]
    assert (tmp_path / "x.py").read_text(encoding="utf-8") == "a = 1\na = 1\nb = 2\n"
    assert not (tmp_path / "gone.py").exists()


@in_a_mutation_copy
def test_every_stage_4_mutant_applies_exactly_once():
    """B9a: every stage 4 mutant's original (each step, after the earlier ones) occurs exactly once in this repo, so a
    run plants the bug its label names and not a twin elsewhere. Older-stage leftovers are listed in s4-b9a-report.md."""
    selected = mc.select_mutants(mc.MUTANTS, prefix=STAGE_4)
    assert len(selected) > 700
    present, count = left_out(selected)
    assert mc.check_mutants(present, ROOT) == ([], [])
    for prefix in STAGE_4.split(","):
        assert mc.select_mutants(mc.MUTANTS, prefix=prefix), prefix  # no prefix matches nothing (Draft 2 H1)
    skip_for_left_out(count)


@in_a_mutation_copy
def test_no_mutant_is_left_unapplied():
    """B9a: no mutant at all is not-applied (stale) any more; only the older ambiguous ones are left, and listed."""
    present, count = left_out(mc.MUTANTS)
    assert mc.check_mutants(present, ROOT)[0] == []
    skip_for_left_out(count)


def test_a_mutant_of_this_tool_matching_only_its_own_mutants_list_is_not_applied(tmp_path):
    # B9a review R6: a single-line original of tools/mutation_check.py is also its own MUTANTS entry's literal text
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "mutation_check.py").write_text(
        "x = 0\nMUTANTS = [\n    ('tools/mutation_check.py', 'gone = 1', 'gone = 2', 't: stale'),\n]\nkept = 1\n",
        encoding="utf-8")
    stale = ("tools/mutation_check.py", "gone = 1", "gone = 2", "t: stale")
    live = ("tools/mutation_check.py", "kept = 1", "kept = 2", "t: live")
    before = ("tools/mutation_check.py", "x = 0", "x = 1", "t: before")
    not_applied, ambiguous = mc.check_mutants([stale, live, before], tmp_path)
    assert not_applied == ["t: stale (tools/mutation_check.py: the original occurs only in the MUTANTS list itself)"]
    assert ambiguous == []


@pytest.mark.parametrize(("text", "code", "line"), [
    ("x = 1\n", 0, "1 mutants checked: 0 not applied, 0 ambiguous"),
    ("x = 1\nx = 1\n", 1, "1 mutants checked: 0 not applied, 1 ambiguous"),
    ("y = 2\n", 1, "1 mutants checked: 1 not applied, 0 ambiguous"),
])
def test_the_check_flag_exit_code_on_a_small_tree(tmp_path, monkeypatch, capsys, text, code, line):
    # B9a: in process, on its own tree (--repo), so it also runs inside a mutation copy (the repo-wide one below doesn't)
    (tmp_path / "f.py").write_text(text, encoding="utf-8")
    monkeypatch.setattr(mc, "MUTANTS", [("f.py", "x = 1", "x = 2", "t: one")])
    monkeypatch.setattr(mc, "REPO", mc.REPO)  # main() rebinds the global for --repo; restored after the test
    monkeypatch.setattr("sys.argv", ["mutation_check.py", "--check", "--repo", str(tmp_path)])
    assert mc.main() == code
    assert capsys.readouterr().out.strip().splitlines()[-1] == line


@in_a_mutation_copy
def test_the_check_flag_exits_1_on_a_problem_and_0_when_clean():
    count = left_out(mc.select_mutants(mc.MUTANTS, prefix=STAGE_4))[1]
    if count:  # the tool's own --check reads every target file: with some left out it would report them, correctly
        skip_for_left_out(count)
    py = ROOT / ".venv" / "Scripts" / "python.exe"
    exe = str(py) if py.exists() else __import__("sys").executable
    clean = children.run([exe, str(ROOT / "tools" / "mutation_check.py"), "--check", "--prefix", STAGE_4],
                         capture_output=True, text=True, timeout=120)
    assert clean.returncode == 0, clean.stdout[-500:]
    assert "0 not applied, 0 ambiguous" in clean.stdout
    older = children.run([exe, str(ROOT / "tools" / "mutation_check.py"), "--check", "--prefix", "s4:"],
                         capture_output=True, text=True, timeout=120)
    assert older.returncode == 1 and "AMBIGUOUS" in older.stdout


# --- MB fix round 1: a flaky test's catch is not a clean catch; a caught EQUIVALENT mutant is a problem ---------------
@pytest.mark.parametrize("results, expected_failed", [
    ([("caught", 1, [A1])], [A1]),  # phase 1 failed: its ids
    ([("hung", None), ("caught", 1, [B1])], [B1]),  # phase 2 decided: only its ids
    ([("caught", 3, [A1]), ("survived", 0)], []),  # a phase-1 internal error's ids do not count
])
def test_run_selected_reports_the_failing_ids_of_the_deciding_run(monkeypatch, tmp_path, results, expected_failed):
    monkeypatch.setattr(mc, "run_pytest", FakePytest(*results))
    failed = []
    mc.run_selected(tmp_path, 100, FOCUSED, [], failed)
    assert failed == expected_failed


@pytest.mark.parametrize("runs, flaky, outcome, calls", [
    ([("caught", [A1]), ("survived", [])], {A1}, "survived-flaky", 2),  # only the flaky test failed: not a catch
    ([("caught", [A1]), ("caught", [B1])], {A1}, "caught", 2),  # caught again on the re-run: a catch
    ([("caught", [A1]), ("hung", [])], {A1}, "hung", 2),
    ([("caught", [A1])], {B1}, "caught", 1),  # a test that was not flaky: no re-run
    ([("caught", [C1, A1])], {A1}, "caught", 1),  # only the FIRST failure counts
    ([("caught", [A1])], set(), "caught", 1),  # no flaky tests in the first pass
    ([("survived", [])], {A1}, "survived", 1),
])
def test_a_mutant_caught_only_by_a_flaky_test_is_re_run_and_not_a_clean_catch(
        monkeypatch, tmp_path, runs, flaky, outcome, calls):
    (tmp_path / "x.py").write_text("a = 1\n", encoding="utf-8")
    seen = []

    def fake_run_selected(workdir, timeout, focused, extra_args, failed=None):
        seen.append((tmp_path / "x.py").read_text(encoding="utf-8"))
        result, ids = runs[len(seen) - 1]
        if failed is not None:
            failed.extend(ids)
        return result, f"d{len(seen)}", "full"

    monkeypatch.setattr(mc, "run_selected", fake_run_selected)
    result = mc.run_mutant(tmp_path, ("x.py", "a = 1", "a = 2", "l"), 60, [], flaky=frozenset(flaky))
    assert result["outcome"] == outcome
    assert seen == ["a = 2\n"] * calls  # the re-run runs with the bug still planted
    assert (tmp_path / "x.py").read_text(encoding="utf-8") == "a = 1\n"
    if calls == 2:
        assert result["phases"] == "full+rerun full"


@pytest.mark.parametrize("outcomes, code, problems", [
    ({"clean": "caught", "eq": "survived"}, 0, []),
    ({"clean": "caught", "eq": "caught"}, 1, ["caught but listed EQUIVALENT: eq"]),
    ({"clean": "survived-flaky", "eq": "survived"}, 1, ["survived-flaky: clean"]),
])
def test_main_counts_a_flaky_catch_and_a_caught_equivalent_as_problems(empty_main, monkeypatch, capsys,
                                                                       outcomes, code, problems):
    monkeypatch.setattr(mc, "MUTANTS", [("f.py", "o", "n", label) for label in outcomes])
    monkeypatch.setattr(mc, "EQUIVALENT", {"eq": "a reason"})
    passed = []

    def fake_run_mutant(workdir, mutant, timeout, extra_args, *rest):
        passed.append(rest[5])  # flaky (5.3 E4: catchers and naming follow it)
        return {"label": mutant[3], "file": mutant[0], "outcome": outcomes[mutant[3]], "detail": "d", "phases": "full"}

    monkeypatch.setattr(mc, "run_mutant", fake_run_mutant)
    assert empty_main(FakePytest(("caught", 1, [A1]), ("survived", 0)), "--full") == code
    assert passed == [frozenset({A1})] * 2  # the first pass's flaky tests reach every mutant run
    out = capsys.readouterr().out
    assert [x.split("PROBLEM: ", 1)[1] for x in out.splitlines() if "PROBLEM: " in x] == problems


def test_the_failure_detail_names_the_first_failure_of_the_short_summary(monkeypatch):
    # MB fix round 2: a captured log record above the summary is not "the failing test"
    out = "\n".join(["ERROR    core.x:x.py:5 proc failed", "FAILED to spawn tests/foo.py::bar", SUMMARY,
                     f"FAILED {B1} - assert 0", "1 failed, 3 passed in 1.00s"])
    monkeypatch.setattr(mc, "subprocess", types.SimpleNamespace(
        **{**vars(subprocess), "run": lambda command, **kw: types.SimpleNamespace(returncode=1, stdout=out, stderr="")}))
    assert mc.run_pytest(Path("."), 10, [])[1] == f"1 failed, 3 passed in 1.00s [first failure: {B1}]"
