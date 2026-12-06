"""5.2 RS: tools/mutation_check.py runs survive a restart: --save as it goes, --resume, --map-cache.

Behaviour pinned here: the result line the tool logs reads back exactly (every status word, padding, a label holding
" :: ", every other line ignored, UTF-8/UTF-16/CRLF logs); --resume carries the final results (caught, survived,
survived-flaky, hung; not "not applied") of --save files and logs, the later file winning, hung run again with
--rerun-hung, a label no longer listed reported once; carried labels are skipped, saved (marked "carried"), counted
in the summary, the exit status and the progress file, but never in the estimate or the early stop; --shard splits
only what is left, the same on every machine; the save is a valid file after every planted bug, so a run killed
midway keeps what finished; --map-cache reuses the first pass's test map while the copied code, the Python version,
--deselect and --test-timeout are the same, rebuilds it on any change (saying why), ignores a corrupt file and is
never written for a failed first pass. "Done when": a killed run restarted with --resume and --map-cache skips the
first pass and the finished planted bugs and saves what an uninterrupted run saves (in-process with fake runs, and
end to end on a tiny repo in a child process). Test logs are built here, shaped like the real ones; never real logs."""

import importlib.util
import json
import shutil
import sys
import time
import types
from pathlib import Path

import children
import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("mutation_check_rs", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

TEST_MAP = {"x.py": {1: frozenset({"tests/test_x.py::test_a"}), 2: frozenset({"tests/test_x.py::test_a",
                                                                               "tests/test_x.py::test_b"})},
            "y.py": {7: frozenset({"tests/test_x.py::test_b"})}}
IDS = ["tests/test_x.py::test_b", "tests/test_x.py::test_a"]


def labels(n, prefix="rs: planted bug"):
    return [f"{prefix} {i:02d}" for i in range(n)]


def strip_carried(results):
    return [{k: v for k, v in r.items() if k != "carried"} for r in results]


def save_file(path, results):
    path.write_text(json.dumps(results, indent=1), encoding="utf-8")
    return str(path)


def result(label, outcome, detail="d", **extra):
    return {"label": label, "file": "x.py", "outcome": outcome, "detail": detail, **extra}


# --- the log line and its reader -----------------------------------------------------------------------------------
@pytest.mark.parametrize("outcome", mc.OUTCOMES)
def test_every_result_line_reads_back_exactly(outcome):
    r = result("hr: settings: a marks file anyone could write is trusted", outcome,
               "1 failed, 10 passed in 67.61s (0:01:07) [first failure: tests/test_x.py::test_y[a - b]]")
    line = mc.result_line(r)
    assert line.startswith(outcome.upper() + " ")
    assert mc.parse_result_line(line) == (outcome, r["label"], r["detail"])


def test_the_line_shape_is_the_one_the_real_logs_have():
    assert mc.result_line(result("ws: empty name allowed", "hung", "no result after 900s")) == \
        "HUNG        ws: empty name allowed :: no result after 900s"
    assert mc.result_line(result("a: b", "survived-flaky", "x")) == "SURVIVED-FLAKY a: b :: x"  # past the padding


@pytest.mark.parametrize("line", [
    "$ C:\\venv\\Scripts\\python.exe tools\\mutation_check.py C:\\scratch --all-tests --save run.json",
    "shard 1/3: 1784 of 5350 selected mutants",
    "unmutated copy passes: 5312 passed in 2400.00s (first pass 2400s)",
    "flaky in the first pass: 1 test(s), passed on a retry (the test map includes the retry; ...): tests/a.py::t",
    "test map: 412 files, 5300 tests, built in 2500s; whole suite at once for no file",
    "running 1784 mutants with 6 worker(s), timeout 900s each, targeted tests first (--full for the old one-run behaviour)",
    "  PROBLEM: hung: ws: empty name allowed",
    "  known equivalent survivor: ws: empty name allowed (the name validator ...)",
    "NOT-APPLIED a3: x (core/x.py: the original occurs 0 times)",  # --check's line has no " :: "
    "AMBIGUOUS   a3: x :: y",  # not a result word
    "caught      a: b :: lower case",
    "CAUGHT      hr: settings: a marks file anyone co",  # cut short by the crash
    "CAUGHT       :: no label",
    "",
    "Traceback (most recent call last):",
])
def test_other_lines_are_not_results(line):
    assert mc.parse_result_line(line) is None


def test_a_label_holding_the_separator_is_found_when_it_is_listed():
    line = "CAUGHT      tl: a :: b :: 1 failed in 2s"
    assert mc.parse_result_line(line, frozenset({"tl: a :: b"})) == ("caught", "tl: a :: b", "1 failed in 2s")
    assert mc.parse_result_line(line) == ("caught", "tl: a", "b :: 1 failed in 2s")  # unknown: the first " :: "


def test_crlf_and_a_trimmed_empty_detail_still_read():
    assert mc.parse_result_line("CAUGHT      a: b :: 1 failed\r\n") == ("caught", "a: b", "1 failed")
    assert mc.parse_result_line("CAUGHT      a: b ::") == ("caught", "a: b", "")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "utf-16-be+bom"])
def test_logs_are_read_in_utf8_or_utf16(tmp_path, encoding):
    text = "header\nCAUGHT      a: é :: 1 failed\nHUNG        a: two :: no result after 900s\n"
    log = tmp_path / "run.log"
    log.write_bytes(b"\xfe\xff" + text.encode("utf-16-be") if encoding.endswith("+bom") else text.encode(encoding))
    found = mc.read_resume_file(str(log))
    assert [(r["label"], r["outcome"]) for r in found] == [("a: é", "caught"), ("a: two", "hung")]


# --- what --resume carries -------------------------------------------------------------------------------------------
@pytest.fixture
def listed(monkeypatch):
    def use(names):
        mutants = [("x.py", "a", "b", name) for name in names]
        monkeypatch.setattr(mc, "MUTANTS", mutants)
        return mutants
    return use


def test_resume_from_a_save_keeps_each_result_and_marks_it(tmp_path, listed):
    mutants = listed(labels(4))
    saved = save_file(tmp_path / "s.json", [result(labels(4)[0], "caught", phases="focused", seconds=3.1),
                                            result(labels(4)[2], "survived", seconds=40)])
    carried, notes = mc.carry_results([saved], mutants)
    assert carried == {labels(4)[0]: result(labels(4)[0], "caught", phases="focused", seconds=3.1, carried=True),
                       labels(4)[2]: result(labels(4)[2], "survived", seconds=40, carried=True)}
    assert notes[-1] == "resume: 2 result(s) carried: 1 caught, 1 survived, 0 survived-flaky, 0 hung"


def test_resume_from_a_log_takes_the_file_from_the_list(tmp_path, monkeypatch):
    mutants = [("core/a.py", "a", "b", "a: one"), ("server.py", "a", "b", "a: two")]
    monkeypatch.setattr(mc, "MUTANTS", mutants)
    log = tmp_path / "run.log"
    log.write_text("running 2 mutants\nSURVIVED    a: two :: 9 passed in 3s\n", encoding="utf-8")
    carried, _ = mc.carry_results([str(log)], mutants)
    assert carried == {"a: two": {"label": "a: two", "file": "server.py", "outcome": "survived",
                                  "detail": "9 passed in 3s", "carried": True}}


