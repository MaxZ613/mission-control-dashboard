"""Stage 5.2 SL: one scope rule, and a test run's progress matched by its folder (docs/briefs/s5-2-sl-scope-progress.md).

Three things: (1) the collector's adapter and the pytest recorder label a run "suite" or "focused" by ONE rule
(core/agents/test_scope.py), so the progress file the recorder writes is the one the collector expects; (2) a test item
says which trusted checkout it ran in (`where`: "main" or a side-session worktree's word, no path), and the board looks
for its progress file in that folder first; (3) a run that left a dead progress file reads as stopped (no estimate, no
growing overrun) and a test script's own run (planted bugs, remote runs) never borrows a pytest child's counts.
Synthetic runs only: temp checkouts, injected clock and liveness, no real `.mc/`, collector or transcript is read.
"""

import json
import os
from pathlib import Path

import pytest
import test_background_work as bw
import test_eta as te
import test_tp_test_progress as tp
from agents_fixtures import at as fx_at
from agents_fixtures import main_path

from core.agents import eta, schema, test_scope
from core.agents import projections as pj
from core.agents.adapters import claude_transcript as ct
from tools import test_record_pytest as plugin

T, RUN, ATLAS = te.T, te.RUN, te.ATLAS
OTHER = te.da.run_id("claude-code", 6150)
THIRD = te.da.run_id("claude-code", 6160)
ROOT = Path(__file__).resolve().parent.parent
HISTORY = te.past(5000, [600, 660, 720])


# --- 1. one rule, two readers --------------------------------------------------------------------------------------------
# (the command line the collector reads, the words pytest itself got): the same run, as each side sees it
SHAPES = [
    ("pytest", [], "suite"),
    ("pytest tests", ["tests"], "suite"),
    ("python -m pytest -n 6 -q", ["-n", "6", "-q"], "suite"),
    ("pytest -n 6 -q -p no:cacheprovider", ["-n", "6", "-q", "-p", "no:cacheprovider"], "suite"),
    ("pytest tests -n 4 -q -p no:cacheprovider --tb=short", ["tests", "-n", "4", "-q", "-p", "no:cacheprovider",
                                                             "--tb=short"], "suite"),
    ("pytest -q > out.txt 2>&1", ["-q"], "suite"),  # a redirect is the shell's, not pytest's
    ("pytest -q 2>&1 | tail -5", ["-q"], "suite"),  # so is a pipe
    ("pytest --ignore tests/test_slow.py --deselect tests/a.py::t -W ignore::DeprecationWarning",
     ["--ignore", "tests/test_slow.py", "--deselect", "tests/a.py::t", "-W", "ignore::DeprecationWarning"], "suite"),
    ("pytest tests/test_x.py", ["tests/test_x.py"], "focused"),
    ("pytest tests/test_x.py::test_y -q", ["tests/test_x.py::test_y", "-q"], "focused"),
    ("pytest tests/agents", ["tests/agents"], "focused"),  # a folder
    ("pytest tests/agents -n 4 -q", ["tests/agents", "-n", "4", "-q"], "focused"),
    ("pytest -k eta", ["-k", "eta"], "focused"),
    ("pytest -keta", ["-keta"], "focused"),
    ("pytest -m slow", ["-m", "slow"], "focused"),
    ("pytest --lf", ["--lf"], "focused"),
    ("pytest --sw -q", ["--sw", "-q"], "focused"),
    ("pytest -x", ["-x"], "focused"),
    ("pytest -qx", ["-qx"], "focused"),
    ("pytest --maxfail=3", ["--maxfail=3"], "focused"),
    ("pytest --maxfail 3", ["--maxfail", "3"], "focused"),
    ("pytest --co", ["--co"], "focused"),
    ("pytest --some-new-flag value", ["--some-new-flag", "value"], "focused"),  # a word it cannot place
    ("pytest -n 6 -x -q > out.txt", ["-n", "6", "-x", "-q"], "focused"),
]


