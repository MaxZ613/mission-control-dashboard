"""wi-d: the test-run record's pytest plugin (tools/test_record_pytest.py).

Each behaviour runs a real pytest in a subprocess on a tiny temp project (a pytest.ini and one test file) with the
plugin loaded by `-p`, so the record lands in that temp project (or in a temp repo's main checkout), never in this
repo's real `.mc/`. The record is switched back on for those children only (tests/conftest.py turns it off inside
every test).
"""

import json
import os
import shutil
import sys
import time
from pathlib import Path

import children
import pytest

from core import safe_git
from tools import test_record_pytest as plugin

pytestmark = pytest.mark.timeout(240)  # each test starts a pytest (and some git): process starts here sometimes stall

ROOT = Path(__file__).resolve().parent.parent
SECRET_OUTPUT = "SE" "CRET-OUTPUT-TEXT-9f2c"

PASSING = """
import pytest

def test_one():
    assert True

def test_two():
    assert 1 + 1 == 2

@pytest.mark.skip(reason="not today")
def test_skipped():
    pass
"""

FAILING = f"""
import pytest

@pytest.fixture
def broken():
    raise RuntimeError("{SECRET_OUTPUT} in a fixture")

def test_good():
    pass

def test_bad():
    print("{SECRET_OUTPUT} printed")
    assert "{SECRET_OUTPUT}" == "something else"

def test_setup_error(broken):
    pass
"""

INTERRUPTED = """
def test_first():
    pass

def test_ctrl_c():
    raise KeyboardInterrupt

def test_never_reached():
    pass
"""


def child_env(**extra):
    env = {key: value for key, value in os.environ.items() if key not in ("MC_TEST_RECORD", "PYTEST_ADDOPTS")}
    env["PYTHONPATH"] = str(ROOT)
    env.update(extra)
    return env


def make_project(folder: Path, body: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (folder / "test_sample.py").write_text(body, encoding="utf-8")
    return folder


def run_pytest(folder: Path, *args, env=None):
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "tools.test_record_pytest",
               "test_sample.py", *args]
    return children.run(command, cwd=folder, env=env or child_env(), capture_output=True, text=True, timeout=180)


def record_lines(folder: Path) -> list[dict]:
    record = folder / ".mc" / "test-runs.jsonl"
    return [json.loads(line) for line in record.read_text(encoding="ascii").splitlines()]


def test_inside_a_test_the_record_is_switched_off_for_children(monkeypatch):
    assert os.environ.get("MC_TEST_RECORD") == "0"
    # set by the conftest fixture itself (through this test's monkeypatch), not just inherited: a mutant run or a
    # caller may already have it set outside
    assert any(mapping is os.environ and name == "MC_TEST_RECORD" for mapping, name, _ in monkeypatch._setitem)


def test_a_passing_run_writes_one_start_and_one_end_line(tmp_path):
    project = make_project(tmp_path / "proj", PASSING)
    result = run_pytest(project)
    assert result.returncode == 0, result.stdout[-400:]
    start, end = record_lines(project)
    assert set(start) == {"v", "suite", "run", "event", "started_at"}
    assert (start["v"], start["suite"], start["event"]) == (1, "pytest", "start")
    assert set(end) == {"v", "suite", "run", "event", "started_at", "duration_s", "passed", "failed", "errors", "skipped",
                        "exit", "cut_short", "commit", "dirty", "failed_ids"}  # no branch: the user's naming
    assert end["run"] == start["run"] and end["started_at"] == start["started_at"] and end["event"] == "end"
    assert (end["passed"], end["failed"], end["errors"], end["skipped"]) == (2, 0, 0, 1)
    assert (end["exit"], end["cut_short"], end["commit"], end["failed_ids"]) == (0, False, None, [])  # not a repo: no commit
    assert end["dirty"] is None  # git could not say
    assert isinstance(end["duration_s"], float) and 0 <= end["duration_s"] < 180
    assert len(start["run"]) == 36 and start["started_at"].endswith("Z")
    raw = (project / ".mc" / "test-runs.jsonl").read_bytes()
    assert raw.count(b"\n") == 2 and b"\r" not in raw