@pytest.mark.parametrize("order, winner", [(("save", "log"), "hung"), (("log", "save"), "caught")])
def test_the_later_file_wins_a_disagreement(tmp_path, listed, order, winner):
    mutants = listed(["a: one", "a: two", "a: three"])
    files = {"save": save_file(tmp_path / "s.json", [result("a: one", "caught"), result("a: two", "caught")]),
             "log": str(tmp_path / "run.log")}
    Path(files["log"]).write_text("HUNG        a: one :: no result after 900s\nCAUGHT      a: three :: 1 failed\n",
                                  encoding="utf-8")
    carried, _ = mc.carry_results([files[k] for k in order], mutants)
    assert carried["a: one"]["outcome"] == winner
    assert {k: v["outcome"] for k, v in carried.items() if k != "a: one"} == {"a: two": "caught", "a: three": "caught"}


def test_a_later_line_of_one_log_wins_too(tmp_path, listed):
    mutants = listed(["a: one"])
    log = tmp_path / "run.log"  # two runs appended to one log
    log.write_text("HUNG        a: one :: no result after 900s\nCAUGHT      a: one :: 1 failed\n", encoding="utf-8")
    assert mc.carry_results([str(log)], mutants)[0]["a: one"]["outcome"] == "caught"


def test_a_result_that_is_not_carried_does_not_undo_an_earlier_one(tmp_path, listed):
    mutants = listed(["a: one", "a: two"])
    first = save_file(tmp_path / "a.json", [result("a: one", "caught")])
    later = save_file(tmp_path / "b.json", [result("a: one", "not-applied"), result("a: two", "not-applied"),
                                            result("a: two", "stopped")])
    carried, notes = mc.carry_results([first, later], mutants)
    assert list(carried) == ["a: one"] and carried["a: one"]["outcome"] == "caught"
    assert f"resume: {later}: 3 result(s), 0 final, 3 not carried (not applied or other)" in notes


@pytest.mark.parametrize("outcome", ["caught", "survived", "survived-flaky", "hung"])
def test_each_final_outcome_is_carried(tmp_path, listed, outcome):
    mutants = listed(["a: one"])
    assert list(mc.carry_results([save_file(tmp_path / "s.json", [result("a: one", outcome)])], mutants)[0]) == ["a: one"]


def test_rerun_hung_leaves_the_hung_ones_to_run_again(tmp_path, listed):
    mutants = listed(["a: one", "a: two"])
    saved = save_file(tmp_path / "s.json", [result("a: one", "hung"), result("a: two", "caught")])
    assert set(mc.carry_results([saved], mutants)[0]) == {"a: one", "a: two"}
    carried, notes = mc.carry_results([saved], mutants, rerun_hung=True)
    assert set(carried) == {"a: two"}
    assert "resume: 1 hung planted bug(s) run again (--rerun-hung)" in notes


def test_rerun_hung_drops_a_label_whose_latest_result_is_hung(tmp_path, listed):
    mutants = listed(["a: one"])
    first = save_file(tmp_path / "a.json", [result("a: one", "caught")])
    later = save_file(tmp_path / "b.json", [result("a: one", "hung")])
    assert mc.carry_results([first, later], mutants, rerun_hung=True)[0] == {}


def test_a_label_no_longer_listed_is_reported_once_and_ignored(tmp_path, listed):
    mutants = listed(["a: one"])
    gone = [result("a: gone", "caught")]
    carried, notes = mc.carry_results([save_file(tmp_path / "a.json", gone), save_file(tmp_path / "b.json", gone)],
                                      mutants)
    assert carried == {}
    assert [n for n in notes if "no longer" in n] == ["resume: no longer in the list, ignored: a: gone"]


def test_a_label_outside_the_selection_is_left_out(tmp_path, listed):
    every = listed(["a: one", "b: two"])
    saved = save_file(tmp_path / "s.json", [result("a: one", "caught"), result("b: two", "caught")])
    carried, notes = mc.carry_results([saved], mc.select_mutants(every, prefix="a:"))
    assert list(carried) == ["a: one"]
    assert "resume: 1 carried result(s) outside this selection (--only/--prefix), left out" in notes


@pytest.mark.parametrize("text, why", [
    ("[{\"label\": \"a: one\", \"outcome\": \"caught\"}", "not valid JSON"),  # a save cut short
    ("{\"label\": \"a: one\"}", "not a --save file"),
    ("[{\"label\": \"a: one\"}]", "not a --save file"),
    ("[\"a: one\"]", "not a --save file"),
])
def test_a_broken_save_file_is_refused_not_read_as_an_empty_log(tmp_path, listed, text, why):
    mutants = listed(["a: one"])
    broken = tmp_path / "s.json"
    broken.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=why):
        mc.carry_results([str(broken)], mutants)