@pytest.mark.parametrize("command, argv, scope", SHAPES)
def test_the_adapter_and_the_recorder_label_every_shape_alike(command, argv, scope):
    assert ct.classify_scope(command) == scope
    positional = [a for a in argv if "/" in a or a == "tests"]
    assert plugin.run_scope(positional, "", argv) == scope  # the recorder, from pytest's own words
    assert test_scope.pytest_scope(argv) == scope  # the rule itself


def test_both_sides_read_the_one_module():
    assert ct.test_scope is test_scope and ct.PYTEST_PROGRAMS is test_scope.PYTEST_PROGRAMS
    assert plugin._scope_rule() is test_scope
    assert ct.SCOPE_VALUE_OPTIONS is test_scope.SCOPE_VALUE_OPTIONS


def test_a_keyword_that_came_from_a_config_file_still_makes_the_run_focused():
    assert plugin.run_scope([], "slow", ["-q"]) == "focused"  # addopts = -k slow: not among the words
    assert plugin.run_scope([], "  ", ["-q"]) == "suite"


def test_the_recorder_without_the_words_rebuilds_them_from_what_it_has():
    assert plugin.run_scope(["tests"], "") == "suite" and plugin.run_scope([], "") == "suite"
    assert plugin.run_scope(["tests/agents"], "") == "focused"  # a folder: the old recorder rule said "suite"
    assert plugin.run_scope(["tests/test_x.py::t"], "") == "focused" and plugin.run_scope(["tests"], "eta") == "focused"


class _Config:
    """What pytest_configure reads of pytest's config."""

    def __init__(self, args, words, keyword=""):
        from types import SimpleNamespace
        self.args, self.rootpath = args, Path(".")
        self.option = SimpleNamespace(collectonly=False, keyword=keyword)
        self.invocation_params = SimpleNamespace(args=tuple(words))
        self.registered = {}
        self.pluginmanager = SimpleNamespace(register=lambda obj, name: self.registered.setdefault(name, obj))


@pytest.mark.parametrize("words, scope", [(["-n", "6", "-q"], "suite"), (["tests", "-x"], "focused"),
                                          (["tests/agents"], "focused"), (["-m", "slow"], "focused")])
def test_the_recorder_labels_its_progress_file_from_the_invocation_words(words, scope):
    config = _Config([w for w in words if w.startswith("tests")], words)
    plugin.pytest_configure(config)
    assert config.registered["mc-test-progress"].scope == scope


@pytest.mark.timeout(240)
def test_a_real_run_with_x_is_focused_where_the_old_recorder_said_suite(tmp_path):
    project = tp.project_with(tmp_path, tp.WATCHER)
    result = tp.child(project, "-x", MC_TEST_RECORD="0")
    assert result.returncode == 0, result.stdout[-400:]
    [found] = json.loads((tmp_path / "seen.json").read_text())["files"]
    assert found["scope"] == "focused"


# --- 2. which checkout a test item ran in (a word, never a path) --------------------------------------------------------
MAIN = "C:\\Users\\someone\\project"


@pytest.mark.parametrize("cwd, want", [
    (MAIN, "main"), (MAIN + "\\frontend", "main"), ("c:\\users\\SOMEONE\\Project\\tests", "main"),
    ("C:/Users/someone/project/", "main"),
    (MAIN + "\\.claude\\worktrees\\agent-aa", test_scope.worktree_where("agent-aa")),
    (MAIN + "\\.claude\\worktrees\\agent-aa\\frontend", test_scope.worktree_where("agent-aa")),
    (MAIN + "\\.CLAUDE\\Worktrees\\AGENT-AA", test_scope.worktree_where("agent-aa")),
    (MAIN + "\\.claude\\worktrees", None), (MAIN + "\\.claude\\worktrees\\", None),
    ("C:\\Users\\someone\\other", None), ("C:\\Users\\someone\\project-two", None), ("C:\\Users", None),
    (MAIN + "\\..\\other", None), ("relative\\path", None), ("", None), (None, None), (7, None), (MAIN + "\x00", None)])
