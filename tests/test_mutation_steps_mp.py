"""Stage 5.2 MP: planted bugs live one file per step in tools/mutants/ and are found by listing that folder, so two steps
built in parallel never touch a shared file. Behaviour pinned here: the order (the old in-file list first, then the files
by name), the optional COPY_FILES and EQUIVALENT of a file, a bad file stops the tool with its name, a duplicate label
across the list and the files fails --check, and a real tool copy with new files in its folder lists them with nothing
registered anywhere."""

import importlib.util
import shutil
import sys

import children
import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("mutation_check_mp", ROOT / "tools" / "mutation_check.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)


def step_file(folder, name, body):
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(body, encoding="utf-8")


def m(file, label):
    return f"    ('{file}', 'a = 1', 'a = 2', '{label}'),\n"


def test_step_files_load_in_file_name_order_whatever_the_order_they_were_made_in(tmp_path):
    step_file(tmp_path, "s5_2_b.py", "MUTANTS = [\n" + m("x.py", "bb: one") + m("x.py", "bb: two") + "]\n")
    step_file(tmp_path, "s5_2_a.py", "MUTANTS = [\n" + m("x.py", "aa: one") + "]\n")
    mutants, copy_files, equivalent = mc.load_step_files(tmp_path)
    assert [x[3] for x in mutants] == ["aa: one", "bb: one", "bb: two"]
    assert copy_files == [] and equivalent == {}


def test_a_file_may_add_copy_files_and_equivalents_and_underscore_files_and_other_kinds_are_skipped(tmp_path):
    step_file(tmp_path, "one.py", "MUTANTS = [('f.py', 'a', 'b', 'o1: x')]\nCOPY_FILES = ['frontend/a.ts', 'docs/b.md']\n"
                                  "EQUIVALENT = {'o1: x': 'why'}\n")
    step_file(tmp_path, "two.py", "MUTANTS = []\nCOPY_FILES = ['docs/b.md', 'frontend/c.ts']\nEQUIVALENT = {'o2: y': 'also'}\n")
    step_file(tmp_path, "_template.py", "raise RuntimeError('never loaded')\n")
    step_file(tmp_path, "notes.txt", "not python")
    mutants, copy_files, equivalent = mc.load_step_files(tmp_path)
    assert [x[3] for x in mutants] == ["o1: x"]
    assert copy_files == ["frontend/a.ts", "docs/b.md", "frontend/c.ts"]  # each once, in order
    assert equivalent == {"o1: x": "why", "o2: y": "also"}


def test_a_missing_or_empty_folder_gives_nothing(tmp_path):
    assert mc.load_step_files(tmp_path / "no-such-folder") == ([], [], {})
    assert mc.load_step_files(tmp_path) == ([], [], {})


@pytest.mark.parametrize("body, complaint", [
    ("raise ValueError('boom')\n", "cannot be loaded (ValueError: boom)"),
    ("OTHER = 1\n", "MUTANTS must be a list"),
    ("MUTANTS = (('f.py', 'a', 'b', 'x: y'),)\n", "MUTANTS must be a list"),
    ("MUTANTS = [('f.py', 'a', 'b')]\n", "MUTANTS must be a list"),
    ("MUTANTS = [('f.py', 'a', 'b', 7)]\n", "MUTANTS must be a list"),
    ("MUTANTS = []\nCOPY_FILES = 'x.py'\n", "COPY_FILES must be a list"),
    ("MUTANTS = []\nEQUIVALENT = ['x']\n", "EQUIVALENT must be a dict"),
])
def test_a_bad_step_file_stops_the_tool_and_names_the_file(tmp_path, body, complaint):
    step_file(tmp_path, "bad_step.py", body)
    with pytest.raises(SystemExit) as stopped:
        mc.load_step_files(tmp_path)
    assert "bad_step.py" in str(stopped.value) and complaint in str(stopped.value)


def test_the_step_prefixes_and_duplicate_labels_helpers():
    ms = [("f", "a", "b", "fx1: one"), ("f", "a", "b", "wi-d: TS: two"), ("f", "a", "b", "fx1: three"),
          ("f", "a", "b", "fx1: one"), ("f", "a", "b", "no prefix")]
    assert mc.step_prefixes(ms) == ("fx1:", "wi-d:")
    assert mc.duplicate_labels(ms) == ["fx1: one"]
    assert mc.duplicate_labels(ms[:3]) == []


def test_the_real_list_is_the_old_list_then_the_step_files_in_order():
    steps = mc.STEP_MUTANTS
    assert mc.MUTANTS[len(mc.MUTANTS) - len(steps):] == steps  # the old in-file list is untouched, in front
    assert steps == mc.load_step_files(mc.MUTANTS_DIR)[0]
    assert mc.duplicate_labels(mc.MUTANTS) == []


def test_check_fails_on_a_label_shared_by_the_old_list_and_a_step_file(tmp_path, monkeypatch, capsys):
    (tmp_path / "f.py").write_text("a = 1\n", encoding="utf-8")
    old = ("f.py", "a = 1", "a = 2", "t: same")
    from_a_file = ("f.py", "a = 1", "a = 3", "t: same")
    monkeypatch.setattr(mc, "MUTANTS", [old, from_a_file])
    monkeypatch.setattr(mc, "REPO", mc.REPO)  # main() rebinds the global for --repo
    monkeypatch.setattr("sys.argv", ["mutation_check.py", "--check", "--repo", str(tmp_path)])
    assert mc.main() == 1
    out = capsys.readouterr().out
    assert "DUPLICATE   t: same" in out and "1 duplicate labels" in out


def test_a_real_run_refuses_a_duplicate_label_too(tmp_path, monkeypatch, capsys):
    ms = [("f.py", "a", "b", "t: same"), ("f.py", "c", "d", "t: same")]
    monkeypatch.setattr(mc, "MUTANTS", ms)
    monkeypatch.setattr(mc, "REPO", mc.REPO)
    monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / "scratch"), "--full"])
    with pytest.raises(SystemExit) as stopped:
        mc.main()
    assert stopped.value.code == 2 and "share a label" in capsys.readouterr().err