def test_a_failing_run_records_the_failing_ids_and_never_their_output(tmp_path):
    project = make_project(tmp_path / "proj", FAILING)
    result = run_pytest(project)
    assert result.returncode == 1
    end = record_lines(project)[-1]
    assert (end["passed"], end["failed"], end["errors"], end["skipped"], end["exit"]) == (1, 1, 1, 0, 1)
    assert end["failed_ids"] == ["test_sample.py::test_bad", "test_sample.py::test_setup_error"]
    assert end["cut_short"] is False
    assert SECRET_OUTPUT.encode() not in (project / ".mc" / "test-runs.jsonl").read_bytes()  # ids only, never output


def test_ctrl_c_in_a_test_marks_the_run_cut_short(tmp_path):
    project = make_project(tmp_path / "proj", INTERRUPTED)
    result = run_pytest(project)
    assert result.returncode == 2
    start, end = record_lines(project)
    assert end["run"] == start["run"] and end["cut_short"] is True and end["exit"] == 2
    assert end["passed"] == 1


def test_a_broken_import_is_a_failed_run_not_a_cut_short_one(tmp_path):
    # pytest exits 2 ("Interrupted: 1 error during collection") on a collection error: that run failed (review R1)
    project = make_project(tmp_path / "proj", "import a_module_that_does_not_exist\n\ndef test_x():\n    pass\n")
    result = run_pytest(project)
    assert result.returncode == 2
    end = record_lines(project)[-1]
    assert (end["errors"], end["exit"], end["cut_short"]) == (1, 2, False)
    assert end["failed_ids"] == ["test_sample.py"]


def test_mc_test_record_0_writes_nothing(tmp_path):
    project = make_project(tmp_path / "proj", PASSING)
    result = run_pytest(project, env=child_env(MC_TEST_RECORD="0"))
    assert result.returncode == 0
    assert not (project / ".mc").exists()


def test_collect_only_is_not_a_test_run(tmp_path):
    project = make_project(tmp_path / "proj", PASSING)
    assert run_pytest(project, "--collect-only").returncode == 0
    assert not (project / ".mc").exists()


def test_an_unwritable_record_never_fails_the_run_and_warns_once_without_a_path(tmp_path):
    project = make_project(tmp_path / "proj", PASSING)
    (project / ".mc").write_text("a file where the folder should be", encoding="utf-8")
    result = run_pytest(project)
    assert result.returncode == 0, result.stdout[-400:]
    warnings = [line for line in (result.stdout + result.stderr).splitlines() if "test record" in line]
    assert len(warnings) == 1 and warnings[0].startswith("test record: not written (")
    assert str(tmp_path) not in result.stderr and "proj" not in warnings[0]