def test_a_commands_checkout_word(cwd, want):
    assert test_scope.checkout_where(cwd, MAIN) == want


def test_the_word_names_neither_the_path_nor_the_worktree():
    word = test_scope.worktree_where("agent-aa")
    assert schema.WHERE_RX.fullmatch(word) and "agent" not in word and "someone" not in word
    assert test_scope.worktree_where("agent-aa") != test_scope.worktree_where("agent-bb")
    assert schema.WHERE_RX.fullmatch("main") and not schema.WHERE_RX.fullmatch("wt-XYZ") \
        and not schema.WHERE_RX.fullmatch("C:\\x")


@pytest.mark.parametrize("path, main", [(MAIN, MAIN), (MAIN + "\\.claude\\worktrees\\agent-aa", "C:/Users/someone/project"),
                                        (MAIN + "\\.claude\\worktrees\\agent-aa\\", "C:/Users/someone/project"),
                                        ("/srv/repo", "/srv/repo")])
def test_the_main_checkout_of_a_worktree_is_the_folder_above(path, main):
    assert test_scope.main_checkout_text(path) == main


def test_the_schema_takes_where_and_untimed_and_nothing_else_of_the_kind():
    key = "h:0123456789abcdef"
    for data in ({"where": "main"}, {"where": test_scope.worktree_where("x")}, {"untimed": True}):
        schema.validate_event(te.da._event("bg.started", kind="claude-code", key=key, ts=te.ago(1), run=RUN,
                                           data={"item": key, "label": "tests", **data}, source="claude.transcript"))
    for data in ({"where": "C:\\Users\\someone"}, {"where": "wt-123"}, {"where": 1}, {"untimed": "yes"}):
        with pytest.raises(schema.SchemaError):
            te.da._event("bg.started", kind="claude-code", key=key, ts=te.ago(1), run=RUN,
                         data={"item": key, "label": "tests", **data}, source="claude.transcript")


# --- the adapter says where a test ran ----------------------------------------------------------------------------------
def starts_of(tmp_path, records, root=MAIN):
    bw.write_main(tmp_path, records)
    adapter = bw.adapter(tmp_path)
    adapter.checkout_root = root
    out = []
    for batch in adapter.poll(lambda _cursor: None, force_flush=True):
        out += batch.events
    return [e for e in bw.bg_events(out) if e["type"] == "bg.started"]


WT = MAIN + "\\.claude\\worktrees\\agent-aa"


def test_a_test_in_a_worktree_in_the_main_checkout_and_elsewhere_each_say_so(tmp_path):
    found = starts_of(tmp_path, [
        bw.call(2, 2, "toolu_01SlAaaaaaaaaaaaaaaaaaaaaa", command="pytest tests/a.py", cwd=WT),
        bw.call(3, 3, "toolu_01SlBbbbbbbbbbbbbbbbbbbbbb", command="pytest -n 6 -q", cwd=MAIN),
        bw.call(4, 4, "toolu_01SlCcccccccccccccccccccc", command="pytest -x", cwd="D:\\elsewhere\\repo")])
    got = [(e["data"]["scope"], e["data"].get("where")) for e in found]
    assert got == [("focused", test_scope.worktree_where("agent-aa")), ("suite", "main"), ("focused", None)]
    blob = json.dumps(found)
    assert "agent-aa" not in blob and "someone" not in blob and "elsewhere" not in blob
    for e in found:
        assert set(e["data"]) <= {"item", "label", "scope", "where"}


