"""Stage 5.2 RT: tools/remote_tests.py, the spare PC as a test runner.

No network: ssh and scp go to a fake runner. The fake plays the spare PC by running the agent's own functions on a
temp folder, so sync, the lock, setup and results are checked end to end; git is real, in temp repositories only.
"""

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import children
import pytest
from helpers import ROOT

spec = importlib.util.spec_from_file_location("remote_tests", ROOT / "tools" / "remote_tests.py")
rt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rt)

SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4"]


# --- temp git repositories ----------------------------------------------------------------------------------------------
def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false", "-c", "core.hooksPath=NUL", *args]
    done = children.run(argv, cwd=cwd, capture_output=True, env=env, check=True, timeout=20)
    return done.stdout.decode().strip()


def commit(repo: Path, files: dict[str, str], message: str = "c") -> str:
    for name, text in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def local(tmp_path):
    repo = tmp_path / "local repo"  # a space in the path, as in the real one
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    first = commit(repo, {"requirements.txt": "pytest==9.2.0\n", "frontend/pnpm-lock.yaml": "lock: 1\n",
                          "core/a.py": "A = 1\n", ".gitignore": "ignored.txt\n"})
    return repo, first


# --- the fake spare PC --------------------------------------------------------------------------------------------------
class FakePC(rt.Runner):
    """Records every command line; ssh to the agent runs the agent's functions on `root`; scp copies files."""

    def __init__(self, scripted=None, pytest_output="== 3 passed in 1.0s ==\n", pytest_exit=0):
        self.calls = []
        self.scripted = list(scripted or [])  # CompletedProcess or exception, used first, in order
        self.pytest_output, self.pytest_exit = pytest_output, pytest_exit
        self.worker_env = None
        self.worker_commands = []
        self.alive = lambda pid: False

    def run(self, argv, *, timeout, input_text=None, cwd=None):
        self.calls.append({"argv": list(argv), "timeout": timeout, "input": input_text, "cwd": cwd})
        if argv[0] == "git":
            return rt.Runner().run(argv, timeout=timeout, input_text=input_text, cwd=cwd)
        if self.scripted:
            item = self.scripted.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if argv[0] == "scp":
            source, target = argv[-2], argv[-1]
            if source.startswith("spare-pc:"):  # a download: remote path to a bare name in cwd
                src, dst = Path(source.split(":", 1)[1]), Path(cwd) / target
            else:
                src, dst = Path(cwd) / source, Path(target.split(":", 1)[1])
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
            return subprocess.CompletedProcess(argv, 0, "", "")
        line = argv[-1]
        if line.startswith("if not exist"):
            return subprocess.CompletedProcess(argv, 0, "", "")
        verb = line.split()[-1]
        request = json.loads(input_text)
        repo, state = Path(request["repo"]), Path(request["state"])
        state.mkdir(parents=True, exist_ok=True)
        if verb == "status":
            answer = rt.agent_status(repo, state)
        elif verb == "sync":
            answer = rt.agent_sync(repo, state, request)
        elif verb == "start":
            answer = rt.agent_start(repo, state, request, spawn=self.spawn, alive=self.alive)
        elif verb == "fetch":
            answer = rt.agent_fetch(state, request)
        elif verb == "stop":  # 5.3 E4
            answer = rt.agent_stop(state, request, sleep=lambda s: None, wait_s=0)
        else:
            answer = {"error": "unknown"}
        return subprocess.CompletedProcess(argv, 0, rt.JSON_MARK + json.dumps(answer) + "\n", "")

    def spawn(self, state):
        rt.agent_worker(state, runner=self.fake_logged)
        return 4242

    def fake_logged(self, command, cwd, log, env, deadline, stop=None):
        self.worker_env = env
        self.worker_commands.append(command)
        log.write(self.pytest_output)
        return self.pytest_exit, False

    def ssh_calls(self):
        return [c for c in self.calls if c["argv"][0] == "ssh"]

    def scp_calls(self):
        return [c for c in self.calls if c["argv"][0] == "scp"]


def remote_for(tmp_path, pc, name="mc runner"):
    return rt.Remote(root=str(tmp_path / "pc" / name), runner=pc)


def ready_for_runs(remote):
    """A synced remote with a venv and node_modules whose setup marker matches."""
    repo, state = Path(remote.root), Path(remote.state)
    (repo / ".venv" / "Scripts").mkdir(parents=True, exist_ok=True)
    (repo / ".venv" / "Scripts" / "python.exe").write_text("")
    (repo / "frontend" / "node_modules").mkdir(parents=True, exist_ok=True)
    rt.write_json(state / "setup.json", rt.setup_hashes(repo))


# --- command lines and quoting ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("arg, quoted", [
    ("python", "python"),
    ("C:\\mc-runner-state\\agent.py", "C:\\mc-runner-state\\agent.py"),
    ("C:\\Users\\someone test\\runner-state\\agent.py", '"C:\\Users\\someone test\\runner-state\\agent.py"'),
    ("C:\\a b\\", '"C:\\a b\\\\"'),  # a trailing backslash is doubled, or it would escape the closing quote
    ("a&b", '"a&b"'), ("x|y", '"x|y"'), ("t[a-b]", '"t[a-b]"'), ("", '""'),
])
def test_cmd_quote(arg, quoted):
    assert rt.cmd_quote(arg) == quoted