def test_the_record_rotates_past_one_megabyte(tmp_path):
    project = make_project(tmp_path / "proj", PASSING)
    (project / ".mc").mkdir()
    old = b'{"old":1}\n' * (plugin.ROTATE_BYTES // 10 + 1)
    (project / ".mc" / "test-runs.jsonl").write_bytes(old)
    assert run_pytest(project).returncode == 0
    assert (project / ".mc" / "test-runs.1.jsonl").read_bytes() == old
    assert [line["event"] for line in record_lines(project)] == ["start", "end"]


def test_a_rotation_a_moment_old_is_never_rotated_over_and_a_failed_rotation_still_appends(tmp_path, monkeypatch):
    folder = tmp_path / ".mc"
    folder.mkdir()
    full = b"x" * plugin.ROTATE_BYTES
    (folder / "test-runs.jsonl").write_bytes(full)
    (folder / "test-runs.1.jsonl").write_bytes(b"just rotated by another run\n")  # written now
    plugin.append_line(folder, b'{"a":1}\n')
    assert (folder / "test-runs.1.jsonl").read_bytes() == b"just rotated by another run\n"  # not replaced
    assert (folder / "test-runs.jsonl").read_bytes() == full + b'{"a":1}\n'
    old = time.time() - 3600
    os.utime(folder / "test-runs.1.jsonl", (old, old))

    def locked(*args):
        raise PermissionError("locked")
    with monkeypatch.context() as patch:
        patch.setattr(plugin.os, "replace", locked)
        plugin.append_line(folder, b'{"b":2}\n')  # the rename fails: the line still lands
    assert (folder / "test-runs.jsonl").read_bytes().endswith(b'{"a":1}\n{"b":2}\n')
    os.utime(folder / "test-runs.jsonl", (old, old))  # an idle record: the rename alone would keep this old time
    plugin.append_line(folder, b'{"c":3}\n')  # an old rotated file is rotated over
    assert (folder / "test-runs.jsonl").read_bytes() == b'{"c":3}\n'
    assert (folder / "test-runs.1.jsonl").read_bytes().startswith(full)
    assert time.time() - (folder / "test-runs.1.jsonl").stat().st_mtime < 60  # marked as just rotated


def git(repo: Path, *args):
    env = {**safe_git.build_env(), "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
    return children.run(["git", "-c", "user.name=Test", "-c", "user.email=test@localhost.invalid", "-C", str(repo), *args],
                        env=env, check=True, capture_output=True, text=True, timeout=60)


ON = child_env(MC_TEST_RECORD="1")  # RD: a worktree's run is off unless switched on


@pytest.fixture
def worktree(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    main = make_project(tmp_path / "main", PASSING)
    git(main, "init", "-q", "-b", "main")
    git(main, "add", "-A")
    git(main, "commit", "-q", "-m", "first")
    git(main, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    (tmp_path / "side" / "extra.txt").write_text("x\n", encoding="utf-8")
    git(tmp_path / "side", "add", "extra.txt")
    git(tmp_path / "side", "commit", "-q", "-m", "on the side")
    return main, tmp_path / "side"


def test_a_worktree_run_writes_into_the_main_checkouts_record_with_the_worktrees_commit(worktree):
    main, side = worktree
    assert run_pytest(side, env=ON).returncode == 0
    assert not (side / ".mc").exists()  # never inside the worktree
    end = record_lines(main)[-1]
    assert end["commit"] == git(side, "rev-parse", "HEAD").stdout.strip()
    assert end["commit"] != git(main, "rev-parse", "HEAD").stdout.strip()
    assert end["dirty"] is False  # nothing uncommitted in the worktree


def test_a_run_with_uncommitted_edits_is_marked_dirty_and_untracked_files_do_not_count(worktree):
    main, side = worktree
    (side / "untracked.txt").write_text("new\n", encoding="utf-8")
    assert run_pytest(side, env=ON).returncode == 0
    assert record_lines(main)[-1]["dirty"] is False  # untracked only
    (side / "extra.txt").write_text("edited\n", encoding="utf-8")
    assert run_pytest(side, env=ON).returncode == 0
    assert record_lines(main)[-1]["dirty"] is True


def test_the_plugins_git_questions_use_a_5_second_timeout_and_a_failing_git_gives_null(tmp_path, monkeypatch):
    timeouts = []
    monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: timeouts.append(timeout)
                        or safe_git.GitAnswer(False, reason="git failed"))
    assert plugin.working_tree_dirty(tmp_path) is None
    assert plugin.head_commit(tmp_path) is None
    plugin.record_root(tmp_path)
    assert plugin.linked_worktree(tmp_path) is None
    assert timeouts == [5.0, 5.0, 5.0, 5.0]

    def boom(repo, args, timeout=None):
        raise RuntimeError("no git")
    monkeypatch.setattr(safe_git, "run", boom)
    assert plugin.working_tree_dirty(tmp_path) is None


def test_the_record_root_is_resolved_through_safe_git_and_falls_back_to_the_marker_folder(worktree, tmp_path,
                                                                                         monkeypatch):
    main, side = worktree
    asked = []
    real = safe_git.run
    monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: asked.append(args) or real(repo, args, timeout))
    assert plugin.record_root(side).resolve() == main.resolve()
    assert asked == [["rev-parse", "--path-format=absolute", "--git-common-dir"]]
    plain = make_project(tmp_path / "plain" / "inner", PASSING)
    (plain / "sub").mkdir()
    monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: safe_git.GitAnswer(False, reason="git failed"))
    assert plugin.record_root(plain / "sub") == plain  # the nearest pytest.ini
    assert plugin.head_commit(plain) is None


def test_a_line_keeps_at_most_50_failed_ids_of_300_characters_and_stays_under_8_kb():
    ids = [f"tests/test_{n:03d}.py::" + "x" * 400 for n in range(80)]
    line = plugin.build_line({"v": 1, "suite": "pytest", "run": "r", "event": "end", "failed_ids": ids})
    assert len(line) <= plugin.MAX_LINE_BYTES and line.endswith(b"\n")
    kept = json.loads(line)["failed_ids"]
    assert 0 < len(kept) <= 50 and all(len(node) <= 300 for node in kept)
    assert kept == [node[:300] for node in ids[:len(kept)]]  # dropped from the end, in order
    assert plugin.capped_ids(["a", "a", "", None, "b"] + [f"n{n}" for n in range(60)]) == ["a", "b"] + [f"n{n}" for n in range(48)]
    short = plugin.build_line({"v": 1, "failed_ids": ["t::a"]})
    assert json.loads(short)["failed_ids"] == ["t::a"]


def test_append_is_one_write_under_o_append(tmp_path, monkeypatch):
    writes, opened = [], []
    real_open, real_write = os.open, os.write
    monkeypatch.setattr(plugin.os, "open", lambda path, flags, mode=0o777: opened.append(flags) or real_open(path, flags, mode))
    monkeypatch.setattr(plugin.os, "write", lambda fd, data: writes.append(data) or real_write(fd, data))
    plugin.append_line(tmp_path / ".mc", b'{"a":1}\n')
    plugin.append_line(tmp_path / ".mc", b'{"b":2}\n')
    assert writes == [b'{"a":1}\n', b'{"b":2}\n'] and all(flags & os.O_APPEND for flags in opened)
    assert (tmp_path / ".mc" / "test-runs.jsonl").read_bytes() == b'{"a":1}\n{"b":2}\n'


def test_a_keyboard_interrupt_hook_alone_marks_the_run_cut_short(tmp_path, monkeypatch):
    """The brief's second rule: even when another plugin rewrites the exit status, the hook having fired is enough."""
    monkeypatch.setattr(plugin, "record_root", lambda start: tmp_path)
    monkeypatch.setattr(plugin, "head_commit", lambda start: None)
    recorder = plugin.Recorder(tmp_path, env={})
    recorder.pytest_sessionstart(None)
    try:
        raise KeyboardInterrupt
    except KeyboardInterrupt:
        recorder.pytest_keyboard_interrupt(pytest.ExceptionInfo.from_current())
    recorder.pytest_sessionfinish(None, 0)
    end = record_lines(tmp_path)[-1]
    assert (end["exit"], end["cut_short"]) == (0, True)


def test_the_switch_is_read_once_at_start(tmp_path, monkeypatch):
    env = {"MC_TEST_RECORD": "1"}
    recorder = plugin.Recorder(tmp_path, env=env)
    env["MC_TEST_RECORD"] = "0"  # later changes are not seen
    monkeypatch.setattr(plugin, "record_root", lambda start: tmp_path)
    recorder.pytest_sessionstart(None)
    recorder.pytest_sessionfinish(None, 0)
    assert [line["event"] for line in record_lines(tmp_path)] == ["start", "end"]
    assert plugin.Recorder(ROOT, env={"MC_TEST_RECORD": "0"}).on is False


# --- 5.2 RD: on in the main checkout, off in a linked worktree; MC_TEST_RECORD=1 or 0 wins; git failing reads as on ---
def failing_git(monkeypatch, how):
    if how == "fails":
        monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: safe_git.GitAnswer(False, reason="git failed"))
    elif how == "raises":
        def boom(repo, args, timeout=None):
            raise RuntimeError("no git")
        monkeypatch.setattr(safe_git, "run", boom)
    elif how == "one line":  # an answer git should never give: not two folders
        monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: safe_git.GitAnswer(True, out=b"C:/x/.git\n"))


