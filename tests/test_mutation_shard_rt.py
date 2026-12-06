"""Stage 5.2 RT: --shard i/n and --merge on tools/mutation_check.py (a share of the planted bugs per machine).

The shards of a selection are disjoint, together exactly the selection, and the same on every run; merging the
shards' --save files gives what one run without shards saves. Small fake mutant lists; no mutant is run.
"""

import importlib.util
import json
import random
import sys

import children
import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("mutation_check", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)


def fake(labels):
    return [("core/x.py", f"old {k}", f"new {k}", label) for k, label in enumerate(labels)]


FAKE = fake(["b1: one", "a1: two", "a1: three", "c2: four", "a1: two", "b1: five", "d3: six"])  # one label twice


@pytest.mark.parametrize("n", [1, 2, 3, 4, 7, 9])
def test_shards_are_disjoint_and_together_the_selection(n):
    shards = [mc.shard_mutants(FAKE, i, n) for i in range(1, n + 1)]
    ids = [id(m) for shard in shards for m in shard]
    assert len(ids) == len(set(ids)) == len(FAKE)  # each mutant in exactly one shard (the twice-used label too)
    assert sorted(ids) == sorted(id(m) for m in FAKE)
    sizes = [len(s) for s in shards]
    assert max(sizes) - min(sizes) <= 1  # an even split
    for shard in shards:  # a shard keeps the selection's own order
        assert shard == [m for m in FAKE if m in shard]


def test_every_real_selection_splits_cleanly():
    for only, prefix in [(None, None), (None, "d3:"), ("caught", None), (None, "a1:,a2:,a3:"), (None, "no-such:")]:
        selection = mc.select_mutants(mc.MUTANTS, only, prefix)
        for n in (2, 3):
            shards = [mc.shard_mutants(selection, i, n) for i in range(1, n + 1)]
            flat = [m for s in shards for m in s]
            assert len(flat) == len(selection) and sorted(map(id, flat)) == sorted(map(id, selection))


def test_shards_are_stable_across_runs_and_list_orders():
    first = [mc.shard_mutants(FAKE, i, 3) for i in (1, 2, 3)]
    assert first == [mc.shard_mutants(list(FAKE), i, 3) for i in (1, 2, 3)]
    shuffled = list(FAKE)
    random.Random(5).shuffle(shuffled)
    # by label: the same labels land in the same shard whatever order the list has (ties aside)
    unique = [m for m in FAKE if m[3] != "a1: two"]
    shuffled_unique = [m for m in shuffled if m[3] != "a1: two"]
    for i in (1, 2, 3):
        assert {m[3] for m in mc.shard_mutants(unique, i, 3)} == {m[3] for m in mc.shard_mutants(shuffled_unique, i, 3)}


@pytest.mark.parametrize("text", ["0/2", "3/2", "1/0", "-1/2", "a/b", "1", "1/2/3", ""])
def test_a_shard_outside_1_to_n_is_refused(text):
    with pytest.raises(ValueError):
        mc.parse_shard(text)


def test_parse_shard():
    assert mc.parse_shard("1/2") == (1, 2) and mc.parse_shard("2/2") == (2, 2) and mc.parse_shard("1/1") == (1, 1)
    with pytest.raises(ValueError):
        mc.shard_mutants(FAKE, 0, 2)


def outcome_of(mutant):
    """A stand-in for running one mutant: a fixed outcome per label."""
    label = mutant[3]
    return {"label": label, "file": mutant[0], "outcome": "survived" if "five" in label else "caught",
            "detail": "d", "seconds": 1.0}


def test_merging_the_shards_equals_a_run_without_shards():
    labels = [f"m{k:02d}: bug" for k in range(11)]
    mutants = fake(labels)
    whole = [outcome_of(m) for m in mutants]  # a run saves its results in the list's order
    for n in (2, 3, 5):
        shard_results = [[outcome_of(m) for m in mc.shard_mutants(mutants, i, n)] for i in range(1, n + 1)]
        random.Random(n).shuffle(shard_results)  # files given in any order
        assert mc.merge_results(shard_results, mutants) == whole


def test_merge_refuses_a_mutant_in_two_shards():
    mutants = fake(["a: x", "b: y"])
    with pytest.raises(ValueError, match="more than one shard"):
        mc.merge_results([[outcome_of(mutants[0])], [outcome_of(mutants[0])]], mutants)