# --- main() with fake runs -------------------------------------------------------------------------------------------
class Killed(Exception):
    """The PC restarting under the run."""


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    """main() on a one-file copy with fake pytest and fake planted-bug runs. run(n, *argv, outcomes=..., kill_at=None,
    on_mutant=None) plants `n` bugs labelled labels(n); each gets outcomes.get(label, "caught"). Returns what ran, the
    coverage first passes, the test maps the runs were given and the exit code."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    monkeypatch.setattr(mc, "COPY_DIRS", [])
    monkeypatch.setattr(mc, "COPY_FILES", ["pytest.ini"])
    monkeypatch.setattr(mc, "REPO", repo)
    monkeypatch.setattr(mc, "PYTEST", mc.PYTEST)
    monkeypatch.setattr(mc, "REQUIRE_TEST_FILES", False)
    monkeypatch.setattr(mc, "stop_children", lambda workdirs: [])
    monkeypatch.setattr(mc._run_progress(), "BEAT_S", None)  # no heartbeat thread (a killed run never closes)
    reads = []

    def fake_read(data, workdir, *extra):
        reads.append(1)
        return {f: dict(by_line) for f, by_line in TEST_MAP.items()}
    monkeypatch.setattr(mc, "read_coverage_map", fake_read)
    monkeypatch.setattr(mc, "collect_ids", lambda workdir, timeout: list(IDS))
    checkout = tmp_path / "checkout"

    def run(n, *argv, outcomes=None, kill_at=None, on_mutant=None, first_pass="survived", names=None):
        names = names or labels(n)
        monkeypatch.setattr(mc, "MUTANTS", [("x.py" if i % 2 else "y.py", "a", "b", name)
                                            for i, name in enumerate(names)])
        ran, passes, maps = [], [], []
        reads.clear()

        def fake_pytest(workdir, timeout, extra_args, cov_args=None, env=None, **kw):
            if env and "COVERAGE_FILE" in env:
                Path(env["COVERAGE_FILE"]).touch()
                passes.append(1)
            return first_pass, "5 passed", 0 if first_pass == "survived" else 3

        def fake_mutant(workdir, mutant, timeout, extra_args, test_map=None, test_files=None, everything=None,
                        referencing=None, order=None, flaky=frozenset(), *rest):
            if kill_at is not None and len(ran) == kill_at:
                raise Killed()
            if on_mutant:
                on_mutant(len(ran))
            ran.append(mutant[3])
            maps.append((test_map, order, flaky))
            return {"label": mutant[3], "file": mutant[0], "outcome": (outcomes or {}).get(mutant[3], "caught"),
                    "detail": f"1 failed in 2s [first failure: tests/test_x.py::t{len(ran)}]", "phases": "focused",
                    "focused": 2, "seconds": 2.0}

        monkeypatch.setattr(mc, "run_pytest", fake_pytest)
        monkeypatch.setattr(mc, "run_mutant", fake_mutant)
        monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / "scratch"), "--jobs", "1",
                                         "--progress-root", str(checkout), *argv])
        code = mc.main()
        return types.SimpleNamespace(code=code, ran=ran, passes=len(passes), reads=len(reads), maps=maps)
    run.repo, run.checkout = repo, checkout
    return run


def test_a_resumed_run_skips_the_carried_and_saves_them_marked(run_main, tmp_path, capsys):
    names = labels(5)
    earlier = save_file(tmp_path / "earlier.json", [result(names[1], "caught", phases="focused+full"),
                                                    result(names[3], "survived", phases="focused+full")])
    out = tmp_path / "out.json"
    got = run_main(5, "--resume", earlier, "--save", str(out), outcomes={names[3]: "survived"})
    assert got.ran == [names[0], names[2], names[4]]
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert [r["label"] for r in saved] == names  # the list's order, carried and new together
    assert [r.get("carried", False) for r in saved] == [False, True, False, True, False]
    log = capsys.readouterr().out
    assert "5 mutants in" in log and "4 caught, 1 survived" in log
    assert "  carried from earlier runs: 2 (in the counts above); run now: 3" in log
    assert f"  PROBLEM: survived: {names[3]}" in log
    assert "  test runs: 3 focused\n" in log  # the carried ones (focused+full) ran in an earlier run
    assert got.code == 1  # a carried survivor is a problem like any other


def test_carried_results_are_not_logged_as_new_result_lines(run_main, tmp_path, capsys):
    names = labels(3)
    run_main(3, "--resume", save_file(tmp_path / "e.json", [result(names[0], "caught")]))
    lines = [mc.parse_result_line(line) for line in capsys.readouterr().out.splitlines()]
    assert [p[1] for p in lines if p] == names[1:]


def test_a_carried_hung_one_is_a_problem_but_never_starts_the_early_stop(run_main, tmp_path, capsys):
    names = labels(6)
    earlier = save_file(tmp_path / "e.json", [result(n, "hung", "no result after 900s") for n in names[:3]])
    got = run_main(6, "--resume", earlier)
    assert got.ran == names[3:]  # three carried timeouts do not stop the run
    assert got.code == 1 and mc.EARLY_STOP_MESSAGE not in capsys.readouterr().out


def test_rerun_hung_runs_them_again_in_this_run(run_main, tmp_path):
    names = labels(3)
    earlier = save_file(tmp_path / "e.json", [result(names[0], "hung"), result(names[1], "caught")])
    assert run_main(3, "--resume", earlier, "--rerun-hung").ran == [names[0], names[2]]


def test_rerun_hung_without_resume_is_a_usage_error(run_main):
    with pytest.raises(SystemExit) as stop:
        run_main(2, "--rerun-hung")
    assert stop.value.code == 2


def test_an_unreadable_resume_file_stops_before_anything_runs(run_main, tmp_path, capsys):
    with pytest.raises(SystemExit) as stop:
        run_main(2, "--resume", str(tmp_path / "missing.json"))
    assert stop.value.code == 2 and "--resume:" in capsys.readouterr().err


def test_nothing_left_skips_the_first_pass_and_still_saves_and_counts(run_main, tmp_path, capsys):
    names = labels(3)
    earlier = save_file(tmp_path / "e.json", [result(n, "caught") for n in names])
    out = tmp_path / "out.json"
    got = run_main(3, "--resume", earlier, "--save", str(out), "--map-cache", str(tmp_path / "cache"))
    assert (got.code, got.ran, got.passes, got.reads) == (0, [], 0, 0)
    log = capsys.readouterr().out
    assert "resume: nothing left to run (no first pass)" in log and "3 mutants in" in log
    assert "unmutated copy passes" not in log and "test map" not in log
    assert [r["label"] for r in json.loads(out.read_text(encoding="utf-8"))] == names


def test_list_shows_what_is_left(run_main, tmp_path, capsys):
    names = labels(4)
    run_main(4, "--list", "--resume", save_file(tmp_path / "e.json", [result(names[2], "caught")]))
    out = capsys.readouterr()
    assert out.out.splitlines() == [names[0], names[1], names[3], "3 mutants"]
    assert "resume: 1 result(s) carried" in out.err


def test_resume_does_not_go_with_check(run_main, tmp_path, capsys):
    with pytest.raises(SystemExit) as stop:
        run_main(2, "--check", "--resume", save_file(tmp_path / "e.json", []))
    assert stop.value.code == 2 and "--resume goes with a run or --list" in capsys.readouterr().err


@pytest.mark.parametrize("flag", [["--resume", "e.json"], ["--map-cache", "c"]])
def test_merge_refuses_the_run_only_flags(monkeypatch, capsys, flag):
    monkeypatch.setattr("sys.argv", ["mutation_check.py", "--merge", "a.json", *flag])
    with pytest.raises(SystemExit) as stop:
        mc.main()
    assert stop.value.code == 2 and "--merge runs nothing" in capsys.readouterr().err


# --- shards: the split is over the whole selection (5.3 FX1 per-machine resume) ---------------------------------------
def test_two_machines_with_an_earlier_whole_run_split_the_whole_list_and_the_merge_is_whole(run_main, tmp_path, capsys):
    names = labels(10)
    done = [names[k] for k in (0, 1, 2, 3, 5, 8)]  # the leftover work is uneven in the list
    earlier = save_file(tmp_path / "e.json", [result(n, "caught") for n in done])
    first = run_main(10, "--resume", earlier, "--shard", "1/2", "--save", str(tmp_path / "a.json"))
    second = run_main(10, "--resume", earlier, "--shard", "2/2", "--save", str(tmp_path / "b.json"))
    again = run_main(10, "--resume", earlier, "--shard", "1/2", "--save", str(tmp_path / "a2.json"))
    left = [n for n in names if n not in done]
    assert sorted(first.ran + second.ran) == left and not set(first.ran) & set(second.ran)
    share1 = [n for k, n in enumerate(names) if k % 2 == 0]  # ranked by label: shard 1 holds ranks 0, 2, 4, ...
    assert first.ran == [n for n in share1 if n not in done]  # its own share of the whole list, less what is done
    assert again.ran == first.ran  # every machine computes the same split from the same files
    assert "shard 1/2: 5 of 10 selected mutants (2 left to run, 3 carried)" in capsys.readouterr().err
    a = json.loads((tmp_path / "a.json").read_text(encoding="utf-8"))
    b = json.loads((tmp_path / "b.json").read_text(encoding="utf-8"))
    assert [r["label"] for r in a] == share1  # each shard saves its own share, carried and new
    assert sorted(r["label"] for r in a + b) == names  # each label in exactly one shard's save
    assert mc.merge_main([str(tmp_path / "a.json"), str(tmp_path / "b.json")], None, None) == 0


@pytest.mark.parametrize("saves", ["own", "both", "other", "both reversed"])
def test_one_shard_resumed_alone_runs_only_its_own_unfinished_whatever_the_saves_hold(run_main, tmp_path, saves):
    """The 5.2 stage-end shape: two machines, shard 1 killed midway, shard 2 finished. Shard 1 is resumed alone from
    any mix of the saves: it runs exactly its own unfinished planted bugs, none of shard 2's, none twice, none dropped,
    and the merge of the two shards' saves is the whole list."""
    names = labels(9)
    a, b = tmp_path / "s1.json", tmp_path / "s2.json"
    with pytest.raises(Killed):
        run_main(9, "--shard", "1/2", "--save", str(a), kill_at=2)
    killed = [r["label"] for r in json.loads(a.read_text(encoding="utf-8"))]
    second = run_main(9, "--shard", "2/2", "--save", str(b))
    files = {"own": [a], "both": [a, b], "other": [b], "both reversed": [b, a]}[saves]
    resumed_save = tmp_path / "s1-resumed.json"
    got = run_main(9, "--shard", "1/2", "--resume", *map(str, files), "--save", str(resumed_save))
    share1 = [n for k, n in enumerate(names) if k % 2 == 0]
    share2 = [n for k, n in enumerate(names) if k % 2 == 1]
    assert len(killed) == 2 and second.ran == share2
    expect = share1 if saves == "other" else [n for n in share1 if n not in killed]
    assert got.ran == expect  # only shard 1's own unfinished ones
    assert not set(got.ran) & set(second.ran)  # never one of shard 2's
    saved1 = [r["label"] for r in json.loads(resumed_save.read_text(encoding="utf-8"))]
    assert saved1 == share1  # its whole share: carried plus new, nothing of shard 2's carried in
    ran_once = (killed if saves != "other" else []) + got.ran + second.ran
    assert sorted(ran_once) == names and len(set(ran_once)) == len(ran_once)  # none twice, none dropped
    assert mc.merge_main([str(resumed_save), str(b)], None, None) == 0