@pytest.mark.parametrize("bad", ['a"b', "50%", "wow!", "a\nb", "a\rb"])
def test_cmd_quote_refuses_what_cmd_expands_inside_quotes(bad):
    with pytest.raises(rt.ToolError) as caught:
        rt.cmd_quote(bad)
    assert caught.value.code == rt.EXIT_REMOTE_ERROR


def test_cmd_line_starting_with_a_quote_gets_an_outer_pair():
    assert rt.cmd_line(["python", "C:\\x y\\a.py", "agent"]) == 'python "C:\\x y\\a.py" agent'
    assert rt.cmd_line(["C:\\Py 315\\python.exe", "a"]) == '""C:\\Py 315\\python.exe" a"'


@pytest.mark.parametrize("path", ["relative\\x", "C:\\a\\..\\b", 'C:\\a"b', "C:\\a%b", "/c/users"])
def test_remote_root_must_be_a_plain_absolute_windows_path(path):
    with pytest.raises(rt.ToolError):
        rt.Remote(root=path, runner=FakePC())


def test_the_agent_call_line_batchmode_timeout_and_request_on_stdin():
    pc = FakePC(scripted=[subprocess.CompletedProcess([], 0, rt.JSON_MARK + '{"commit": null}\n', "")])
    remote = rt.Remote(runner=pc)
    remote.call("status")
    call = pc.calls[0]
    assert call["argv"] == ["ssh", *SSH_OPTS, "-T", "spare-pc",
                            "python C:\\mc-runner-state\\agent.py agent status"]
    assert call["timeout"] == rt.CALL_TIMEOUT_S
    body = json.loads(call["input"])
    assert body["repo"] == "C:\\mc-runner" and body["state"] == "C:\\mc-runner-state"
    assert body["agent_sha"] == remote.agent_sha()


def test_a_root_with_spaces_is_quoted_for_cmd_and_scp():
    pc = FakePC(scripted=[subprocess.CompletedProcess([], 0, rt.JSON_MARK + "{}\n", ""),
                          subprocess.CompletedProcess([], 0, "", "")])
    remote = rt.Remote(host="other", root="C:\\Users\\someone test\\runner", runner=pc)
    remote.call("status")
    assert pc.calls[0]["argv"][-1] == 'python "C:\\Users\\someone test\\runner-state\\agent.py" agent status'
    assert pc.calls[0]["argv"][-2] == "other"
    remote.upload(Path("C:\\somewhere\\rt.bundle"), remote.state + "\\rt.bundle")
    assert pc.calls[1]["argv"] == ["scp", "-q", *SSH_OPTS, "rt.bundle", "other:C:/Users/someone test/runner-state/rt.bundle"]
    assert pc.calls[1]["cwd"] == "C:\\somewhere"  # a bare local name: a drive letter is never read as a host


def test_a_stale_or_missing_agent_is_reinstalled_once():
    ok = subprocess.CompletedProcess([], 0, rt.JSON_MARK + '{"commit": "x"}\n', "")
    pc = FakePC(scripted=[subprocess.CompletedProcess([], rt.AGENT_STALE, "", "agent out of date"),
                          subprocess.CompletedProcess([], 0, "", ""),  # mkdir
                          subprocess.CompletedProcess([], 0, "", ""),  # scp of the agent
                          ok])
    assert rt.Remote(runner=pc).call("status") == {"commit": "x"}
    lines = [c["argv"] for c in pc.calls]
    assert lines[1][-1] == "if not exist C:\\mc-runner-state mkdir C:\\mc-runner-state"
    assert lines[2][-2:] == ["remote_tests.py", "spare-pc:C:/mc-runner-state/agent.py"]
    missing = FakePC(scripted=[subprocess.CompletedProcess([], 2, "", "python: can't open file 'agent.py'"),
                               subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess([], 0, "", ""),
                               ok])
    assert rt.Remote(runner=missing).call("status") == {"commit": "x"}


def test_the_agent_refuses_a_request_from_a_different_version(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"agent_sha": "0" * 64, "repo": "x", "state": "y"})))
    assert rt.agent_main(["status"]) == rt.AGENT_STALE
    assert rt.JSON_MARK not in capsys.readouterr().out


# --- ssh failures: each its own exit code and line ----------------------------------------------------------------------
@pytest.mark.parametrize("scripted, code, words", [
    (subprocess.CompletedProcess([], 255, "", "runner@host: Permission denied (publickey)."), rt.EXIT_REFUSED,
     "ssh refused"),
    (subprocess.CompletedProcess([], 255, "", "ssh: connect to host x port 22: Connection refused"), rt.EXIT_REFUSED,
     "ssh refused"),
    (subprocess.CompletedProcess([], 255, "", "ssh: connect to host x port 22: Connection timed out"),
     rt.EXIT_UNREACHABLE, "host unreachable"),
    (subprocess.CompletedProcess([], 255, "", "ssh: Could not resolve hostname spare-pc"), rt.EXIT_UNREACHABLE,
     "host unreachable"),
    (subprocess.TimeoutExpired("ssh", 300), rt.EXIT_UNREACHABLE, "host unreachable"),
])
def test_ssh_failures_give_their_own_exit_code_and_line(scripted, code, words, capsys):
    assert rt.main(["status"], runner=FakePC(scripted=[scripted])) == code
    out = capsys.readouterr().out
    assert out.startswith(words)
    assert "publickey" not in out and "port 22" not in out  # a fixed reason, never ssh's own text