def test_a_command_sent_to_the_background_later_keeps_its_calls_checkout(tmp_path):
    # the call is read, then (a second read) its result: the cursor keeps [ts, scope, where], and the start carries it
    bw.write_main(tmp_path, [bw.call(2, 2, "toolu_01SlDddddddddddddddddddd", command="pytest tests/a.py", cwd=WT,
                                     background=False)])
    from core.agents.ingest import ingest_once
    from core.agents.salt import Salt
    from core.agents.store import Store
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())

    def run():
        a = bw.adapter(tmp_path)
        a.checkout_root = MAIN
        ingest_once(a, s, force_flush=True)

    run()
    extras = [json.loads(row[0]) for row in s._conn.execute("SELECT extra FROM cursors").fetchall()]
    [calls] = [x["bg_calls"] for x in extras if isinstance(x, dict) and "bg_calls" in x]
    assert [v for v in calls.values()] == [[fx_at(2), "focused", test_scope.worktree_where("agent-aa")]]
    assert "agent-aa" not in json.dumps(extras)
    with open(main_path(tmp_path), "a", encoding="utf-8") as f:
        f.write(json.dumps(bw.launched(3, 70, "toolu_01SlDddddddddddddddddddd", "bCANARYtaskD", cwd=WT)) + "\n")
    run()
    [start] = [e for e in s.iter_events() if e["type"] == "bg.started"]
    assert start["ts"] == fx_at(2) and start["data"]["where"] == test_scope.worktree_where("agent-aa")
    s.close()


def test_the_cursors_call_map_keeps_a_where_only_when_it_is_a_checkout_word():
    key = "h:0123456789abcdef"
    kept = ct._bg_calls({key: [fx_at(2), "focused", "main"], key[:-1] + "e": [fx_at(2), "focused", "C:\\x"],
                         key[:-1] + "d": [fx_at(2), "focused"], key[:-1] + "c": [fx_at(2), "focused", None],
                         key[:-1] + "b": [fx_at(2), "focused", "main", 1]})
    assert kept == {key: [fx_at(2), "focused", "main"], key[:-1] + "d": [fx_at(2), "focused"],
                    key[:-1] + "c": [fx_at(2), "focused"]}


# --- the adapter: a test script's run says it is untimed ------------------------------------------------------------------
MUTATION_SHAPES = [  # the shapes builders use (5.2 WN's addition): every one a test run, untimed, and says so
    'MC_TEST_RECORD=0 "/c/x/.venv/Scripts/python.exe" tools/mutation_check.py --prefix "a7: fix,eta: adapter" --jobs 4 '
    '/c/scratch/mc -- tests/a.py tests/b.py > out.txt 2>&1; echo "exit $?" >> out.txt',
    'cd "/c/x/.claude/worktrees/agent-aa" && MC_TEST_RECORD=0 "/c/x/.venv/Scripts/python.exe" tools/mutation_check.py '
    '--prefix "sl:" --jobs 4 /c/scratch/mc -- tests/a.py > out.txt 2>&1; echo "exit $?" >> out.txt',
    'MC_TEST_RECORD=0 "/c/x/.venv/Scripts/python.exe" -u tools/mutation_check.py --prefix "sl:" /c/scratch/mc -- tests/a.py',
    'MC_TEST_RECORD=0 "/c/x/.venv/Scripts/python.exe" tools/mutation_check.py --prefix "sl:" /c/scratch/mc -- tests/a.py '
    '--deselect tests/a.py::test_x',
    '$env:MC_TEST_RECORD="0"; & "C:\\x\\.venv\\Scripts\\python.exe" tools\\mutation_check.py --prefix "sl:" C:\\s -- tests/a.py',
    "Set-Location 'C:\\wt'; $env:MC_TEST_RECORD='0'; & 'C:\\x\\python.exe' -u tools\\mutation_check.py --prefix 'sl:' C:\\s "
    "-- tests/a.py 2>&1 | Out-File out.txt",
]


@pytest.mark.parametrize("command", MUTATION_SHAPES)
def test_every_planted_bug_run_shape_is_untimed(command):
    assert ct.classify_command(command) == "tests" and ct.classify_scope(command) == ct.SCOPE_UNTIMED


