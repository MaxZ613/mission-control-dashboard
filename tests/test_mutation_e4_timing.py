"""5.3 E4 fix round 1, decision 1 (docs/briefs/s5-3-e4-fix1.md): timing-budget tests stay out of planted-bug runs.

The tests marked `timing_budget` (pytest.ini) are speed or load bounds; under a planted-bug run's load they fail on
their own and "catch" every planted bug that reaches them (47 false catches one weekend). tools/mutation_check.py now
leaves them out of every run by default (pytest -m), keeps them with --with-timing-tests, and keys its stored test
map on the filter, as it does on --deselect, so a change rebuilds the map. Small tidy cases, one run through real
pytest on a tiny copy, and one collection of the real marked tests."""

import importlib.util
import json
import sys
from pathlib import Path

import children
import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("mutation_check_e4_timing", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

pytestmark = pytest.mark.timeout(120)

# the brief's list: the four budget tests plus the five load-sensitive ones that made false catches
MARKED = {
    "tests/test_agents_b6b.py::test_a_large_store_answers_within_the_budget",
    "tests/test_agents_api_pricing.py::test_a_100k_store_with_antigravity_contexts_stays_within_the_bounds",
    "tests/test_agents_api_view.py::test_a_100k_event_store_is_read_within_the_bounds",
    "tests/test_agents_review_a2.py::test_a_long_history_snapshot_stays_cheap",
    "tests/test_agents_api.py::test_hc_app_a_real_rewrite_sends_one_notice_at_once_and_another_when_its_rebuild_is_swapped_in",
    "tests/test_agents_api.py::test_a_ticket_opens_one_stream_that_carries_change_notices_only",
    "tests/test_agents_api.py::test_bad_signatures_replays_old_times_and_wrong_paths_are_refused_alike",
    "tests/test_agents_antigravity_scope.py::test_only_the_three_globs_are_opened_from_a_tree_full_of_forbidden_neighbours",
    "tests/test_agents_collector.py::test_status_lags_less_than_3_s_behind_the_registry_during_backfill",
}


def test_the_filter_joins_the_command_like_the_deselect_list():
    base = ["py", "-m", "pytest", "-q"]
    assert mc.LEAVE_OUT_TIMING == "not timing_budget" and mc.TIMING_MARKER == "timing_budget"
    assert mc.pytest_base(base, ["tests/a.py::t"], 60, mc.LEAVE_OUT_TIMING) == \
        [*base, "--deselect=tests/a.py::t", "--timeout=60", "-m", "not timing_budget"]
    assert mc.pytest_base(base, [], None, None) == base  # --with-timing-tests: no filter at all
    assert mc.pytest_base(base, [], None) == base  # older callers: unchanged


# --- through real pytest: the marked test is really left out -------------------------------------------------------------
CORE = "def double(x):\n    return x * 2\n"
TESTS = ("import time\nimport pytest\nfrom core import double\n\n"
         "def test_double():\n    assert double(2) == 4\n\n"
         "@pytest.mark.timing_budget\ndef test_a_budget_the_busy_pc_misses():\n    assert False, 'over budget'\n")


def tiny_copy(tmp_path):
    work = tmp_path / "copy"
    (work / "tests").mkdir(parents=True)
    (work / "core.py").write_text(CORE, encoding="utf-8")
    (work / "tests" / "test_core.py").write_text(TESTS, encoding="utf-8")
    (work / "pytest.ini").write_text("[pytest]\ntestpaths = tests\npythonpath = .\naddopts = --strict-markers\n"
                                     "markers =\n    timing_budget: a budget\n", encoding="utf-8")
    return work


@pytest.mark.parametrize("markers, outcome", [(mc.LEAVE_OUT_TIMING, "survived"), (None, "caught")])
def test_a_failing_budget_test_catches_nothing_unless_kept(tmp_path, monkeypatch, markers, outcome):
    """The weekend's shape: the budget test fails on its own, the real tests pass. Left out, the run says survived;
    kept (--with-timing-tests), the budget test is the 'catch'."""
    work = tiny_copy(tmp_path)
    monkeypatch.setattr(mc, "PYTEST", mc.pytest_base(mc.PYTEST, [], None, markers))
    got, detail, code = mc.run_pytest(work, 60, ["tests/test_core.py"])
    assert got == outcome, detail
    if markers:
        assert "1 passed, 1 deselected" in detail and code == 0
    else:
        assert "test_a_budget_the_busy_pc_misses" in detail


def test_named_ids_of_a_marked_test_are_left_out_too(tmp_path, monkeypatch):
    """A targeted run names test ids: a marked id from an older map or the catchers file still never runs."""
    work = tiny_copy(tmp_path)
    monkeypatch.setattr(mc, "PYTEST", mc.pytest_base(mc.PYTEST, [], None, mc.LEAVE_OUT_TIMING))
    got, detail, code = mc.run_pytest(work, 60, ["tests/test_core.py::test_a_budget_the_busy_pc_misses",
                                                 "tests/test_core.py::test_double"])
    assert (got, code) == ("survived", 0) and "1 deselected" in detail


def test_a_run_left_with_no_test_says_why(tmp_path, monkeypatch):
    """Review 7: tests after -- that are all marked leave pytest nothing (exit 5): the line says so."""
    work = tiny_copy(tmp_path)
    monkeypatch.setattr(mc, "PYTEST", mc.pytest_base(mc.PYTEST, [], None, mc.LEAVE_OUT_TIMING))
    got, detail, code = mc.run_pytest(work, 60, ["tests/test_core.py::test_a_budget_the_busy_pc_misses"])
    assert code == 5 and "--with-timing-tests keeps them" in detail
    monkeypatch.setattr(mc, "PYTEST", mc.pytest_base(mc.PYTEST, [], None, None))
    got, detail, code = mc.run_pytest(work, 60, ["tests/test_core.py::test_nothing_by_this_name"])
    assert code != 0 and "--with-timing-tests" not in detail  # no filter: no such hint


# --- main: the default, the flag, and -m after -- ------------------------------------------------------------------------
@pytest.fixture
def listing(monkeypatch, tmp_path):
    monkeypatch.setattr(mc, "PYTEST", mc.PYTEST)  # main() rebinds it; put it back afterwards
    monkeypatch.setattr(mc, "MUTANTS", [("f.py", "o", "n", "e4t: one")])

    def run(*argv):
        monkeypatch.setattr("sys.argv", ["mutation_check.py", "--list", *argv])
        code = mc.main()
        return code, list(mc.PYTEST[3:])  # after "<python> -m pytest"
    return run


def test_main_leaves_the_marked_tests_out_by_default(listing):
    assert mc.PYTEST[1:3] == ["-m", "pytest"]
    code, command = listing()
    assert code == 0 and command[-2:] == ["-m", "not timing_budget"]


def test_with_timing_tests_keeps_them(listing):
    code, command = listing("--with-timing-tests")
    assert code == 0 and "-m" not in command and not any("timing_budget" in a for a in command)


@pytest.mark.parametrize("extra", [["-m", "slow"], ["-mslow"]])
def test_a_second_m_after_the_dashes_is_refused_unless_timing_tests_are_kept(listing, capsys, extra):
    with pytest.raises(SystemExit) as stop:
        listing("--", "tests/test_x.py", *extra)
    assert stop.value.code == 2 and "--with-timing-tests" in capsys.readouterr().err
    code, command = listing("--with-timing-tests", "--", "tests/test_x.py", *extra)
    assert code == 0 and "-m" not in command  # the user's own -m goes after --, as given


def test_other_dash_m_lookalikes_after_the_dashes_are_fine(listing):
    code, command = listing("--", "tests/test_x.py", "--maxfail=3")
    assert code == 0 and command[-2:] == ["-m", "not timing_budget"]


# --- the map cache: the filter is part of the key ------------------------------------------------------------------------
def store(tmp_path, markers):
    work = tmp_path / "copy"
    work.mkdir(exist_ok=True)
    (work / "a.py").write_text("A = 1\n", encoding="utf-8")
    key = mc.map_cache_key(work, [], None, None, markers)
    return work, key


def test_a_changed_filter_rebuilds_the_map_and_says_why(tmp_path):
    cache = tmp_path / "cache"
    work, left_out = store(tmp_path, mc.LEAVE_OUT_TIMING)
    mc.save_map_cache(cache, left_out, {"a.py": {1: frozenset({"tests/t.py::t"})}}, [], ["tests/t.py::t"])
    assert mc.load_map_cache(cache, left_out)[0] is not None
    kept = mc.map_cache_key(work, [], None, None, None)
    entry, why = mc.load_map_cache(cache, kept)
    assert entry is None and why == "another marker filter (--with-timing-tests)"
    assert mc.find_map_base(cache, kept) is None  # not an incremental update either: a full rebuild


def test_an_older_entry_without_the_filter_is_rebuilt_for_the_default(tmp_path):
    """Maps stored before this fix were built with the marked tests in: reused only by --with-timing-tests."""
    cache = tmp_path / "cache"
    work, kept = store(tmp_path, None)
    mc.save_map_cache(cache, kept, {"a.py": {1: frozenset({"tests/t.py::t"})}}, [], ["tests/t.py::t"])
    path = mc.map_cache_files(cache)[0]
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["key"]["markers"]
    path.write_text(json.dumps(data), encoding="utf-8")
    assert mc.load_map_cache(cache, mc.map_cache_key(work, [], None, None, mc.LEAVE_OUT_TIMING))[0] is None
    assert mc.load_map_cache(cache, kept)[0] is not None


def test_main_keys_the_cache_on_the_same_filter_its_runs_use():
    text = (ROOT / "tools" / "mutation_check.py").read_text(encoding="utf-8")
    main = text[text.index("def main()"):]
    assert "PYTEST = pytest_base(PYTEST, args.deselect, args.test_timeout, markers)" in main
    assert "map_cache_key(workdirs[0], args.deselect, args.test_timeout, manifest, markers)" in main


# --- the real marked tests -------------------------------------------------------------------------------------------------
def test_the_marked_tests_are_exactly_the_briefs_list():
    files = sorted({test.split("::")[0] for test in MARKED})
    done = children.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", "--no-cov",
                         "-m", "timing_budget", *files], cwd=ROOT, capture_output=True, timeout=100)
    out = done.stdout.decode("utf-8", "replace")
    assert done.returncode == 0, out[-2000:]  # --strict-markers: an unregistered mark fails the collection
    found = {line.split("[")[0] for line in out.splitlines() if "::" in line}
    assert found == MARKED
    # review 8: no other test file carries the mark either
    others = [p.name for p in (ROOT / "tests").glob("test_*.py")
              if f"tests/{p.name}" not in files and p.name != Path(__file__).name  # this file plants one in a copy
              and "@pytest.mark.timing_budget" in p.read_text(encoding="utf-8")]
    assert others == []
    ini = (ROOT / "pytest.ini").read_text(encoding="utf-8")
    assert "    timing_budget:" in ini