def test_the_shards_together_are_the_list_once_each():
    names = labels(11)
    mutants = [("x.py", "a", "b", n) for n in reversed(names)]  # the list's order is not the label order
    for n in (1, 2, 3, 4):
        union = [m[3] for i in range(1, n + 1) for m in mc.shard_mutants(mutants, i, n)]
        assert sorted(union) == sorted(names) and len(union) == len(names)


# --- saving as it goes -----------------------------------------------------------------------------------------------
def test_the_save_is_a_valid_file_after_every_planted_bug(run_main, tmp_path):
    names = labels(5)
    out = tmp_path / "out.json"
    earlier = save_file(tmp_path / "e.json", [result(names[2], "caught")])
    seen = []

    def look(n):
        seen.append([r["label"] for r in json.loads(out.read_text(encoding="utf-8"))])
    run_main(5, "--resume", earlier, "--save", str(out), on_mutant=look)
    # before each planted bug: the carried one and every one finished so far, in the list's order
    assert seen == [[names[2]], [names[0], names[2]], [names[0], names[1], names[2]],
                    [names[0], names[1], names[2], names[3]]]
    assert not list(tmp_path.glob("out.json.*.tmp"))  # no temp file left


def test_the_save_is_compact_while_the_run_goes_and_indented_at_the_end(run_main, tmp_path):
    out = tmp_path / "out.json"
    during = []
    run_main(3, "--save", str(out), on_mutant=lambda n: during.append(out.read_text(encoding="utf-8")))
    assert all("\n" not in text for text in during)  # rewritten after every planted bug: kept small
    assert out.read_text(encoding="utf-8").startswith("[\n {")  # the final save as before (indent 1)


def test_the_package_versions_name_the_test_packages_and_the_environment():
    found = mc.package_versions()
    assert found["prefix"] == sys.prefix and found["pytest"] == pytest.__version__
    assert set(found) == {"prefix", *mc.TEST_PACKAGES}


def test_a_run_killed_midway_keeps_what_finished(run_main, tmp_path):
    names = labels(6)
    out = tmp_path / "out.json"
    with pytest.raises(Killed):
        run_main(6, "--save", str(out), kill_at=4)
    saved = json.loads(out.read_text(encoding="utf-8"))  # still parses
    assert [r["label"] for r in saved] == names[:4]


def test_a_failed_save_never_stops_the_run_and_warns_once(run_main, tmp_path, monkeypatch, capsys):
    real = mc.write_json_atomic
    calls = []

    def flaky_write(path, value, indent=1):
        calls.append(1)
        if len(calls) in (2, 3):
            raise PermissionError("held by a reader")
        real(path, value, indent)
    monkeypatch.setattr(mc, "write_json_atomic", flaky_write)
    out = tmp_path / "out.json"
    got = run_main(4, "--save", str(out))
    assert got.code == 0 and len(got.ran) == 4
    assert len(json.loads(out.read_text(encoding="utf-8"))) == 4  # the final save holds everything
    assert capsys.readouterr().err.count("--save: not written this time (PermissionError)") == 1


def test_write_json_atomic_retries_a_refused_replace(tmp_path, monkeypatch):
    target = tmp_path / "s.json"
    real_replace = mc.os.replace
    tries = []

    def replace(src, dst):
        tries.append(1)
        if len(tries) < mc.SAVE_TRIES:
            raise PermissionError("held")
        real_replace(src, dst)
    monkeypatch.setattr(mc.os, "replace", replace)
    mc.write_json_atomic(target, [1])
    assert json.loads(target.read_text(encoding="utf-8")) == [1] and len(tries) == mc.SAVE_TRIES


def test_write_json_atomic_gives_up_cleanly(tmp_path, monkeypatch):
    def replace(src, dst):
        raise PermissionError("held")
    monkeypatch.setattr(mc.os, "replace", replace)
    with pytest.raises(PermissionError):
        mc.write_json_atomic(tmp_path / "s.json", [1])
    assert list(tmp_path.iterdir()) == []  # the temp file went too