@pytest.mark.parametrize("command", MUTATION_SHAPES[:2])
def test_the_start_of_a_planted_bug_run_carries_untimed_and_no_scope_or_where(tmp_path, command):
    found = starts_of(tmp_path, [bw.call(2, 2, "toolu_01SlEeeeeeeeeeeeeeeeeeeeee", command=command, cwd=WT)])
    [data] = [e["data"] for e in found]
    assert data["label"] == "tests" and data["untimed"] is True and "scope" not in data and "where" not in data


def test_an_ordinary_test_start_never_says_untimed(tmp_path):
    [e] = starts_of(tmp_path, [bw.call(2, 2, "toolu_01SlFfffffffffffffffffffff", command="pytest tests/a.py", cwd=MAIN)])
    assert "untimed" not in e["data"]


# --- 3. the board: folder first ----------------------------------------------------------------------------------------------
def wt(main: Path, name: str) -> Path:
    path = main / ".claude" / "worktrees" / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def item_run(elapsed, *, run=RUN, key=te.OPEN, where=None, scope="suite", untimed=False, history_of=None):
    """An idle session whose open test item started `elapsed` s ago in the checkout `where` (None: it did not say)."""
    data = {"scope": scope, "where": where}
    if untimed:
        data = {"scope": None, "untimed": True}
    return te.open_run(elapsed, run=run, key=key)[:-1] + [te.bg("bg.started", key, elapsed, run=run, **data)]


def run_eta(events, rd, run=RUN):
    t = te.tracker(events)
    return eta.run_eta(t.snapshot(T)[run], t, progress=rd)


def counts(found):
    return None if found is None or found["progress"] is None else (found["progress"]["done"], found["progress"]["total"])


def test_two_builders_runs_started_ten_seconds_apart_each_get_their_own_progress(tmp_path):
    a, b = wt(tmp_path, "agent-aa"), wt(tmp_path, "agent-bb")
    tp.put(a, tp.body(300, scope="focused", done=100, total=500, pid=11), name="0a1b2c3d-0000-4000-8000-0000000000a1")
    tp.put(b, tp.body(290, scope="focused", done=400, total=500, pid=12), name="0a1b2c3d-0000-4000-8000-0000000000b1")
    events = (item_run(300, run=RUN, key="h:0a0a0a0a0a0a0a0a", where=test_scope.worktree_where("agent-aa"), scope="focused")
              + item_run(290, run=OTHER, key="h:0b0b0b0b0b0b0b0b", where=test_scope.worktree_where("agent-bb"),
                         scope="focused"))
    rd = tp.reader(tmp_path)
    assert counts(run_eta(events, rd, RUN)) == (100, 500) and counts(run_eta(events, rd, OTHER)) == (400, 500)


def test_a_builder_still_gets_its_file_while_a_neighbours_has_not_appeared_yet(tmp_path):
    # before: two open items, one file: ambiguous for both. Now each looks in its own folder.
    a, b = wt(tmp_path, "agent-aa"), wt(tmp_path, "agent-bb")
    tp.put(a, tp.body(300, scope="focused", done=100, total=500))
    events = (item_run(300, run=RUN, key="h:0a0a0a0a0a0a0a0a", where=test_scope.worktree_where("agent-aa"), scope="focused")
              + item_run(285, run=OTHER, key="h:0b0b0b0b0b0b0b0b", where=test_scope.worktree_where("agent-bb"),
                         scope="focused"))
    rd = tp.reader(tmp_path)
    assert counts(run_eta(events, rd, RUN)) == (100, 500)
    assert run_eta(events, rd, OTHER) is None  # its own folder has no file yet: nothing, never the neighbour's
    assert b.exists()