# --- sync ----------------------------------------------------------------------------------------------------------------
def test_sync_sends_only_the_bundle_of_that_commit(local, tmp_path, capsys):
    repo, first = local
    (repo / "untracked.txt").write_text("not tracked")
    (repo / "ignored.txt").write_text("ignored")
    second = commit(repo, {"core/b.py": "B = 2\n"})
    pc = FakePC()
    remote = remote_for(tmp_path, pc)
    assert rt.cmd_sync(remote, first, repo) == 0
    there = Path(remote.root)
    assert git(there, "rev-parse", "HEAD") == first
    files = sorted(p.relative_to(there).as_posix() for p in there.rglob("*") if p.is_file() and ".git" not in p.parts)
    assert files == [".gitignore", "core/a.py", "frontend/pnpm-lock.yaml", "requirements.txt"]  # not b.py, no untracked
    uploads = [c["argv"][-2:] for c in pc.scp_calls()]
    assert [u[0] for u in uploads] == ["rt.bundle"]  # only the bundle (the fake agent is never stale)
    assert not (Path(remote.state) / "rt.bundle").exists()  # the remote removes it once fetched
    assert "full history" in capsys.readouterr().out
    # a second sync goes incremental from the spare PC's commit, and a file the commit drops is gone there
    (there / "stray.txt").write_text("left by a run")
    third = commit(repo, {"core/c.py": "C = 3\n"})
    git(repo, "rm", "-q", "core/a.py")
    git(repo, "commit", "-q", "-m", "drop a")
    fourth = git(repo, "rev-parse", "HEAD")
    assert rt.cmd_sync(remote, fourth, repo) == 0
    assert git(there, "rev-parse", "HEAD") == fourth
    assert not (there / "core" / "a.py").exists() and (there / "core" / "c.py").exists()
    assert not (there / "stray.txt").exists()  # git clean -fdx
    assert "incremental from" in capsys.readouterr().out
    assert second and third


def test_sync_keeps_the_venv_and_node_modules(local, tmp_path):
    repo, first = local
    pc = FakePC()
    remote = remote_for(tmp_path, pc)
    rt.cmd_sync(remote, first, repo)
    ready_for_runs(remote)
    second = commit(repo, {"core/b.py": "B = 2\n"})
    rt.cmd_sync(remote, second, repo)
    assert (Path(remote.root) / ".venv" / "Scripts" / "python.exe").exists()
    assert (Path(remote.root) / "frontend" / "node_modules").is_dir()


def test_sync_refuses_an_unknown_commit_without_any_ssh(local, tmp_path):
    repo, _ = local
    pc = FakePC()
    for name in ("nosuchbranch", "0" * 40, "--all"):
        with pytest.raises(rt.ToolError) as caught:
            rt.cmd_sync(remote_for(tmp_path, pc), name, repo)
        assert caught.value.code == rt.EXIT_COMMIT_REFUSED
    assert pc.ssh_calls() == [] and pc.scp_calls() == []


def test_sync_refuses_head_with_uncommitted_tracked_changes(local, tmp_path):
    repo, first = local
    (repo / "core" / "a.py").write_text("A = 'edited'\n")
    pc = FakePC()
    for name in ("HEAD", "main", first):
        with pytest.raises(rt.ToolError) as caught:
            rt.cmd_sync(remote_for(tmp_path, pc), name, repo)
        assert caught.value.code == rt.EXIT_COMMIT_REFUSED and "uncommitted" in caught.value.line
    assert pc.ssh_calls() == []


def test_a_dirty_tree_does_not_block_another_commit(local, tmp_path):
    repo, first = local
    commit(repo, {"core/b.py": "B = 2\n"})
    (repo / "core" / "b.py").write_text("edited\n")
    assert rt.cmd_sync(remote_for(tmp_path, FakePC()), first, repo) == 0


@pytest.mark.parametrize("personal", ["deadlines.txt", "sub/Deadlines_Archive.TXT", "gcp-key.json",
                                      "dashboard-settings.json", "dashboard-layouts.json.tsafe-20261113-101500",
                                      "calendar.ics", "loop/rules.toml", "audit.jsonl", "pipeline.log", "app.key",
                                      "data/private/export.csv", "x/Claude-3p/ccd-session-secrets/a.json",
                                      "state/app-secret", "state/ingest-token", "state/desk-key",
                                      "MissionControl/Desk-Key", "state/desk-key.3f9a0c1b2d4e.tmp",
                                      "state/app-secret.0a1b2c.tmp", "gcp-key.json.ab12.tmp",
                                      "state/app-secret.tmp", "state/ingest-token.tmp", "state/desk-key.tmp",
                                      ".DEADLINES-k2j9x_q1.tmp", "data/.deadlines-bak-7hq3zz.TMP"])