# --- the progress file ---------------------------------------------------------------------------------------------
def test_progress_counts_the_carried_but_estimates_only_what_is_left(tmp_path):
    carried = [result(f"c{i}", "caught", carried=True) for i in range(5)] + [result("h", "hung", carried=True)]
    progress = mc.Progress(tmp_path, total=4, jobs=1, beat_s=None, carried=carried)
    progress.start()
    read = lambda: json.loads(progress.path.read_text(encoding="utf-8"))  # noqa: E731
    start = read()
    assert (start["done"], start["total"], start["caught"], start["timed_out"], start["failed"]) == (6, 10, 5, 1, 1)
    assert start["minutes_left"] is None  # no estimate from carried results (they took no time here)
    for _ in range(2):
        progress.record(result("n", "caught", seconds=60))
    assert read()["minutes_left"] is None  # still fewer than three of this run's own
    progress.record(result("n", "survived", seconds=60))
    state = read()
    assert (state["done"], state["total"], state["caught"], state["survived"], state["failed"]) == (9, 10, 7, 1, 2)
    assert state["minutes_left"] == 1.0  # one left at 60 s, not 1 + the carried
    assert progress.outcomes() == ["caught", "caught", "survived"]  # the early stop sees only this run's
    progress.close()


def test_the_live_file_of_a_resumed_run_counts_from_the_carried(run_main, tmp_path):
    names = labels(4)
    earlier = save_file(tmp_path / "e.json", [result(n, "caught") for n in names[:2]])
    states = []

    def look(n):
        files = list((run_main.checkout / ".mc").glob("test-progress-*.json"))
        states.append(json.loads(files[0].read_text(encoding="utf-8")))
    run_main(4, "--resume", earlier, on_mutant=look)
    assert [(s["done"], s["total"]) for s in states] == [(2, 4), (3, 4)]


# --- the test-map cache ----------------------------------------------------------------------------------------------
def test_the_test_map_survives_the_cache_round_trip():
    assert mc.decode_test_map(json.loads(json.dumps(mc.encode_test_map(TEST_MAP)))) == TEST_MAP
    encoded = mc.encode_test_map(TEST_MAP)
    assert len(encoded["sets"]) == 3 and encoded["tests"] == sorted(mc.all_tests_in(TEST_MAP))