def test_a_run_in_the_main_checkout_and_one_in_a_worktree_never_swap_files(tmp_path):
    a = wt(tmp_path, "agent-aa")
    # the worktree's run started FIRST by item time, but its pytest came up later than the main run's (slow start)
    tp.put(tmp_path, tp.body(280, scope="suite", done=50, total=500, pid=21), name="0a1b2c3d-0000-4000-8000-0000000000a2")
    tp.put(a, tp.body(270, scope="suite", done=450, total=500, pid=22), name="0a1b2c3d-0000-4000-8000-0000000000b2")
    events = (item_run(300, run=RUN, key="h:0a0a0a0a0a0a0a0a", where=test_scope.worktree_where("agent-aa"))
              + item_run(288, run=OTHER, key="h:0b0b0b0b0b0b0b0b", where="main"))
    rd = tp.reader(tmp_path)
    assert counts(run_eta(events, rd, RUN)) == (450, 500) and counts(run_eta(events, rd, OTHER)) == (50, 500)


def test_a_file_in_another_folder_never_matches(tmp_path):
    wt(tmp_path, "agent-aa")
    b = wt(tmp_path, "agent-bb")
    tp.put(b, tp.body(300, scope="suite"))
    events = item_run(300, where=test_scope.worktree_where("agent-aa")) + HISTORY
    est = run_eta(events, tp.reader(tmp_path))
    assert est is not None and est["progress"] is None  # the history's estimate stays; no one else's counts
    assert run_eta(item_run(300, where="main"), tp.reader(tmp_path)) is None


def test_an_item_that_did_not_say_where_is_matched_among_all_files_as_before(tmp_path):
    b = wt(tmp_path, "agent-bb")
    tp.put(b, tp.body(300, scope="suite", done=7, total=70))
    assert counts(run_eta(item_run(300, where=None) + HISTORY, tp.reader(tmp_path))) == (7, 70)


def test_the_users_shape_a_focused_n_4_run_in_a_worktree_and_a_second_focused_run_elsewhere_30_s_later(tmp_path):
    a = wt(tmp_path, "agent-aa")
    tp.put(a, tp.body(300, scope="focused", done=900, total=1000, pid=31),
           name="0a1b2c3d-0000-4000-8000-0000000000a3")
    tp.put(tmp_path, tp.body(270, scope="focused", done=30, total=1000, pid=32),
           name="0a1b2c3d-0000-4000-8000-0000000000b3")
    events = (item_run(300, run=RUN, key="h:0a0a0a0a0a0a0a0a", where=test_scope.worktree_where("agent-aa"), scope="focused")
              + item_run(270, run=OTHER, key="h:0b0b0b0b0b0b0b0b", where="main", scope="focused"))
    rd = tp.reader(tmp_path)
    assert counts(run_eta(events, rd, RUN)) == (900, 1000) and counts(run_eta(events, rd, OTHER)) == (30, 1000)


def test_with_several_runs_in_one_folder_the_time_rule_pairs_them_there(tmp_path):
    a = wt(tmp_path, "agent-aa")
    word = test_scope.worktree_where("agent-aa")
    tp.put(a, tp.body(300, scope="suite", done=10, total=100, pid=41), name="0a1b2c3d-0000-4000-8000-0000000000a4")
    tp.put(a, tp.body(290, scope="suite", done=60, total=100, pid=42), name="0a1b2c3d-0000-4000-8000-0000000000b4")
    # a third run in another folder with its own file must not make the pair ambiguous
    tp.put(tmp_path, tp.body(295, scope="suite", done=99, total=100, pid=43), name="0a1b2c3d-0000-4000-8000-0000000000c4")
    events = (item_run(300, run=RUN, key="h:0a0a0a0a0a0a0a0a", where=word)
              + item_run(290, run=OTHER, key="h:0b0b0b0b0b0b0b0b", where=word)
              + item_run(295, run=THIRD, key="h:0c0c0c0c0c0c0c0c", where="main"))
    rd = tp.reader(tmp_path)
    assert (counts(run_eta(events, rd, RUN)), counts(run_eta(events, rd, OTHER)),
            counts(run_eta(events, rd, THIRD))) == ((10, 100), (60, 100), (99, 100))