def test_sync_refuses_a_commit_that_tracks_a_personal_file(local, tmp_path, personal):
    repo, _ = local
    bad = commit(repo, {personal: "x\n"})
    pc = FakePC()
    with pytest.raises(rt.ToolError) as caught:
        rt.cmd_sync(remote_for(tmp_path, pc), bad, repo)
    assert caught.value.code == rt.EXIT_COMMIT_REFUSED and "personal" in caught.value.line
    assert pc.ssh_calls() == [] and pc.scp_calls() == []


@pytest.mark.parametrize("incremental", [False, True])
def test_sync_refuses_a_commit_whose_history_holds_a_deleted_personal_file(local, tmp_path, incremental):
    """The bundle carries the history too: a personal file committed once and deleted later must not go over."""
    repo, first = local
    pc = FakePC()
    remote = remote_for(tmp_path, pc)
    if incremental:
        rt.cmd_sync(remote, first, repo)
    commit(repo, {"deadlines.txt": "x\n"})
    git(repo, "rm", "-q", "deadlines.txt")
    git(repo, "commit", "-q", "-m", "drop it")
    clean_tip = git(repo, "rev-parse", "HEAD")
    sent_before = len(pc.scp_calls())
    with pytest.raises(rt.ToolError) as caught:
        rt.cmd_sync(remote, clean_tip, repo)
    assert caught.value.code == rt.EXIT_COMMIT_REFUSED and "history" in caught.value.line
    assert len(pc.scp_calls()) == sent_before  # no bundle went over


def test_the_personal_list_is_pinned():
    assert rt.PERSONAL_NAMES == {"deadlines.txt", "deadlines_archive.txt", "gcp-key.json", "dashboard-settings.json",
                                 "dashboard-layouts.json", "calendar.ics", "rules.toml", "audit.jsonl", "pipeline.log",
                                 "app-secret", "ingest-token", "desk-key"}  # (5.2 FX2, D9 S-L3: + desk-key)
    assert rt.PERSONAL_SUFFIXES == (".key",)
    assert rt.PERSONAL_DIRS == (("data", "private"), ("ccd-session-secrets",))


@pytest.mark.parametrize("fine", ["deadlines.example.txt", "gcp-key.example.json", "core/deadlines.py",
                                  "tests/fixtures/deadlines_mixed.txt", "tests/fixtures/deadlines_archive_sample.txt",
                                  "docs/private-notes-about-nothing.md", "data/public/x", "keys.py", "a.keyring",
                                  "core/agents/desk.py", "tests/test_desk_key.py", "desk-keyring", "build.tmp",
                                  "notes.desk-key.md", "desk-key-notes.txt", "x.desk.tmp",
                                  "x.deadlines-1.tmp", ".deadlines-notes.md", "deadlines-k2j9.tmp"])
def test_lookalike_names_are_not_personal(fine):
    assert rt.personal_files([fine]) == []