def test_the_tree_digest_follows_content_names_and_new_files(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    for root in (one, two):
        (root / "core").mkdir(parents=True)
        (root / "core" / "a.py").write_text("A = 1\n", encoding="utf-8")
    assert mc.tree_digest(one) == mc.tree_digest(two)  # where the copy is does not matter
    base = mc.tree_digest(one)
    (two / mc.MAP_FILE).write_bytes(b"coverage data")  # the first pass's own output is not an input
    assert mc.tree_digest(two) == base
    (one / "core" / "a.py").write_text("A = 2\n", encoding="utf-8")
    assert mc.tree_digest(one) != base
    (one / "core" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (one / "core" / "a.py").rename(one / "core" / "b.py")
    assert mc.tree_digest(one) != base
    (one / "core" / "b.py").rename(one / "core" / "a.py")
    (one / "core" / "c.py").write_text("", encoding="utf-8")
    assert mc.tree_digest(one) != base


def test_a_matching_cache_skips_the_first_pass(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    first = run_main(3, "--map-cache", str(cache))
    assert (first.passes, first.reads) == (1, 1)
    built_log = capsys.readouterr().out
    assert "test map cache: not reused (none stored yet); building it" in built_log
    assert "test map cache: stored for later runs" in built_log
    second = run_main(3, "--map-cache", str(cache))
    assert (second.passes, second.reads) == (0, 0)  # no coverage pass, no coverage read
    log = capsys.readouterr().out
    assert "test map reused (built " in log and "unmutated copy passes" not in log
    assert [m for m in second.maps] == [m for m in first.maps]  # the same map, order and flaky list reached the runs
    assert second.maps[0][0] == TEST_MAP


def test_the_flaky_list_is_cached_with_the_map(run_main, tmp_path, monkeypatch, capsys):
    def flaky_first_pass(workdir, *rest):
        (workdir / mc.MAP_FILE).touch()
        return "survived", "5 passed", ["tests/test_x.py::test_b"]
    monkeypatch.setattr(mc, "first_pass", flaky_first_pass)
    cache = tmp_path / "cache"
    run_main(2, "--map-cache", str(cache))
    capsys.readouterr()
    monkeypatch.setattr(mc, "first_pass", lambda *a, **k: pytest.fail("the first pass ran again"))
    again = run_main(2, "--map-cache", str(cache), "--no-precheck")  # 5.2 FF: a cache hit's pre-check is a first pass
    assert again.maps[0][2] == frozenset({"tests/test_x.py::test_b"})
    assert "flaky in the first pass: 1 test(s)" in capsys.readouterr().out


@pytest.mark.parametrize("change, why", [
    ("tree", "the copied code and tests changed"),
    ("python", "another Python version"),
    ("packages", "other test packages"),
    ("deselect", "another --deselect list"),
    ("test_timeout", "another --test-timeout"),
    ("markers", "another marker filter (--with-timing-tests)"),  # 5.3 E4 fix 1
])
def test_any_change_of_the_key_rebuilds_and_says_why(run_main, tmp_path, monkeypatch, capsys, change, why):
    cache = tmp_path / "cache"
    run_main(2, "--map-cache", str(cache))
    capsys.readouterr()
    argv = ["--map-cache", str(cache)]
    if change == "tree":
        (run_main.repo / "pytest.ini").write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
    elif change == "python":
        monkeypatch.setattr(mc, "PYTHON_VERSION", "3.99.0 (another build)")
    elif change == "packages":
        monkeypatch.setattr(mc, "package_versions", lambda: {"prefix": "C:/another-venv", "pytest": "99.0"})
    elif change == "deselect":
        argv += ["--deselect", "tests/test_x.py::test_a"]
    elif change == "markers":
        argv += ["--with-timing-tests"]
    else:
        argv += ["--test-timeout", "120"]
    again = run_main(2, *argv)
    assert again.passes == 1
    assert f"test map cache: not reused ({why}); building it" in capsys.readouterr().out
    third = run_main(2, *argv)  # rebuilt and stored under the new key
    assert third.passes == 0


def test_the_deselect_order_does_not_matter(run_main, tmp_path):
    cache = tmp_path / "cache"
    run_main(1, "--map-cache", str(cache), "--deselect", "b", "--deselect", "a")
    assert run_main(1, "--map-cache", str(cache), "--deselect", "a", "--deselect", "b").passes == 0


def corrupt(path, how):
    data = json.loads(path.read_text(encoding="utf-8"))
    if how == "garbage":
        path.write_bytes(b"\x00\xffnot json")
    elif how == "cut short":
        text = path.read_text(encoding="utf-8")
        path.write_text(text[:len(text) // 2], encoding="utf-8")
    elif how == "wrong version":
        path.write_text(json.dumps({**data, "v": 99}), encoding="utf-8")
    elif how == "flaky not a list":
        path.write_text(json.dumps({**data, "flaky": "tests/x.py::t"}), encoding="utf-8")
    elif how == "a set index out of range":
        data["map"]["files"]["x.py"]["1"] = 999
        path.write_text(json.dumps(data), encoding="utf-8")
    elif how == "a list":
        path.write_text("[]", encoding="utf-8")
    elif how == "a key not a dict":
        path.write_text(json.dumps({**data, "key": "x"}), encoding="utf-8")


@pytest.mark.parametrize("how", ["garbage", "cut short", "wrong version", "flaky not a list",
                                 "a set index out of range", "a list", "a key not a dict"])
def test_a_corrupt_cache_is_ignored_and_rebuilt(run_main, tmp_path, capsys, how):
    cache = tmp_path / "cache"
    run_main(2, "--map-cache", str(cache))
    corrupt(cache / mc.MAP_CACHE_NAME, how)
    capsys.readouterr()
    again = run_main(2, "--map-cache", str(cache))
    assert again.passes == 1 and again.code == 0
    assert "test map cache: not reused (a corrupt or partial file was ignored (" in capsys.readouterr().out
    assert run_main(2, "--map-cache", str(cache)).passes == 0  # rewritten whole


def test_a_failed_first_pass_stores_no_cache(run_main, tmp_path):
    cache = tmp_path / "cache"
    assert run_main(2, "--map-cache", str(cache), first_pass="caught").code == 2
    assert not (cache / mc.MAP_CACHE_NAME).exists()


def test_a_failed_first_pass_leaves_an_old_save_alone(run_main, tmp_path):
    out = tmp_path / "out.json"
    save_file(out, [result(labels(2)[0], "caught")])
    before = out.read_bytes()
    assert run_main(2, "--save", str(out), first_pass="caught").code == 2
    assert out.read_bytes() == before


def test_the_cache_is_not_used_without_a_test_map(run_main, tmp_path, capsys):
    cache = tmp_path / "cache"
    run_main(2, "--map-cache", str(cache), "--full")
    assert "test map cache: not used (test files after -- or --full" in capsys.readouterr().out
    assert not cache.exists()


def test_an_unwritable_cache_folder_does_not_stop_the_run(run_main, tmp_path, capsys):
    blocker = tmp_path / "cache"
    blocker.write_text("a file, not a folder", encoding="utf-8")
    got = run_main(2, "--map-cache", str(blocker))
    assert got.code == 0 and len(got.ran) == 2
    assert "test map cache: not stored (" in capsys.readouterr().out


# --- done when: killed, restarted with --resume and --map-cache --------------------------------------------------
def test_a_killed_run_resumed_with_its_save_and_the_cache_ends_as_one_whole_run(run_main, tmp_path, capsys):
    names = labels(8)
    outcomes = {names[2]: "survived", names[5]: "hung", names[6]: "survived-flaky"}
    whole = tmp_path / "whole.json"
    run_main(8, "--save", str(whole), "--map-cache", str(tmp_path / "c1"), outcomes=outcomes)
    part = tmp_path / "part.json"
    with pytest.raises(Killed):
        run_main(8, "--save", str(part), "--map-cache", str(tmp_path / "c2"), outcomes=outcomes, kill_at=4)
    capsys.readouterr()
    resumed = run_main(8, "--resume", str(part), "--save", str(part), "--map-cache", str(tmp_path / "c2"),
                       outcomes=outcomes)
    log = capsys.readouterr().out
    assert resumed.passes == 0 and "test map reused (built " in log  # the first pass was skipped
    assert resumed.ran == names[4:]  # the finished ones were skipped
    # the details name which run of the fake did it: compare without them, everything else must be identical
    def same(results):
        return [{k: v for k, v in r.items() if k != "detail"} for r in strip_carried(results)]
    final = json.loads(part.read_text(encoding="utf-8"))
    assert same(final) == same(json.loads(whole.read_text(encoding="utf-8")))
    assert [r.get("carried", False) for r in final] == [True] * 4 + [False] * 4


# --- a realistic log ---------------------------------------------------------------------------------------------
def realistic_log(n=360):
    """A killed stage-end shard's log, shape only: the header and first-pass lines, hundreds of mixed results (many
    caught, every 7th hung, some survived, one flaky survivor, a few not applied), stderr noise, two appended runs'
    lines for one label, and a last line cut short. Returns (text, the labels, expected outcome per label)."""
    names = [f"hr: settings: case {i} with 'quotes' and a: colon" if i % 5 else f"ws: field {i} allowed" for i in range(n)]
    names[17] = "tl: adapter: an option value with :: reads as a node id"
    names[18] = "tl: a :: b split"
    lines = [
        "$ C:\\venv\\Scripts\\python.exe tools\\mutation_check.py C:\\mc-scratch --all-tests --jobs 6 --timeout 900 "
        "--shard 1/3 --save C:\\mc-results\\shard1.json",
        "shard 1/3: 1784 of 5350 selected mutants",
        "unmutated copy passes: 5 failed, 5312 passed in 2398.11s (0:39:58) (the 5 failed test(s) passed on a retry) "
        "(first pass 2411s)",
        "flaky in the first pass: 2 test(s), passed on a retry (the test map includes the retry; a mutant caught only by "
        "one of them is re-run): tests/test_a.py::test_one, tests/test_b.py::test_two[x - y]",
        "test map: 412 files, 5317 tests, built in 2530s; whole suite at once for no file",
        "running 1784 mutants with 6 worker(s), timeout 900s each, targeted tests first (--full for the old one-run "
        "behaviour)",
    ]
    expected = {}
    for i, name in enumerate(names):
        if i % 7 == 3:
            outcome, detail = "hung", "no result after 900s"
        elif i % 41 == 9:
            outcome, detail = "survived", "5317 passed, 12 skipped in 1622.40s (0:27:02)"
        elif i == 101:
            outcome, detail = "survived-flaky", "caught only by the flaky tests/test_a.py::test_one; the re-run " \
                "survived: 5317 passed in 1500.00s"
        elif i % 53 == 11:
            outcome, detail = "not-applied", "text not found"
        else:
            outcome, detail = "caught", f"1 failed, {i % 30} passed in {60 + i % 9}.61s (0:01:07) [first failure: " \
                f"tests/test_case_{i % 13}.py::test_it[a - b]]"
        lines.append(mc.result_line({"label": name, "outcome": outcome, "detail": detail}))
        if outcome != "not-applied":
            expected[name] = outcome
        if i % 50 == 25:
            lines += ["", "C:\\venv\\Lib\\site-packages\\coverage\\control.py:892: CoverageWarning: No data was "
                      "collected. (no-data-collected)", "  self._warn(\"No data was collected.\")"]
    lines.append(mc.result_line({"label": "hr: a planted bug since retired", "outcome": "caught", "detail": "x"}))
    lines.append(mc.result_line({"label": names[3], "outcome": "caught", "detail": "a later run's line"}))
    expected[names[3]] = "caught"  # the later line wins
    lines.append("CAUGHT      hr: settings: case 359 with 'quo")  # the restart cut the last line short
    return "\n".join(lines) + "\n", names, expected


@pytest.mark.parametrize("encoding, newline", [("utf-8", "\n"), ("utf-8", "\r\n"), ("utf-16", "\r\n")])
def test_a_realistic_killed_log_is_carried_exactly(tmp_path, listed, encoding, newline):
    text, names, expected = realistic_log()
    mutants = listed(names)
    log = tmp_path / "shard1.log"
    log.write_bytes(text.replace("\n", newline).encode(encoding))
    carried, notes = mc.carry_results([str(log)], mutants)
    assert {k: v["outcome"] for k, v in carried.items()} == expected
    assert carried[names[17]]["label"] == names[17] and carried[names[18]]["outcome"] == expected[names[18]]
    assert "resume: no longer in the list, ignored: hr: a planted bug since retired" in notes
    assert sum(1 for v in expected.values() if v == "hung") > 40 and len(expected) > 300


def test_a_realistic_log_resumes_only_what_is_left(run_main, tmp_path, capsys):
    text, names, expected = realistic_log(150)
    log = tmp_path / "shard1.log"
    log.write_text(text, encoding="utf-8")
    out = tmp_path / "out.json"
    got = run_main(len(names), "--resume", str(log), "--save", str(out), names=names)
    assert got.ran == [n for n in names if n not in expected]  # the not-applied ones run again; nothing else
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert [r["label"] for r in saved] == names
    assert {r["label"]: r["outcome"] for r in saved if r.get("carried")} == expected
    assert got.code == 1  # the carried hung and survived ones are problems


# --- end to end: a real child process killed and restarted ---------------------------------------------------------
TINY_MUTANTS = '''T = "core/calc.py"
MUTANTS = [
    (T, "return a + b", "return a - b", "rse: add subtracts"),
    (T, "return a * b", "return a + b", "rse: mul adds"),
    (T, "return a > b", "return a >= b", "rse: bigger takes equal"),
    (T, "return abs(a)", "return a", "rse: size keeps the sign"),
    (T, "return a // b", "return a / b", "rse: div is not whole"),
    (T, "PAUSE = 0.4", "PAUSE = 0.5", "rse: a longer pause"),
]
EQUIVALENT = {"rse: a longer pause": "only the pause changes"}
'''


@pytest.fixture
def tiny(tmp_path):
    """A tiny repo, and a copy of the tool beside its own planted-bug folder (the tool's folder is its own)."""
    repo = tmp_path / "repo"
    for name in mc.COPY_DIRS:
        (repo / name).mkdir(parents=True)
    (repo / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n", encoding="utf-8")
    (repo / "core" / "calc.py").write_text(
        "PAUSE = 0.4\n\n\ndef add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n\n\n"
        "def bigger(a, b):\n    return a > b\n\n\ndef size(a):\n    return abs(a)\n\n\ndef div(a, b):\n    return a // b\n",
        encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "import sys, time\nsys.path.insert(0, 'core')\nimport calc\n\n\n"
        "def test_add():\n    time.sleep(calc.PAUSE)\n    assert calc.add(2, 3) == 5\n\n\n"
        "def test_mul():\n    assert calc.mul(2, 3) == 6\n\n\n"
        "def test_bigger():\n    assert calc.bigger(3, 2) and not calc.bigger(2, 2)\n\n\n"
        "def test_size():\n    assert calc.size(-2) == 2\n\n\n"
        "def test_div():\n    assert calc.div(7, 2) == 3\n", encoding="utf-8")
    tool = tmp_path / "tool"
    (tool / "mutants").mkdir(parents=True)
    for name in ("mutation_check.py", "test_queue.py", "run_progress.py"):
        shutil.copy(ROOT / "tools" / name, tool / name)
    (tmp_path / "core").mkdir(exist_ok=True)  # 5.3 FX1: the one safe save, beside the tool as in a checkout
    shutil.copy(ROOT / "core" / "atomic_write.py", tmp_path / "core" / "atomic_write.py")
    (tool / "mutants" / "tiny.py").write_text(TINY_MUTANTS, encoding="utf-8")
    return types.SimpleNamespace(repo=repo, tool=tool / "mutation_check.py", root=tmp_path)


def tool_command(tiny, scratch, *argv):
    return [sys.executable, str(tiny.tool), str(tiny.root / scratch), "--repo", str(tiny.repo), "--all-tests",
            "--prefix", "rse:", "--jobs", "1", "--timeout", "60", "--progress-root", str(tiny.root / "checkout"),
            *argv]


def test_a_tool_copy_without_the_safe_save_helper_refuses_a_save_before_anything_runs(tiny):
    """5.3 FX1 review: without ../core/atomic_write.py every save would fail (one warning, then nothing saved for
    hours, then a crash at the end); the run is refused at once instead. --list needs nothing beside the tool."""
    root = tiny.root
    (root / "core" / "atomic_write.py").unlink()
    refused = children.run(tool_command(tiny, "s0", "--save", str(root / "whole.json")), capture_output=True,
                           text=True, timeout=120)
    assert refused.returncode == 2 and "need core/atomic_write.py" in refused.stderr, refused.stderr[-2000:]
    assert not (root / "s0").exists() and not (root / "whole.json").exists()
    cache = children.run(tool_command(tiny, "s0", "--map-cache", str(root / "cache")), capture_output=True,
                         text=True, timeout=120)
    assert cache.returncode == 2 and "need core/atomic_write.py" in cache.stderr
    listed = children.run([sys.executable, str(tiny.tool), "--list", "--prefix", "rse:", "--save",
                           str(root / "whole.json")], capture_output=True, text=True, timeout=120)
    assert listed.returncode == 0 and "rse:" in listed.stdout, listed.stderr[-2000:]


@pytest.mark.timeout(400)  # three real runs of the tool on a tiny repo: about 25 s quiet, minutes under load
def test_end_to_end_a_killed_child_resumes_without_the_first_pass(tiny):
    root = tiny.root
    whole = children.run(tool_command(tiny, "s1", "--save", str(root / "whole.json")), capture_output=True,
                         text=True, timeout=240)
    assert whole.returncode == 0, whole.stdout[-2000:]
    part, cache = root / "part.json", root / "cache"
    with open(root / "killed.log", "w", encoding="utf-8") as out:
        proc = children.spawn(tool_command(tiny, "s2", "--save", str(part), "--map-cache", str(cache)),
                              stdout=out, stderr=out)
        try:
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    if len(json.loads(part.read_text(encoding="utf-8"))) >= 2:
                        break
                except (OSError, ValueError):  # not there yet (a valid file once there: atomic)
                    pass
                time.sleep(0.05)
        finally:
            children._kill_family(proc)
    saved = json.loads(part.read_text(encoding="utf-8"))
    assert 2 <= len(saved) < 6, "the run was not killed midway"
    assert (cache / mc.MAP_CACHE_NAME).is_file()
    # another scratch folder: the killed run's may still be held for a moment; the cache key does not name the folder
    resumed = children.run(tool_command(tiny, "s3", "--save", str(part), "--map-cache", str(cache),
                                        "--resume", str(part)), capture_output=True, text=True, timeout=240)
    assert resumed.returncode == 0, resumed.stdout[-2000:]
    assert "test map reused (built " in resumed.stdout and "unmutated copy passes" not in resumed.stdout
    ran_again = [p[1] for p in map(mc.parse_result_line, resumed.stdout.splitlines()) if p]
    assert not set(ran_again) & {r["label"] for r in saved}  # the finished ones did not run again
    final = json.loads(part.read_text(encoding="utf-8"))
    expected = json.loads((root / "whole.json").read_text(encoding="utf-8"))
    assert [(r["label"], r["outcome"]) for r in final] == [(r["label"], r["outcome"]) for r in expected]
    assert sum(1 for r in final if r.get("carried")) == len(saved)


# --- 5.2 DF (edge case 3): a narrower run never saves onto the file it resumes ------------------------------------
NAMES_AB = ["rs: a one", "rs: a two", "rs: b one", "rs: b two"]


def test_a_narrower_selection_may_not_save_onto_a_file_holding_the_rest(run_main, tmp_path, capsys):
    earlier = save_file(tmp_path / "e.json", [result(n, "caught") for n in NAMES_AB])
    before = Path(earlier).read_text(encoding="utf-8")
    with pytest.raises(SystemExit) as stop:
        run_main(4, "--prefix", "rs: a", "--resume", earlier, "--save", earlier, names=NAMES_AB)
    assert stop.value.code == 2
    err = capsys.readouterr().err
    assert "--save names a --resume file" in err and "holds 2 result(s) outside this run's part" in err
    assert Path(earlier).read_text(encoding="utf-8") == before  # nothing was touched or run


def test_the_same_file_named_another_way_is_still_refused(run_main, tmp_path):
    earlier = save_file(tmp_path / "e.json", [result(n, "caught") for n in NAMES_AB])
    (tmp_path / "sub").mkdir()
    roundabout = str(tmp_path / "sub" / ".." / "e.json")
    with pytest.raises(SystemExit):
        run_main(4, "--prefix", "rs: b", "--resume", earlier, "--save", roundabout, names=NAMES_AB)


def test_a_narrower_selection_may_save_to_a_new_file(run_main, tmp_path):
    earlier = save_file(tmp_path / "e.json", [result(n, "caught") for n in NAMES_AB])
    got = run_main(4, "--prefix", "rs: a", "--resume", earlier, "--save", str(tmp_path / "new.json"), names=NAMES_AB)
    assert got.code == 0 and got.ran == []
    assert [r["label"] for r in json.loads((tmp_path / "new.json").read_text(encoding="utf-8"))] == NAMES_AB[:2]


def test_a_narrower_selection_may_resume_a_file_that_holds_only_its_own_part(run_main, tmp_path):
    # the usual crash restart: --save run.json --resume run.json with the same --prefix: nothing is outside the part
    earlier = save_file(tmp_path / "e.json", [result(n, "caught") for n in NAMES_AB[:1]])
    got = run_main(4, "--prefix", "rs: a", "--resume", earlier, "--save", earlier, names=NAMES_AB)
    assert got.ran == [NAMES_AB[1]]
    assert [r["label"] for r in json.loads(Path(earlier).read_text(encoding="utf-8"))] == NAMES_AB[:2]


def test_the_whole_list_may_save_onto_its_resume_file(run_main, tmp_path):
    earlier = save_file(tmp_path / "e.json", [result(n, "caught") for n in NAMES_AB[:2]])
    got = run_main(4, "--resume", earlier, "--save", earlier, names=NAMES_AB)
    assert got.ran == NAMES_AB[2:]
    assert [r["label"] for r in json.loads(Path(earlier).read_text(encoding="utf-8"))] == NAMES_AB


def test_a_shard_may_not_save_onto_a_file_holding_the_other_shards_results(run_main, tmp_path, capsys):
    earlier = save_file(tmp_path / "e.json", [result(n, "caught") for n in NAMES_AB])
    with pytest.raises(SystemExit) as stop:
        run_main(4, "--resume", earlier, "--shard", "1/2", "--save", earlier, names=NAMES_AB)
    assert stop.value.code == 2 and "--shard" in capsys.readouterr().err
    assert len(json.loads(Path(earlier).read_text(encoding="utf-8"))) == 4


def test_a_lone_shard_resume_onto_its_own_save_keeps_its_whole_share(run_main, tmp_path):
    # 5.3 FX1: the usual crash restart of one machine (`--save s1.json --resume s1.json --shard 1/2`) is fine now: the
    # split is over the whole list, so the file holds nothing outside the shard's part and nothing is dropped
    own = str(tmp_path / "s1.json")
    with pytest.raises(Killed):
        run_main(6, "--shard", "1/2", "--save", own, kill_at=1)
    got = run_main(6, "--shard", "1/2", "--resume", own, "--save", own)
    assert got.code == 0 and got.ran == labels(6)[2::2]
    assert [r["label"] for r in json.loads(Path(own).read_text(encoding="utf-8"))] == labels(6)[0::2]


def test_save_onto_resume_says_nothing_without_a_save_or_with_another_file(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "MUTANTS", [("x.py", "a", "b", n) for n in NAMES_AB])
    file = save_file(tmp_path / "a.json", [result(n, "caught") for n in NAMES_AB])
    assert mc.save_onto_resume(None, [file], {NAMES_AB[0]}) is None
    assert mc.save_onto_resume(str(tmp_path / "b.json"), [file], {NAMES_AB[0]}) is None
    assert mc.save_onto_resume(file, [file], set(NAMES_AB)) is None
    assert mc.save_onto_resume(file, [file], {NAMES_AB[0]})


def test_results_that_are_not_final_do_not_count_as_lost(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "MUTANTS", [("x.py", "a", "b", n) for n in NAMES_AB])
    file = save_file(tmp_path / "a.json", [result(NAMES_AB[0], "caught"), result(NAMES_AB[1], "not-applied")])
    assert mc.save_onto_resume(file, [file], {NAMES_AB[0]}) is None


# --- 5.2 DF: the merge's save is atomic too -----------------------------------------------------------------------
def test_a_failed_merge_save_leaves_the_old_file_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "MUTANTS", [("x.py", "a", "b", n) for n in NAMES_AB])
    part = save_file(tmp_path / "p.json", [result(n, "caught") for n in NAMES_AB])
    out = tmp_path / "merged.json"
    out.write_text("OLD", encoding="utf-8")
    monkeypatch.setattr(mc, "SAVE_PAUSE_S", 0)
    real_replace = mc.os.replace

    def refuse(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(mc.os, "replace", refuse)
    with pytest.raises(OSError):
        mc.merge_main([part], str(out), None)
    assert out.read_text(encoding="utf-8") == "OLD"
    assert not list(tmp_path.glob("*.tmp"))
    monkeypatch.setattr(mc.os, "replace", real_replace)
    assert mc.merge_main([part], str(out), None) == 0
    assert len(json.loads(out.read_text(encoding="utf-8"))) == 4