def test_two_runs_in_one_folder_with_one_file_stay_ambiguous(tmp_path):
    a = wt(tmp_path, "agent-aa")
    word = test_scope.worktree_where("agent-aa")
    tp.put(a, tp.body(300, scope="suite"))
    events = (item_run(300, run=RUN, key="h:0a0a0a0a0a0a0a0a", where=word)
              + item_run(290, run=OTHER, key="h:0b0b0b0b0b0b0b0b", where=word))
    assert run_eta(events, tp.reader(tmp_path), RUN) is None


# --- stopped runs ----------------------------------------------------------------------------------------------------------
def test_a_run_whose_own_file_went_stale_has_no_estimate_instead_of_a_growing_overrun(tmp_path):
    a = wt(tmp_path, "agent-aa")
    tp.put(a, tp.body(400, updated_ago=eta.PROGRESS_STALE_S + 30, scope="suite"))
    events = item_run(400, where=test_scope.worktree_where("agent-aa")) + HISTORY
    assert run_eta(events, tp.reader(tmp_path)) is None  # (without the file the history would say "over")
    assert run_eta(item_run(400, where=None) + HISTORY, tp.reader(tmp_path)) is not None  # no where: as before


def test_a_run_whose_writer_is_gone_has_no_estimate(tmp_path):
    a = wt(tmp_path, "agent-aa")
    tp.put(a, tp.body(100, scope="suite"))
    events = item_run(100, where=test_scope.worktree_where("agent-aa")) + HISTORY
    assert run_eta(events, tp.reader(tmp_path, alive=lambda pid: False)) is None
    assert counts(run_eta(events, tp.reader(tmp_path))) == (3410, 5500)  # the same file with a live writer


def test_another_runs_dead_file_never_stops_this_one(tmp_path):
    a, b = wt(tmp_path, "agent-aa"), wt(tmp_path, "agent-bb")
    tp.put(b, tp.body(100, scope="suite"))  # a dead run's file in the OTHER folder
    events = item_run(100, where=test_scope.worktree_where("agent-aa")) + HISTORY
    est = run_eta(events, tp.reader(tmp_path, alive=lambda pid: False))
    assert est is not None and est["usual_s"] is not None and est["progress"] is None
    assert a.exists()


def test_a_live_file_beats_a_dead_one_in_the_same_folder(tmp_path):
    a = wt(tmp_path, "agent-aa")
    tp.put(a, tp.body(100, scope="suite", pid=51, done=5, total=50), name="0a1b2c3d-0000-4000-8000-0000000000a5")
    events = item_run(100, where=test_scope.worktree_where("agent-aa")) + HISTORY
    assert counts(run_eta(events, tp.reader(tmp_path, alive=lambda pid: pid == 51))) == (5, 50)


# --- a test script's run -------------------------------------------------------------------------------------------------
def test_a_planted_bug_run_gets_no_estimate_and_no_pytest_childs_counts(tmp_path):
    a = wt(tmp_path, "agent-aa")
    # the tool's own pytest child writes a focused progress file in the worktree while the tool's item is open
    tp.put(a, tp.body(298, scope="focused", done=40, total=50))
    events = item_run(300, untimed=True) + HISTORY
    assert run_eta(events, tp.reader(tmp_path)) is None
    # the same item as an older adapter wrote it (no scope, no untimed): the history-less counts, as before
    assert counts(run_eta(item_run(300, scope=None) + HISTORY, tp.reader(tmp_path))) == (40, 50)


def test_the_tracker_keeps_where_and_untimed_from_the_earliest_start_in_any_order():
    key = te.OPEN
    early = te.bg("bg.started", key, 300, where="main", scope="focused")
    late = te.bg("bg.started", key, 200, where=test_scope.worktree_where("agent-aa"), scope="suite")
    for order in ((early, late), (late, early)):
        t = te.tracker(te.open_run(300)[:-1] + list(order))
        state = t._runs[RUN]
        assert state.bg_meta[key][:2] == ["focused", None] and state.bg_meta[key][4] == "main" \
            and state.bg_meta[key][5] is False
    t = te.tracker(te.open_run(300)[:-1] + [te.bg("bg.started", key, 300, untimed=True, scope=None)])
    assert t._runs[RUN].bg_meta[key][5] is True and t._runs[RUN].bg_meta[key][4] is None
    ok = te.bg("bg.started", key, 300, where="main")
    assert pj._where_of(ok["data"]) == "main" and pj._where_of({"where": "C:\\x"}) is None and pj._where_of({}) is None