def test_rd_a_linked_worktree_is_told_from_the_main_checkout_through_safe_git(worktree, tmp_path, monkeypatch):
    main, side = worktree
    asked = []
    real = safe_git.run
    monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: asked.append(args) or real(repo, args, timeout))
    assert plugin.linked_worktree(side) is True
    (side / "deeper").mkdir()
    assert plugin.linked_worktree(side / "deeper") is True  # from a folder inside it, as pytest's rootdir may be
    assert plugin.linked_worktree(main) is False
    assert asked and all(args[0] == "rev-parse" and "--absolute-git-dir" in args and "--git-common-dir" in args
                         for args in asked)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert plugin.linked_worktree(plain) is None  # not a repo: git cannot answer


@pytest.mark.parametrize("how", ["fails", "raises", "one line"])
def test_rd_git_that_cannot_answer_reads_as_not_a_worktree(tmp_path, monkeypatch, how):
    failing_git(monkeypatch, how)
    assert plugin.linked_worktree(tmp_path) is None


@pytest.mark.parametrize("value, in_main, in_worktree, git_failing", [
    ("1", True, True, True),
    ("0", False, False, False),
    (None, True, False, True),   # not set
    ("", True, False, True),
    ("yes", True, False, True),  # any other value: as not set
    ("true", True, False, True),
])
def test_rd_the_switch_for_each_value_and_place(worktree, tmp_path, monkeypatch, value, in_main, in_worktree,
                                                git_failing):
    main, side = worktree
    env = {} if value is None else {"MC_TEST_RECORD": value}
    assert plugin.Recorder(main, env=env).on is in_main
    assert plugin.Recorder(side, env=env).on is in_worktree
    assert plugin.enabled(env, side) is in_worktree
    failing_git(monkeypatch, "fails")
    assert plugin.Recorder(side, env=env).on is git_failing
    assert plugin.enabled(env, side) is git_failing


