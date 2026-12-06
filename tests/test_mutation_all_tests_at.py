"""5.2 AT: tools/mutation_check.py --all-tests lets the stage-end run pick tests by coverage.

Behaviour pinned here: a real run with no test files after -- and no flag is still refused (and the message names the
flag); --all-tests allows it, with the coverage-based selection on; --all-tests with test files, or with --full, is a
usage error. The runs are fake (no pytest, no planted bug runs)."""

import importlib.util
from pathlib import Path

import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("mutation_check_at", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    """main() on an empty copy with the test-file guard ON (as in a real run). run(*argv) returns (exit code, the
    first-pass calls as (pytest arguments, was it the coverage pass))."""
    monkeypatch.setattr(mc, "COPY_DIRS", [])
    monkeypatch.setattr(mc, "COPY_FILES", [])
    monkeypatch.setattr(mc, "MUTANTS", [])
    monkeypatch.setattr(mc, "REPO", mc.REPO)
    monkeypatch.setattr(mc, "PYTEST", mc.PYTEST)
    monkeypatch.setattr(mc, "REQUIRE_TEST_FILES", True)
    monkeypatch.setattr(mc, "read_coverage_map", lambda data, workdir, *extra: {})
    monkeypatch.setattr(mc, "collect_ids", lambda workdir, timeout: [])
    monkeypatch.setattr(mc, "stop_children", lambda workdirs: [])

    def run(*argv):
        calls = []

        def fake_pytest(workdir, timeout, extra_args, cov_args=None, env=None, **kw):
            calls.append((list(extra_args or []), bool(env and "COVERAGE_FILE" in env)))
            if env and "COVERAGE_FILE" in env:
                Path(env["COVERAGE_FILE"]).touch()
            return "survived", "1 passed", 0

        monkeypatch.setattr(mc, "run_pytest", fake_pytest)
        monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / "scratch"), "--jobs", "1", *argv])
        return mc.main(), calls
    return run


def test_no_test_files_and_no_flag_is_still_refused(run_main, capsys):
    with pytest.raises(SystemExit) as stop:
        run_main()
    assert stop.value.code == 2
    err = capsys.readouterr().err
    message = err[err.index("no test files given"):]  # the usage line above it lists every flag, so look past it
    assert "--all-tests" in message and "--full" in message


def test_the_flag_allows_a_run_with_no_test_files_and_picks_by_coverage(run_main):
    code, calls = run_main("--all-tests")
    assert code == 0
    # 5.2 FF: after the pre-check (no coverage), the first pass is the coverage pass that builds the test map
    assert [cov for _, cov in calls] == [False, True]


def test_test_files_alone_still_run(run_main):
    code, calls = run_main("--", "tests/test_x.py")
    assert code == 0 and calls and calls[0][1] is False  # named tests: no coverage selection


def test_the_flag_with_test_files_is_refused(run_main, capsys):
    with pytest.raises(SystemExit) as stop:
        run_main("--all-tests", "--", "tests/test_x.py")
    assert stop.value.code == 2
    assert "--all-tests" in capsys.readouterr().err


def test_the_flag_with_full_is_refused(run_main, capsys):
    with pytest.raises(SystemExit) as stop:
        run_main("--all-tests", "--full")
    assert stop.value.code == 2
    assert "--full" in capsys.readouterr().err


def test_full_alone_still_runs(run_main):
    code, calls = run_main("--full")
    assert code == 0 and calls and calls[0][1] is False