def test_the_version_names_the_change():
    assert ct.ADAPTER_VERSION == "1.17.0"


def test_a_stopped_run_stays_stopped_long_after_its_files_last_write(tmp_path):
    """(self-review) the reader skips files untouched for a while unread; a stopped run's file is still read for `stopped`
    (up to STOPPED_KEEP_S), so the overrun does not come back two minutes after the stop."""
    a = wt(tmp_path, "agent-aa")
    path = tp.put(a, tp.body(400, updated_ago=300, scope="suite"))
    stamp = tp.at_epoch(300)  # the file's own modification time: five minutes before the reader's clock
    os.utime(path, (stamp, stamp))
    events = item_run(400, where=test_scope.worktree_where("agent-aa")) + HISTORY
    rd = tp.reader(tmp_path)
    assert run_eta(events, rd) is None
    assert rd.files() == []  # it is never live
    os.utime(path, (tp.at_epoch(eta.STOPPED_KEEP_S + 60),) * 2)  # an hour old: forgotten, the history speaks again
    est = run_eta(events, tp.reader(tmp_path))
    assert est is not None and est["progress"] is None


# --- (mutants that survived the first run) -----------------------------------------------------------------------------------
def test_the_worktree_word_ignores_the_folders_letter_case():
    assert test_scope.worktree_where("Agent-AA") == test_scope.worktree_where("agent-aa")


def test_a_relative_or_missing_main_checkout_names_no_checkout():
    assert test_scope.checkout_where("proj/sub", "proj") is None and test_scope.checkout_where(MAIN, None) is None
    assert test_scope.checkout_where(MAIN, "") is None and test_scope.checkout_where(MAIN, "relative") is None


def test_a_reader_tags_a_worktree_folder_by_its_case_folded_name(tmp_path):
    a = wt(tmp_path, "Agent-AA")
    tp.put(a, tp.body(300, scope="suite", done=3, total=30))
    events = item_run(300, where=test_scope.worktree_where("agent-aa"))
    assert counts(run_eta(events, tp.reader(tmp_path))) == (3, 30)


@pytest.mark.parametrize("order", [0, 1])
def test_two_starts_at_one_instant_keep_the_untimed_mark_in_either_order(order):
    key = te.OPEN
    plain = te.bg("bg.started", key, 300, scope="suite")
    untimed = te.bg("bg.started", key, 300, untimed=True, scope=None)
    t = te.tracker(te.open_run(300)[:-1] + ([plain, untimed] if order == 0 else [untimed, plain]))
    assert t._runs[RUN].bg_meta[key][5] is True


def test_a_live_file_matching_the_item_means_it_is_not_stopped_even_with_a_dead_one_beside_it(tmp_path):
    a = wt(tmp_path, "agent-aa")
    word = test_scope.worktree_where("agent-aa")
    tp.put(a, tp.body(100, scope="suite", pid=51), name="0a1b2c3d-0000-4000-8000-0000000000a6")
    tp.put(a, tp.body(100, scope="suite", pid=52), name="0a1b2c3d-0000-4000-8000-0000000000b6")
    t = te.tracker(item_run(100, where=word))
    rd = tp.reader(tmp_path, alive=lambda pid: pid == 51)
    assert rd.stopped(t, te.ago(100), "suite", word) is False
    assert tp.reader(tmp_path, alive=lambda pid: False).stopped(t, te.ago(100), "suite", word) is False  # two dead: ambiguous