RD_RULE = ("MC_TEST_RECORD=1 records wherever the run is; MC_TEST_RECORD=0 never records; unset (or any other value) "
           "records in the main checkout and not in a linked worktree (its git dir differs from the common dir); if git "
           "cannot answer, it records. Read once, at the start")


def test_rd_both_recorders_state_the_rule_in_the_same_words():
    def flat(path):  # the header's words, without comment markers or line breaks
        text = path.read_text(encoding="utf-8")
        return " ".join(word for word in text.split() if word != "*")
    assert RD_RULE in flat(ROOT / "tools" / "test_record_pytest.py")
    front = ROOT / "frontend" / "test-reporters" / "record.ts"
    if not front.is_file():  # the mutation tool's copy holds no frontend reporters
        pytest.skip("no frontend reporters in this copy")
    assert RD_RULE in flat(front)


@pytest.mark.parametrize("value", ["0", "1"])
def test_rd_an_explicit_switch_asks_no_git(tmp_path, monkeypatch, value):
    asked = []
    monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: asked.append(args)
                        or safe_git.GitAnswer(False, reason="git failed"))
    plugin.enabled({"MC_TEST_RECORD": value}, tmp_path)
    assert asked == []  # a child run a test starts (=0) never waits on git


def test_rd_unset_a_worktree_run_writes_nothing_and_the_main_checkouts_run_records(worktree):
    main, side = worktree
    assert run_pytest(side).returncode == 0  # child_env() leaves MC_TEST_RECORD unset
    assert not (main / ".mc").exists() and not (side / ".mc").exists()
    assert run_pytest(main).returncode == 0
    assert [line["event"] for line in record_lines(main)] == ["start", "end"]
    assert not (side / ".mc").exists()