def tool_copy(tmp_path):
    """A copy of the tool alone in <tmp>/tools: its folder of step files is <tmp>/tools/mutants."""
    tools = tmp_path / "tools"
    tools.mkdir()
    shutil.copy(ROOT / "tools" / "mutation_check.py", tools / "mutation_check.py")
    return tools


def run_copy(tools, *args):
    return children.run([sys.executable, str(tools / "mutation_check.py"), *args],
                        capture_output=True, text=True, timeout=120)


def test_two_new_step_files_are_found_with_nothing_registered_anywhere(tmp_path):
    tools = tool_copy(tmp_path)
    before = run_copy(tools, "--list")
    assert before.returncode == 0
    base = int(before.stdout.splitlines()[-1].split()[0])
    step_file(tools / "mutants", "p1.py", "MUTANTS = [\n" + m("x.py", "p1: a") + m("x.py", "p1: b") + "]\n")
    step_file(tools / "mutants", "p2.py", "MUTANTS = [\n" + m("x.py", "p2: a") + "]\n")
    after = run_copy(tools, "--list")
    lines = after.stdout.splitlines()
    assert lines[-4:] == ["p1: a", "p1: b", "p2: a", f"{base + 3} mutants"]  # after the old list, by file name
    assert lines[:-4] == before.stdout.splitlines()[:-1]  # every older label, in the same order
    only = run_copy(tools, "--list", "--prefix", "p1:,p2:")
    assert only.stdout.splitlines() == ["p1: a", "p1: b", "p2: a", "3 mutants"]
    assert [p.name for p in tools.iterdir()] == ["mutants", "mutation_check.py"]  # nothing else was needed or made


def test_a_duplicate_label_across_two_step_files_fails_check_in_a_real_copy(tmp_path):
    tools = tool_copy(tmp_path)
    step_file(tools / "mutants", "p1.py", "MUTANTS = [\n" + m("x.py", "p1: a") + "]\n")
    step_file(tools / "mutants", "p2.py", "MUTANTS = [\n" + m("x.py", "p1: a") + "]\n")
    result = run_copy(tools, "--check", "--prefix", "p1:")
    assert result.returncode == 1
    assert "DUPLICATE   p1: a" in result.stdout


def test_the_check_of_a_step_files_mutant_runs_against_the_repo(tmp_path):
    tools = tool_copy(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "x.py").write_text("a = 1\n", encoding="utf-8")
    step_file(tools / "mutants", "p1.py", "MUTANTS = [\n" + m("x.py", "p1: applies") + m("x.py", "p1: gone").replace(
        "a = 1", "b = 9") + "]\n")
    result = run_copy(tools, "--check", "--prefix", "p1:", "--repo", str(repo))
    assert result.returncode == 1
    assert "NOT-APPLIED p1: gone" in result.stdout and "2 mutants checked: 1 not applied, 0 ambiguous" in result.stdout


def test_a_merge_refuses_a_duplicate_label(monkeypatch, capsys):
    monkeypatch.setattr(mc, "MUTANTS", [("f.py", "a", "b", "t: same"), ("f.py", "c", "d", "t: same")])
    monkeypatch.setattr(mc, "REPO", mc.REPO)
    monkeypatch.setattr("sys.argv", ["mutation_check.py", "--merge", "a.json"])
    with pytest.raises(SystemExit) as stopped:
        mc.main()
    assert stopped.value.code == 2 and "share a label" in capsys.readouterr().err


def test_step_file_mutants_are_selected_and_sharded_like_the_old_ones_and_their_extras_join_the_globals(tmp_path):
    tools = tool_copy(tmp_path)
    step_file(tools / "mutants", "p1.py", "MUTANTS = [\n" + "".join(m("x.py", f"p1: n{i}") for i in range(4))
              + "]\nCOPY_FILES = ['frontend/extra.ts']\nEQUIVALENT = {'p1: n0': 'why'}\n")
    halves = [run_copy(tools, "--list", "--prefix", "p1:", "--shard", f"{i}/2").stdout.splitlines()[:-1] for i in (1, 2)]
    assert sorted(halves[0] + halves[1]) == [f"p1: n{i}" for i in range(4)] and halves[0] and halves[1]
    assert run_copy(tools, "--list", "--only", "n2").stdout.splitlines() == ["p1: n2", "1 mutants"]
    probe = run_copy(tools, "--help")  # the module loads; its globals are read next, in one child
    assert probe.returncode == 0
    code = ("import importlib.util as u,sys;s=u.spec_from_file_location('m',sys.argv[1]);m=u.module_from_spec(s);"
            "s.loader.exec_module(m);print('frontend/extra.ts' in m.COPY_FILES, m.EQUIVALENT.get('p1: n0'))")
    seen = children.run([sys.executable, "-c", code, str(tools / "mutation_check.py")], capture_output=True, text=True,
                        timeout=120)
    assert seen.stdout.split() == ["True", "why"]