def test_merge_main_summary_save_and_exit(tmp_path, monkeypatch, capsys):
    mutants = fake(["a: one", "b: five", "c: three"])
    monkeypatch.setattr(mc, "MUTANTS", mutants)
    files = []
    for i in (1, 2):
        path = tmp_path / f"s{i}.json"
        path.write_text(json.dumps([outcome_of(m) for m in mc.shard_mutants(mutants, i, 2)]), encoding="utf-8")
        files.append(str(path))
    out = tmp_path / "merged.json"
    assert mc.merge_main(files, str(out), None) == 1  # "b: five" survived and is not EQUIVALENT
    assert json.loads(out.read_text()) == [outcome_of(m) for m in mutants]
    text = capsys.readouterr().out
    assert "3 mutants merged from 2 file(s): 2 caught, 1 survived" in text and "PROBLEM: survived: b: five" in text
    clean = tmp_path / "clean.json"
    clean.write_text(json.dumps([outcome_of(mutants[0])]), encoding="utf-8")
    assert mc.merge_main([str(clean)], None, None, prefix="a:") == 0  # the shards ran --prefix a: only
    assert mc.merge_main([str(tmp_path / "missing.json")], None, None) == 2


def test_merge_with_a_shard_missing_is_not_clean(tmp_path, monkeypatch, capsys):
    mutants = fake(["a: one", "c: three", "d: four"])  # all caught
    monkeypatch.setattr(mc, "MUTANTS", mutants)
    only_first = tmp_path / "s1.json"
    only_first.write_text(json.dumps([outcome_of(m) for m in mc.shard_mutants(mutants, 1, 2)]), encoding="utf-8")
    assert mc.merge_main([str(only_first)], None, None) == 1
    text = capsys.readouterr().out
    missing = {m[3] for m in mc.shard_mutants(mutants, 2, 2)}
    assert all(f"PROBLEM: missing (in no shard's file): {label}" in text for label in missing)
    second = tmp_path / "s2.json"
    second.write_text(json.dumps([outcome_of(m) for m in mc.shard_mutants(mutants, 2, 2)]), encoding="utf-8")
    assert mc.merge_main([str(only_first), str(second)], None, None) == 0


def test_merge_compare_reports_a_regression(tmp_path, monkeypatch, capsys):
    mutants = fake(["a: one", "b: five"])
    monkeypatch.setattr(mc, "MUTANTS", mutants)
    baseline = tmp_path / "base.json"
    baseline.write_text(json.dumps([{"label": "b: five", "outcome": "caught"}]), encoding="utf-8")
    shard = tmp_path / "s.json"
    shard.write_text(json.dumps([outcome_of(m) for m in mutants]), encoding="utf-8")
    assert mc.merge_main([str(shard)], None, str(baseline)) == 1
    assert "REGRESSION (caught in the baseline, survived now): b: five" in capsys.readouterr().out


def run_tool(*args):
    return children.run([sys.executable, str(ROOT / "tools" / "mutation_check.py"), *args], capture_output=True,
                          text=True, timeout=120, cwd=ROOT)


@pytest.mark.timeout(180)  # three runs of the tool over the whole list; slow on a busy PC
def test_list_shard_1_and_2_together_list_every_mutant_once():
    whole = run_tool("--list")
    one, two = run_tool("--list", "--shard", "1/2"), \
        run_tool("--list", "--shard", "2/2")
    assert whole.returncode == one.returncode == two.returncode == 0

    def labels(done):
        lines = done.stdout.splitlines()
        assert lines[-1] == f"{len(lines) - 1} mutants"  # stdout is the labels and the count line only
        return lines[:-1]
    assert sorted(labels(one) + labels(two)) == sorted(labels(whole))
    assert not set(labels(one)) & set(labels(two))
    assert one.stderr.startswith("shard 1/2: ")


def test_the_command_line_refuses_a_bad_shard_and_merge_with_run_options(tmp_path):
    bad = run_tool("--list", "--shard", "3/2")
    assert bad.returncode == 2 and "between 1 and n" in bad.stderr
    mixed = run_tool("--merge", str(tmp_path / "a.json"), "--shard", "1/2")
    assert mixed.returncode == 2 and "--merge runs nothing" in mixed.stderr


def test_deselect_and_test_timeout_join_every_run_without_extra_args():
    """5.2 RT (planner): the spare PC's known setup failures are left out with --deselect, not with pytest args after
    -- (those turn the targeted selection off, so every mutant would run the whole suite)."""
    base = ["py", "-m", "pytest", "-q"]
    assert mc.pytest_base(base, [], None) == base
    got = mc.pytest_base(base, ["tests/a.py::t1", "tests/b.py::t2"], 120)
    assert got == [*base, "--deselect=tests/a.py::t1", "--deselect=tests/b.py::t2", "--timeout=120"]
    assert base == ["py", "-m", "pytest", "-q"]  # the base list itself is left alone


def test_the_deselect_option_keeps_targeting_on():
    source = (ROOT / "tools" / "mutation_check.py").read_text(encoding="utf-8")
    assert "targeted = not args.full and not args.pytest_args" in source  # --deselect is not a pytest arg after --
    assert "PYTEST = pytest_base(PYTEST, args.deselect, args.test_timeout, markers)" in source  # 5.3 E4 fix 1
