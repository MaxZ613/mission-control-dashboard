"""Stage 5.2 RTx: tests the spare PC cannot pass are marked machine_dependent; the runner leaves them out there."""

import ast
import importlib.util
from pathlib import Path

from helpers import ROOT

spec = importlib.util.spec_from_file_location("remote_tests_rtx", ROOT / "tools" / "remote_tests.py")
rt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rt)

def pytest_command(args):
    return rt.run_command("pytest", Path("C:\\r"), Path("C:\\r-state"), {"args": args, "cpus": 8})


def test_a_pytest_run_leaves_out_the_marked_tests_by_default():
    command = pytest_command([])[3:]  # after the interpreter, -m and pytest
    assert command[command.index("-m") + 1] == "not machine_dependent"


def test_a_caller_who_gives_its_own_marker_expression_is_not_overridden():
    command = pytest_command(["-m", "live"])[3:]
    assert command.count("-m") == 1 and command[command.index("-m") + 1] == "live"


def test_a_marker_given_as_one_word_is_also_the_callers_own():
    assert not any(a == "not machine_dependent" for a in pytest_command(["-mlive"]))


def test_a_mutants_run_deselects_the_marked_tests_and_keeps_targeting_on():
    ids = ["tests/a.py::test_x", "tests/b.py::test_y"]
    command = rt.run_command("mutants", Path("C:\\r"), Path("C:\\r-state"),
                             {"args": ["--prefix", "d3:"], "shard": "1/2", "jobs": 8, "machine_dependent": ids})
    assert "--deselect=tests/a.py::test_x" in command and "--deselect=tests/b.py::test_y" in command
    assert command[-2:] == ["--prefix", "d3:"]  # the caller's arguments stay last
    assert "--" not in command  # no bare pytest args: the tool's selection stays on


def test_a_mutants_run_without_marked_tests_adds_nothing():
    command = rt.run_command("mutants", Path("C:\\r"), Path("C:\\r-state"), {"args": []})
    assert not any(a.startswith("--deselect") for a in command)


def test_the_marker_is_registered_with_a_reason_required_by_every_use():
    assert "machine_dependent:" in (ROOT / "pytest.ini").read_text(encoding="utf-8")
    uses = 0
    for path in (ROOT / "tests").glob("test_*.py"):
        text = path.read_text(encoding="utf-8")
        if "pytest.mark.machine_dependent" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if "machine_dependent" in ast.unparse(dec):
                        uses += 1
                        assert isinstance(dec, ast.Call) and dec.args and len(dec.args[0].value) > 20, \
                            f"{path.name}::{node.name} needs the reason as the mark's argument"
    assert uses >= 14


def test_the_collection_of_marked_ids_survives_a_missing_python(tmp_path):
    assert rt.collect_machine_dependent(tmp_path, {}) == []


def test_the_collection_reads_only_test_id_lines(monkeypatch, tmp_path):
    class Done:
        stdout = "tests/a.py::test_x\n\n  noise::indented\n2/9000 tests collected (8998 deselected) in 3s\n"
    monkeypatch.setattr(rt.subprocess, "run", lambda *a, **k: Done())
    assert rt.collect_machine_dependent(tmp_path, {}) == ["tests/a.py::test_x"]


def mutants_command(args):
    return rt.run_command("mutants", Path("C:\\r"), Path("C:\\r-state"), {"args": args})


def test_a_mutants_run_there_gets_the_slower_machines_limits_by_default():
    command = mutants_command([])
    assert command[command.index("--baseline-timeout") + 1] == "14400"  # the first pass took 6553 s of the 7200 s default
    assert command[command.index("--timeout") + 1] == "900"  # 24 of 127 mutants ran past 300 s


def test_a_caller_who_gives_its_own_mutants_limits_keeps_them():
    command = mutants_command(["--timeout", "120", "--baseline-timeout=999"])
    assert command.count("--timeout") == 1 and command.count("--baseline-timeout") == 0
    assert "--baseline-timeout=999" in command and command[command.index("--timeout") + 1] == "120"


def test_the_default_run_limits_fit_the_measured_runs():
    assert rt.DEFAULT_TIMEOUT_MIN["pytest"] >= 120 and rt.DEFAULT_TIMEOUT_MIN["mutants"] >= 16 * 60
    assert rt.MUTANTS_BASELINE_TIMEOUT_S > 7200 and rt.MUTANTS_RUN_TIMEOUT_S > 300


def test_the_collection_asks_for_the_marked_tests_only(monkeypatch, tmp_path):
    seen = {}

    class Done:
        stdout = ""

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return Done()
    monkeypatch.setattr(rt.subprocess, "run", fake_run)
    rt.collect_machine_dependent(tmp_path, {})
    argv = seen["argv"]
    assert argv[argv.index("-m", 3) + 1] == "machine_dependent" and "--collect-only" in argv