def test_rd_switched_on_a_worktree_run_still_goes_to_the_main_checkouts_record(worktree):
    main, side = worktree
    assert run_pytest(side, env=ON).returncode == 0
    assert not (side / ".mc").exists()
    assert [line["event"] for line in record_lines(main)] == ["start", "end"]
    assert record_lines(main)[-1]["commit"] == git(side, "rev-parse", "HEAD").stdout.strip()


def test_the_plugin_is_loaded_for_this_suite(pytestconfig):
    assert pytestconfig.pluginmanager.has_plugin("tools.test_record_pytest")  # the module: in every process
    # TS: the recorder itself is in a plain run's process; under xdist only in the controller, and this test then runs
    # in a worker, which must not have one (it would write a second run's lines)
    assert pytestconfig.pluginmanager.has_plugin("mc-test-record") is not hasattr(pytestconfig, "workerinput")


# --- TS: under pytest-xdist, the controller records one run with every worker's totals ------------------------------------
SECOND_FILE = """
import pytest

def test_three():
    pass

def test_four():
    assert False

@pytest.mark.skip(reason="no")
def test_five_skipped():
    pass
"""


def run_parallel(folder: Path, env=None):
    (folder / "test_second.py").write_text(SECOND_FILE, encoding="utf-8")
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "tools.test_record_pytest",
               "-n", "2", "test_sample.py", "test_second.py"]
    return children.run(command, cwd=folder, env=env or child_env(), capture_output=True, text=True, timeout=180)


@pytest.mark.machine_dependent("a nested pytest run with its own limit, too slow on the spare PC while the whole suite runs on it")
def test_under_xdist_only_the_controller_records_one_run_with_every_workers_totals(tmp_path):
    project = make_project(tmp_path / "proj", FAILING)  # 1 passed, 1 failed, 1 setup error
    result = run_parallel(project)
    assert result.returncode == 1, result.stdout[-400:]
    assert "2 workers" in result.stdout or "gw1" in result.stdout, result.stdout[-400:]  # it really ran in parallel
    lines = record_lines(project)
    assert [line["event"] for line in lines] == ["start", "end"]  # one run: no worker wrote a line of its own
    start, end = lines
    assert end["run"] == start["run"]
    assert (end["passed"], end["failed"], end["errors"], end["skipped"], end["exit"]) == (2, 2, 1, 1, 1)
    assert sorted(end["failed_ids"]) == ["test_sample.py::test_bad", "test_sample.py::test_setup_error",
                                         "test_second.py::test_four"]
    assert end["cut_short"] is False
    assert sorted(p.name for p in (project / ".mc").iterdir()) == ["test-runs.jsonl"]
    assert SECRET_OUTPUT.encode() not in (project / ".mc" / "test-runs.jsonl").read_bytes()


STOP_PROJECT = """
def test_good():
    pass

def test_bad():
    assert False

def test_later():
    pass
"""

WORKER_CTRL_C = """
def test_first():
    pass

def test_ctrl_c():
    raise KeyboardInterrupt

def test_never_reached():
    pass
"""


def run_stop(tmp_path, body, *args):
    project = make_project(tmp_path / "proj", body)
    cache = [] if "--sw" in args else ["-p", "no:cacheprovider"]  # stepwise keeps its place in the cache (tmp_path)
    command = [sys.executable, "-m", "pytest", "-q", *cache, "-p", "tools.test_record_pytest", *args, "test_sample.py"]
    result = children.run(command, cwd=project, env=child_env(), capture_output=True, text=True, timeout=180)
    lines = record_lines(project)
    assert [line["event"] for line in lines] == ["start", "end"], result.stdout[-400:]
    return result, lines[1]


def test_under_xdist_a_run_stopped_by_x_after_a_failure_is_failed_not_cut_short(tmp_path):
    # xdist's controller ends a -x run with its own Interrupted ("stopping after 1 failures", exit 2), where a plain -x
    # run exits 1 (not cut short either)
    result, end = run_stop(tmp_path, STOP_PROJECT, "-n", "2", "-x")
    assert result.returncode == 2, result.stdout[-400:]
    assert (end["exit"], end["cut_short"], end["failed"]) == (2, False, 1)
    assert "test_sample.py::test_bad" in end["failed_ids"]