def test_this_repository_head_sends():
    inside = children.run(["git", "-C", str(ROOT), "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True,
                          timeout=60)
    if inside.returncode != 0 or inside.stdout.strip() != "true":  # the mutation tool's scratch copies have no .git
        pytest.skip("not a git checkout (a planted-bug scratch copy): nothing to list")
    names = children.run(["git", "-C", str(ROOT), "ls-tree", "-r", "-z", "--name-only", "HEAD"],
                           capture_output=True, text=True, timeout=60, check=True).stdout.split("\0")
    assert rt.personal_files([n for n in names if n]) == []


def test_sync_is_refused_while_a_run_is_going(local, tmp_path):
    repo, first = local
    pc = FakePC()
    remote = remote_for(tmp_path, pc)
    rt.cmd_sync(remote, first, repo)
    rt.Lock(Path(remote.state)).acquire({"token": "t", "kind": "pytest", "pid": os.getpid()})
    with pytest.raises(rt.ToolError) as caught:
        rt.cmd_sync(remote, first, repo)
    assert caught.value.code == rt.EXIT_BUSY


# --- setup ---------------------------------------------------------------------------------------------------------------
def synced(local, tmp_path, pc=None):
    repo, first = local
    pc = pc or FakePC()
    remote = remote_for(tmp_path, pc)
    rt.cmd_sync(remote, first, repo)
    return remote, pc


def test_setup_runs_both_parts_the_first_time_and_records_the_hashes(local, tmp_path, monkeypatch):
    monkeypatch.setattr(rt.shutil, "which", lambda name: "C:\\npm\\pnpm.cmd")
    remote, pc = synced(local, tmp_path)
    assert rt.cmd_run(remote, "setup", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None) == 0
    assert len(pc.worker_commands) == 3
    assert pc.worker_commands[0][1:4] == ["-m", "venv", "--clear"]
    assert pc.worker_commands[1][1:4] == ["-m", "pip", "install"] and pc.worker_commands[1][-2] == "-r"
    assert pc.worker_commands[2] == ["C:\\npm\\pnpm.cmd", "install", "--frozen-lockfile",
                                     "--config.node-linker=hoisted", "--config.confirm-modules-purge=false"]
    assert rt.read_json(Path(remote.state) / "setup.json") == rt.setup_hashes(Path(remote.root))


def test_setup_is_skipped_when_the_hashes_are_unchanged(local, tmp_path, capsys):
    remote, pc = synced(local, tmp_path)
    ready_for_runs(remote)
    assert rt.cmd_run(remote, "setup", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None) == 0
    assert pc.worker_commands == []
    assert "skipped" in capsys.readouterr().out
    assert not (Path(remote.state) / "run.lock").exists()


def test_setup_reruns_the_venv_when_requirements_change_and_pnpm_when_the_lockfile_changes(local, tmp_path):
    repo, _ = local
    remote, pc = synced(local, tmp_path)
    ready_for_runs(remote)
    second = commit(repo, {"requirements.txt": "pytest==9.2.0\nhypothesis==6.170.15\n"})
    rt.cmd_sync(remote, second, repo)
    plan = rt.setup_plan(Path(remote.root), rt.read_json(Path(remote.state) / "setup.json"))
    assert plan["venv"] and not plan["pnpm"]
    rt.cmd_run(remote, "setup", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    assert [c[1:3] for c in pc.worker_commands] == [["-m", "venv"], ["-m", "pip"]]
    pc.worker_commands.clear()
    third = commit(repo, {"frontend/pnpm-lock.yaml": "lock: 2\n"})
    rt.cmd_sync(remote, third, repo)
    rt.cmd_run(remote, "setup", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    assert [c[1:3] for c in pc.worker_commands] == [["install", "--frozen-lockfile"]]


def test_a_failed_setup_keeps_the_old_marker_and_says_so(local, tmp_path, capsys):
    remote, _ = synced(local, tmp_path, FakePC(pytest_output="ERROR: no matching distribution\n", pytest_exit=1))
    assert rt.cmd_run(remote, "setup", [], timeout_min=None, detach=False, tail=0,
                      sleep=lambda s: None) == rt.EXIT_REMOTE_ERROR
    assert not (Path(remote.state) / "setup.json").exists()
    assert "FAILED" in capsys.readouterr().out


def test_tests_are_refused_until_setup_has_run(local, tmp_path):
    remote, _ = synced(local, tmp_path)
    with pytest.raises(rt.ToolError) as caught:
        rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    assert caught.value.code == rt.EXIT_REMOTE_ERROR and "setup" in caught.value.line


# --- runs and their parsed results --------------------------------------------------------------------------------------
PASS_LOG = "collected 10 items\n...\n============ 10 passed, 2 skipped in 3.21s ============\n"
FAIL_LOG = ("x\n=========================== short test summary info ============================\n"
            "FAILED tests/test_a.py::test_one - assert 1 == 2\nFAILED tests/test_a.py::test_two[x y] - boom\n"
            "ERROR tests/test_b.py::test_three - fixture\n"
            "======= 2 failed, 95 passed, 3 skipped, 1 error in 41.07s (0:00:41) =======\n")
COLLECT_LOG = ("ERROR tests/test_c.py\n!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!\n"
               "=============================== 1 error in 0.52s ===============================\n")


def test_parse_pytest():
    assert rt.parse_pytest(PASS_LOG) == {"counts": {"passed": 10, "skipped": 2}, "failed": []}
    parsed = rt.parse_pytest(FAIL_LOG)
    assert parsed["counts"] == {"failed": 2, "passed": 95, "skipped": 3, "errors": 1}
    assert parsed["failed"] == ["tests/test_a.py::test_one", "tests/test_a.py::test_two[x y]",
                                "tests/test_b.py::test_three"]
    assert rt.parse_pytest(COLLECT_LOG) == {"counts": {"errors": 1}, "failed": ["tests/test_c.py"]}
    assert rt.parse_pytest("nothing useful") == {"counts": {}, "failed": []}


@pytest.mark.parametrize("log, exit_code, expect_exit, words", [
    (PASS_LOG, 0, 0, "PASSED: 10 passed, 2 skipped (exit 0)"),
    (FAIL_LOG, 1, 1, "FAILED: 2 failed, 95 passed, 3 skipped, 1 errors (exit 1)"),
    (COLLECT_LOG, 2, 2, "ERROR (INTERRUPTED OR A COLLECTION ERROR): 1 errors (exit 2)"),
])
def test_a_pytest_run_brings_back_counts_ids_and_the_real_exit_code(local, tmp_path, capsys, log, exit_code,
                                                                     expect_exit, words):
    pc = FakePC(pytest_output=log, pytest_exit=exit_code)
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    got = rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    out = capsys.readouterr().out
    assert got == expect_exit
    assert words in out
    if exit_code == 1:
        assert "  tests/test_a.py::test_one\n" in out
    assert "assert 1 == 2" not in out and "collected 10 items" not in out  # never the raw log
    assert pc.worker_env["MC_TEST_RECORD"] == "0"


def test_the_full_suite_runs_with_n_from_the_cpu_count_and_args_pass_through(local, tmp_path, monkeypatch):
    monkeypatch.setattr(rt.os, "cpu_count", lambda: 8)
    pc = FakePC()
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    rt.cmd_run(remote, "pytest", ["tests/test_errors.py", "-x"], timeout_min=None, detach=False, tail=0,
               sleep=lambda s: None)
    rt.cmd_run(remote, "pytest", ["-n", "2", "tests/x.py"], timeout_min=None, detach=False, tail=0,
               sleep=lambda s: None)
    venv = str(Path(remote.root) / ".venv" / "Scripts" / "python.exe")
    skip = ["-m", "not machine_dependent"]  # RTx: the spare PC leaves out the tests marked machine_dependent
    assert pc.worker_commands == [[venv, "-m", "pytest", "-n", "8", *skip],
                                  [venv, "-m", "pytest", "-n", "8", *skip, "tests/test_errors.py", "-x"],
                                  [venv, "-m", "pytest", *skip, "-n", "2", "tests/x.py"]]


def test_a_timeout_stops_the_run_and_has_its_own_exit_code(local, tmp_path, capsys):
    pc = FakePC()
    pc.fake_logged = lambda command, cwd, log, env, deadline, stop=None: (None, True)  # 5.3 E4: stop
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    assert rt.cmd_run(remote, "pytest", [], timeout_min=1, detach=False, tail=0,
                      sleep=lambda s: None) == rt.EXIT_TIMEOUT
    assert "TIMEOUT" in capsys.readouterr().out


@pytest.mark.machine_dependent("the spare PC's run is outside the ssh job, so a process-tree kill does not end the tree the way it does here (a worker can crash)")
def test_run_logged_kills_a_run_past_its_deadline(tmp_path):
    with open(tmp_path / "log.txt", "w", encoding="utf-8") as log:
        code, timed_out = rt.run_logged([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, log,
                                        dict(os.environ), deadline=__import__("time").monotonic() + 1)
    assert (code, timed_out) == (None, True)


def test_tail_shows_the_last_lines_only_when_asked(local, tmp_path, capsys):
    pc = FakePC(pytest_output="".join(f"line {k}\n" for k in range(100)) + PASS_LOG)
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    assert "| line" not in capsys.readouterr().out
    rt.cmd_fetch(remote, wait=False, tail=4, save=None)
    out = capsys.readouterr().out
    assert "| line 99" in out and "| line 98" not in out


def test_the_tool_never_writes_the_local_test_record(local, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pc = FakePC()
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None)
    assert not list(tmp_path.rglob("test-runs*.jsonl"))  # neither here (cwd) nor in the fake spare PC's folders
    assert not list(tmp_path.rglob(".mc"))


# --- the lock ------------------------------------------------------------------------------------------------------------
def test_a_second_run_is_refused_while_the_first_is_alive(local, tmp_path, capsys, monkeypatch):
    pc = FakePC()
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    state = Path(remote.state)
    pc.spawn = lambda st: 4242  # the first run starts and keeps going
    pc.alive = lambda pid: pid == 4242
    monkeypatch.setattr(rt, "pid_alive", pc.alive)
    # (5.2 RW: a detached start checks itself, so the sleep is a fake)
    assert rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=True, tail=0, sleep=lambda s: None) == 0
    assert rt.read_json(state / "run.lock")["pid"] == 4242
    assert rt.main(["--root", remote.root, "pytest"], runner=pc) == rt.EXIT_BUSY
    assert "busy" in capsys.readouterr().out
    assert rt.cmd_fetch(remote, wait=False, tail=0, save=None) == rt.EXIT_RUNNING


def test_a_lock_whose_run_died_is_stale_and_cleared(tmp_path):
    lock = rt.Lock(tmp_path, alive=lambda pid: False)
    assert lock.acquire({"token": "a", "pid": 1})
    assert lock.state()[0] == "stale"
    assert lock.acquire({"token": "b", "pid": 2}) and lock.cleared_stale
    assert lock.read()["token"] == "b"
    lock.release("a")  # not its holder: nothing happens
    assert lock.read()["token"] == "b"
    lock.release("b")
    assert lock.state() == ("idle", None)


def test_a_lock_still_being_started_is_not_stale(tmp_path):
    now = [1000.0]
    lock = rt.Lock(tmp_path, alive=lambda pid: False, clock=lambda: now[0])
    assert lock.acquire({"token": "a", "pid": None})
    assert lock.state()[0] == "running"
    now[0] += rt.STALE_SPAWN_S + 1
    assert lock.state()[0] == "stale"


def test_a_crashed_worker_still_writes_a_result_and_frees_the_lock(local, tmp_path, capsys):
    pc = FakePC()

    def broken(command, cwd, log, env, deadline, stop=None):
        raise RuntimeError("boom")
    pc.fake_logged = broken
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    assert rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0,
                      sleep=lambda s: None) == rt.EXIT_REMOTE_ERROR
    assert "CRASHED" in capsys.readouterr().out
    assert not (Path(remote.state) / "run.lock").exists()


# --- waiting ------------------------------------------------------------------------------------------------------------
def test_wait_polls_until_the_run_ends_and_gives_up_after_unanswered_polls():
    running = subprocess.CompletedProcess([], 0, rt.JSON_MARK + '{"state": "running"}\n', "")
    done = subprocess.CompletedProcess([], 0, rt.JSON_MARK + '{"state": "done", "result": {"kind": "pytest"}}\n', "")
    slept = []
    pc = FakePC(scripted=[running, running, done])
    assert rt.wait_for(rt.Remote(runner=pc), 0, sleep=slept.append)["state"] == "done"
    assert slept == [rt.POLL_S, rt.POLL_S]
    gone = FakePC(scripted=[subprocess.TimeoutExpired("ssh", 60)] * rt.POLL_RETRIES)
    with pytest.raises(rt.ToolError) as caught:
        rt.wait_for(rt.Remote(runner=gone), 0, sleep=lambda s: None)
    assert caught.value.code == rt.EXIT_UNREACHABLE and "goes on there" in caught.value.line


# --- mutants ------------------------------------------------------------------------------------------------------------
MUTANTS_LOG = ("unmutated copy passes\n\n12 mutants in 300s: 10 caught, 1 survived, 0 survived-flaky, 1 hung, "
               "0 not-applied\n  PROBLEM: survived: d3: a bug\n  PROBLEM: hung: d3: another\n")


def test_parse_mutants():
    parsed = rt.parse_mutants(MUTANTS_LOG)
    assert parsed["counts"] == {"mutants": 12, "caught": 10, "survived": 1, "survived-flaky": 0, "hung": 1,
                                "not-applied": 0}
    assert parsed["problems"] == ["survived: d3: a bug", "hung: d3: another"]


def test_a_mutants_share_runs_there_and_its_json_comes_back(local, tmp_path, capsys):
    pc = FakePC(pytest_output=MUTANTS_LOG, pytest_exit=1)
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)

    def logged(command, cwd, log, env, deadline, stop=None):
        pc.worker_commands.append(command)
        Path(command[command.index("--save") + 1]).write_text('[{"label": "x", "outcome": "caught"}]')
        log.write(MUTANTS_LOG)
        return 1, False
    pc.fake_logged = logged
    save = tmp_path / "back" / "shard2.json"
    got = rt.cmd_run(remote, "mutants", ["--prefix", "d3:"], timeout_min=None, detach=False, tail=0, save=str(save),
                     shard="2/2", jobs=4, sleep=lambda s: None)
    assert got == 1
    state = Path(remote.state)
    venv = str(Path(remote.root) / ".venv" / "Scripts" / "python.exe")
    assert pc.worker_commands == [[venv, str(Path(remote.root) / "tools" / "mutation_check.py"), str(state / "scratch"),
                                   "--save", str(state / "mutants.json"), "--shard", "2/2", "--jobs", "4",
                                   "--baseline-timeout", "14400", "--timeout", "900", "--prefix", "d3:"]]
    assert json.loads(save.read_text()) == [{"label": "x", "outcome": "caught"}]
    out = capsys.readouterr().out
    assert "PROBLEMS: 12 mutants, 10 caught" in out and "PROBLEM: survived: d3: a bug" in out


@pytest.mark.parametrize("shard", ["3/2", "0/2", "a/b", "1"])
def test_a_bad_shard_is_refused_here(shard):
    with pytest.raises(SystemExit):
        rt.main(["mutants", "--shard", shard], runner=FakePC())


def test_the_worker_leaves_the_ssh_sessions_job(monkeypatch, tmp_path):
    seen = {}

    class P:
        pid = 7

    def fake_popen(argv, **kwargs):
        seen.update(kwargs, argv=argv)
        return P()
    monkeypatch.setattr(rt.subprocess, "Popen", fake_popen)
    assert rt.spawn_worker(tmp_path) == 7
    assert seen["argv"][-3:] == ["agent", "worker", str(tmp_path)]
    if os.name == "nt":
        assert seen["creationflags"] & 0x01000000 and seen["creationflags"] & 0x00000008  # breakaway, detached


# --- fix round 1 (self-review findings) ---------------------------------------------------------------------------------
@pytest.mark.parametrize("host", ["-oProxyCommand=calc", "a b", "x;y", ""])
def test_a_host_that_is_not_a_plain_name_is_refused(host):
    with pytest.raises(rt.ToolError):
        rt.Remote(host=host, runner=FakePC())


def test_a_mixed_separator_dotdot_root_is_refused():
    with pytest.raises(rt.ToolError):
        rt.Remote(root="C:\\a/../b", runner=FakePC())


@pytest.mark.parametrize("returncode, stderr, code", [
    (1, "scp: Connection closed", rt.EXIT_UNREACHABLE),
    (1, "runner@x: Permission denied (publickey).", rt.EXIT_REFUSED),
    (255, "", rt.EXIT_UNREACHABLE),
    (1, "scp: C:/x: No such file or directory", rt.EXIT_REMOTE_ERROR),
])
def test_scp_failures_are_classified(returncode, stderr, code):
    pc = FakePC(scripted=[subprocess.CompletedProcess([], returncode, "", stderr)])
    with pytest.raises(rt.ToolError) as caught:
        rt.Remote(runner=pc).upload(Path("C:\\x\\rt.bundle"), "C:\\mc-runner-state\\rt.bundle")
    assert caught.value.code == code


def test_a_remote_python_path_with_spaces_goes_through_the_call():
    pc = FakePC(scripted=[subprocess.CompletedProcess([], 0, rt.JSON_MARK + "{}\n", "")])
    rt.Remote(python="C:\\Program Files\\Python315\\python.exe", runner=pc).call("status")
    assert pc.calls[0]["argv"][-1] == \
        '""C:\\Program Files\\Python315\\python.exe" C:\\mc-runner-state\\agent.py agent status"'


@pytest.mark.parametrize("args, has", [(["-n", "2"], True), (["-n4"], True), (["--numprocesses=3"], True),
                                       (["--numprocesses", "3"], True), (["-p", "no:xdist"], True),
                                       (["tests/x.py", "-x"], False), (["-nx"], False)])
def test_given_worker_options_replace_the_default_n(args, has):
    command = rt.run_command("pytest", Path("C:\\r"), Path("C:\\r-state"), {"args": args, "cpus": 8})
    default_added = command[3:5] == ["-n", "8"]
    assert default_added is not has


def test_fetch_after_a_run_died_without_a_result(tmp_path):
    lock = rt.Lock(tmp_path, alive=lambda pid: False)
    lock.acquire({"token": "t", "kind": "pytest", "commit": "c" * 40, "pid": 99})
    answer = rt.agent_fetch(tmp_path, {})
    assert answer["state"] == "done" and answer["result"]["outcome"] == "crashed"
    assert rt.print_result(answer["result"], 0) == rt.EXIT_REMOTE_ERROR


def test_the_agent_itself_refuses_a_sync_while_a_run_is_going(tmp_path, monkeypatch):
    monkeypatch.setattr(rt, "pid_alive", lambda pid: True)
    monkeypatch.setattr(rt, "process_started", lambda pid: None)
    rt.Lock(tmp_path).acquire({"token": "t", "kind": "pytest", "pid": 5})
    answer = rt.agent_sync(tmp_path / "repo", tmp_path, {"commit": "a" * 40})
    assert answer["code"] == rt.EXIT_BUSY


def test_two_starts_that_both_saw_a_stale_lock_cannot_both_take_it(tmp_path):
    """B saw the old stale lock; A cleared it and took the lock first. B must not clear A's live lock."""
    a = rt.Lock(tmp_path, alive=lambda pid: pid == 2, started=lambda pid: None)
    a.acquire({"token": "old", "pid": 1})  # stale: pid 1 is not alive
    seen_by_b = a.state()
    assert seen_by_b[0] == "stale"
    assert a.acquire({"token": "A", "pid": 2})
    b = rt.Lock(tmp_path, alive=lambda pid: False)
    b.state = lambda: seen_by_b  # B's view from before A took it
    assert not b.acquire({"token": "B", "pid": 3})
    assert rt.read_json(tmp_path / "run.lock")["token"] == "A"
    assert [p.name for p in tmp_path.iterdir()] == ["run.lock"]


def test_a_reused_pid_does_not_keep_a_dead_run_alive(tmp_path):
    now = 1_000_000.0
    lock = rt.Lock(tmp_path, alive=lambda pid: True, clock=lambda: now, started=lambda pid: now + 3600)
    lock.acquire({"token": "t", "pid": 77})
    assert lock.state()[0] == "stale"
    honest = rt.Lock(tmp_path, alive=lambda pid: True, clock=lambda: now, started=lambda pid: now - 1)
    assert honest.state()[0] == "running"


def test_a_taskkill_that_hangs_is_swallowed(monkeypatch):
    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired("taskkill", 60)
    monkeypatch.setattr(rt.subprocess, "run", hang)
    monkeypatch.setattr(rt.os, "killpg", lambda pid, sig: None, raising=False)
    rt.kill_tree(123456)  # no exception: run_logged still reports a timeout


def test_detach_with_save_says_how_to_get_the_json(local, tmp_path, capsys, monkeypatch):
    pc = FakePC()
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    pc.spawn = lambda st: 4242
    pc.alive = lambda pid: pid == 4242  # (5.2 RW: the run keeps going through the start's self-check)
    monkeypatch.setattr(rt, "pid_alive", pc.alive)
    assert rt.cmd_run(remote, "mutants", [], timeout_min=None, detach=True, tail=0, save="s2.json",
                      sleep=lambda s: None) == 0
    assert "fetch --save s2.json" in capsys.readouterr().out


def test_a_run_with_stale_node_modules_says_so(local, tmp_path, capsys):
    repo, _ = local
    pc = FakePC()
    remote, _ = synced(local, tmp_path, pc)
    ready_for_runs(remote)
    rt.cmd_sync(remote, commit(repo, {"frontend/pnpm-lock.yaml": "lock: 2\n"}), repo)
    assert rt.cmd_run(remote, "pytest", [], timeout_min=None, detach=False, tail=0, sleep=lambda s: None) == 0
    assert "node_modules is out of date" in capsys.readouterr().out