def test_a_plain_stepwise_stop_stays_cut_short(tmp_path):
    # --sw stops through pytest's own Interrupted (exit 2): not xdist's, so the rule before TS decides (cut short)
    result, end = run_stop(tmp_path, STOP_PROJECT, "--sw")
    assert result.returncode == 2, result.stdout[-400:]
    assert (end["exit"], end["cut_short"], end["failed"]) == (2, True, 1)


def test_under_xdist_a_workers_ctrl_c_stays_cut_short(tmp_path):
    # the worker's Ctrl-C reaches the controller as a crashed test (an error) and xdist's own Interrupted, but not the
    # --maxfail one: cut short
    result, end = run_stop(tmp_path, WORKER_CTRL_C, "-n", "2")
    assert result.returncode == 2, result.stdout[-400:]
    assert (end["exit"], end["cut_short"]) == (2, True)


def _interrupted(module: str, message: str):
    kind = type("Interrupted", (KeyboardInterrupt,), {"__module__": module})
    return type("Info", (), {"typename": "Interrupted", "type": kind, "value": kind(message)})()


@pytest.mark.parametrize("info, failed, errors, cut", [
    (_interrupted("xdist.dsession", "stopping after 1 failures"), 1, 0, False),  # -x / --maxfail under xdist
    (_interrupted("xdist.dsession", "stopping after 1 failures"), 0, 1, False),  # an error counts as a failure
    (_interrupted("xdist.dsession", "stopping after 1 failures"), 0, 0, True),   # no failure recorded: a cut
    (_interrupted("xdist.dsession", "<WorkerController gw0> received keyboard-interrupt"), 1, 0, True),
    (_interrupted("_pytest.main", "stopping after 1 failures"), 1, 0, True),     # pytest's own (stepwise): a cut
    (type("Info", (), {"typename": "KeyboardInterrupt"})(), 1, 0, True),           # a Ctrl-C
])
def test_only_xdists_maxfail_stop_with_a_failure_is_failed_rather_than_cut_short(tmp_path, monkeypatch, info, failed,
                                                                                  errors, cut):
    monkeypatch.setattr(plugin, "record_root", lambda start: tmp_path)
    monkeypatch.setattr(plugin, "head_commit", lambda start: None)
    recorder = plugin.Recorder(tmp_path, env={})
    recorder.pytest_sessionstart(None)
    recorder.counts["failed"], recorder.counts["errors"] = failed, errors
    recorder.pytest_keyboard_interrupt(info)
    recorder.pytest_sessionfinish(None, 2)
    assert record_lines(tmp_path)[-1]["cut_short"] is cut


def test_under_xdist_mc_test_record_0_still_writes_nothing(tmp_path):
    project = make_project(tmp_path / "proj", PASSING)
    result = run_parallel(project, env=child_env(MC_TEST_RECORD="0"))
    assert result.returncode == 1, result.stdout[-400:]  # test_four fails
    assert not (project / ".mc").exists()


def test_an_xdist_worker_never_registers_a_recorder(tmp_path):
    """The rule itself, without a child: a config that carries workerinput (what xdist gives a worker) gets no
    recorder, a plain one gets exactly one."""
    class Manager:
        def __init__(self):
            self.registered = []

        def register(self, plugin_object, name):
            self.registered.append(name)

    class Options:
        collectonly = False

    class Config:
        def __init__(self):
            self.pluginmanager, self.option, self.rootpath = Manager(), Options(), tmp_path

    worker = Config()
    worker.workerinput = {"workerid": "gw0"}
    plugin.pytest_configure(worker)
    plain = Config()
    plugin.pytest_configure(plain)
    # 5.2 TP: + the live progress writer, controller only too
    assert worker.pluginmanager.registered == [] and plain.pluginmanager.registered == ["mc-test-record",
                                                                                        "mc-test-progress"]
