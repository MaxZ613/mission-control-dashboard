"""core/safe_git.py (wi-common "Safe git", wi-a fix round F2): git in a project folder never runs that folder's programs.

Each attack is planted in a temp repo and points at a script that writes a marker file. A control run of plain git
(without safe_git) shows the plant is live, then safe_git runs the same kind of command and no marker is ever written.
"""

import os
import re
import shutil
from pathlib import Path

import children
import pytest

from core import safe_git

pytestmark = pytest.mark.timeout(180)  # a dozen git processes per test: process starts on this PC sometimes stall

IDENTITY = ["-c", "user.name=Test", "-c", "user.email=test@localhost.invalid"]


@pytest.fixture(autouse=True)
def short_git_timeout(monkeypatch):
    monkeypatch.setattr(safe_git, "GIT_TIMEOUT_S", 10.0)


def plain_env():
    """For the CONTROL runs and the setup: no system or global config, nothing else switched off."""
    env = {key: value for key, value in safe_git.build_env().items() if key != "GIT_NO_LAZY_FETCH"}  # a live control
    return {**env, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}


def plain_git(repo, *args, check=True):
    return children.run(["git", *IDENTITY, "-C", str(repo), *args], env=plain_env(), check=check, capture_output=True,
                        timeout=60)


def fwd(path: Path) -> str:
    return str(path).replace("\\", "/")


class Plant:
    """A temp repo with one commit, and evil scripts that each write their own marker."""

    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "repo"
        self.repo.mkdir()
        plain_git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "file.txt").write_text("one\n", encoding="utf-8")
        plain_git(self.repo, "add", "file.txt")
        plain_git(self.repo, "commit", "-q", "-m", "first")
        self.hooks = root / "hooks"
        self.hooks.mkdir()

    def script(self, name: str, body: str = "") -> str:
        marker = self.root / f"marker-{name}"
        path = self.root / f"{name}.sh"
        path.write_text(f'#!/bin/sh\necho ran > "{fwd(marker)}"\n{body}', encoding="utf-8", newline="\n")
        return fwd(path)

    def marker(self, name: str) -> Path:
        return self.root / f"marker-{name}"

    def config(self, text: str, file: Path | None = None) -> None:
        with open(file or self.repo / ".git" / "config", "a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def clear(self) -> None:
        for marker in self.root.glob("marker-*"):
            marker.unlink()

    def dirty(self) -> None:
        (self.repo / "file.txt").write_text("two\n", encoding="utf-8")


@pytest.fixture
def plant(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    return Plant(tmp_path)


def test_a_planted_fsmonitor_command_never_runs(plant):
    plant.config(f"[core]\n\tfsmonitor = {plant.script('fsmonitor')}\n")
    plant.dirty()
    plain_git(plant.repo, "status", "--porcelain", check=False)
    assert plant.marker("fsmonitor").exists()  # the control: plain git status runs it
    plant.clear()
    answer = safe_git.run(plant.repo, ["status", "--porcelain=v2", "--branch"])
    assert answer.ok and "file.txt" in answer.text()  # git still works: it just doesn't run the repo's program
    assert not plant.marker("fsmonitor").exists()


def test_a_planted_hooks_path_never_runs(plant):
    hook = plant.hooks / "pre-commit"
    hook.write_text(f'#!/bin/sh\necho ran > "{fwd(plant.marker("hook"))}"\n', encoding="utf-8", newline="\n")
    plant.config(f"[core]\n\thooksPath = {fwd(plant.hooks)}\n")
    plain_git(plant.repo, "commit", "-q", "--allow-empty", "-m", "control", check=False)
    assert plant.marker("hook").exists()  # the control
    plant.clear()
    answer = safe_git.run(plant.repo, [*IDENTITY, "commit", "-q", "--allow-empty", "-m", "safe"])
    assert answer.ok and not plant.marker("hook").exists()


def test_a_planted_external_diff_never_runs(plant):
    plant.config(f"[diff]\n\texternal = {plant.script('external')}\n")
    plant.dirty()
    plain_git(plant.repo, "diff", check=False)
    assert plant.marker("external").exists()  # the control
    plant.clear()
    for args in (["diff"], ["log", "-p", "-1"], ["show", "HEAD"]):
        answer = safe_git.run(plant.repo, args)
        assert answer.ok and "file.txt" in answer.text(), args
    assert not plant.marker("external").exists()


def test_a_planted_filter_driver_is_refused_before_git_reads_the_tree(plant):
    plant.config(f'[filter "x"]\n\tclean = {plant.script("clean", "cat")}\n')
    (plant.repo / ".gitattributes").write_text("*.txt filter=x\n", encoding="utf-8")
    plant.dirty()
    plain_git(plant.repo, "diff", check=False)
    assert plant.marker("clean").exists()  # the control: git runs the clean filter on the worktree file
    plant.clear()
    for args in (["status", "--porcelain"], ["diff"], ["log", "-1"]):
        assert safe_git.run(plant.repo, args) == safe_git.GitAnswer(False, reason="unsafe config")
    assert not plant.marker("clean").exists()


def test_an_included_config_is_read_too(plant):
    second = plant.root / "second.config"
    plant.config(f"[core]\n\tfsmonitor = {plant.script('fsmonitor')}\n[diff]\n\texternal = {plant.script('external')}\n",
                 second)
    plant.config(f"[include]\n\tpath = {fwd(second)}\n")
    plant.dirty()
    assert safe_git.run(plant.repo, ["status", "--porcelain"]).ok and safe_git.run(plant.repo, ["diff"]).ok
    assert not plant.marker("fsmonitor").exists() and not plant.marker("external").exists()
    plant.config(f'[filter "x"]\n\tclean = {plant.script("clean", "cat")}\n', second)  # a driver only in the include
    assert safe_git.run(plant.repo, ["status"]).reason == "unsafe config"
    assert not plant.marker("clean").exists()


@pytest.mark.parametrize("text", [
    '[diff "x"]\n\tcommand = evil\n', '[diff "x"]\n\ttextconv = evil\n', '[merge "x"]\n\tdriver = evil\n',
    "[core]\n\tsshCommand = evil\n", '[filter "lfs"]\n\tsmudge = evil\n', '[Filter "X"]\n\tProcess = evil\n',
], ids=["diff command", "textconv", "merge driver", "sshCommand", "smudge", "mixed case"])
def test_every_driver_a_flag_cannot_switch_off_is_refused(plant, text):
    plant.config(text)
    assert safe_git.run(plant.repo, ["status"]).reason == "unsafe config"


def test_the_environment_is_built_from_an_allowlist(plant, monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[filter "x"]\n\tclean = {plant.script("global", "cat")}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(home))  # git falls back to it for ~/.gitconfig when HOME is not passed
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.fsmonitor={plant.script('parameters')}'")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("SOME_TOKEN", "never passed")
    env = safe_git.build_env()
    assert not [key for key in env if key.upper().startswith("GIT_") and key not in safe_git.FIXED_ENV]
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_NO_LAZY_FETCH"] == "1" and safe_git.hardened_env()["GIT_NO_LAZY_FETCH"] == "1"  # wi-c F2, gh too
    assert "SOME_TOKEN" not in env and "HOME" not in env and env["USERPROFILE"] == str(home)
    plant.dirty()
    answer = safe_git.run(plant.repo, ["status", "--porcelain"])
    assert answer.ok  # the user's global config (its filter) is never read, and the inherited GIT_* are dropped
    assert not plant.marker("parameters").exists() and not plant.marker("global").exists()


def test_the_command_carries_every_override_and_no_ext_diff_on_log_diff_and_show():
    argv = safe_git.command("git", ["log", "-1"])
    assert argv[:2] == ["git", "--no-optional-locks"]
    pairs = list(zip(argv[2::2], argv[3::2]))[:len(safe_git.CONFIG_OVERRIDES)]
    assert pairs == [("-c", flag) for flag in safe_git.CONFIG_OVERRIDES]
    assert {"core.hooksPath=", "core.fsmonitor=false", "commit.gpgsign=false", "core.untrackedCache=false",
            "diff.external=", "core.pager=cat", "protocol.allow=never", "credential.helper=",
            # wi-c F2: each protocol by name too (a repo's protocol.<name>.allow is more specific than protocol.allow)
            "protocol.file.allow=never", "protocol.ext.allow=never", "protocol.ssh.allow=never", "protocol.git.allow=never",
            "protocol.http.allow=never", "protocol.https.allow=never",
            "log.showSignature=false"} == set(safe_git.CONFIG_OVERRIDES)  # SG fix round M2: no signature program
    for name in ("file", "ext", "ssh", "git", "http", "https"):
        assert ["-c", f"protocol.{name}.allow=never"] in [argv[i:i + 2] for i in range(len(argv) - 1)]
    assert argv[-4:] == ["log", "--no-ext-diff", "--no-textconv", "-1"]
    assert safe_git.command("git", ["status"])[-1] == "status"
    assert safe_git.command("git", ["diff"])[-2:] == ["--no-ext-diff", "--no-textconv"]


def test_hardened_env_carries_the_same_overrides_for_tools_that_start_git(plant):
    env = safe_git.hardened_env()
    assert int(env["GIT_CONFIG_COUNT"]) == len(safe_git.CONFIG_OVERRIDES)
    plant.config(f"[core]\n\tfsmonitor = {plant.script('fsmonitor')}\n")
    got = children.run(["git", "-C", str(plant.repo), "config", "--get", "core.fsmonitor"], env=env, capture_output=True,
                       timeout=60)
    assert got.stdout.strip() == b"false"  # the env override wins over the repo's own config, as -c does
    plant.dirty()
    children.run(["git", "-C", str(plant.repo), "status", "--porcelain"], env=env, capture_output=True, timeout=60)
    assert not plant.marker("fsmonitor").exists()


def test_the_timeout_is_read_at_call_time_and_kills_git(plant, monkeypatch):
    monkeypatch.setattr(safe_git, "GIT_TIMEOUT_S", 0.001)
    assert safe_git.run(plant.repo, ["status"]) == safe_git.GitAnswer(False, reason="timeout")
    assert safe_git.run(plant.repo, ["status"], timeout=30).ok  # an explicit timeout wins


def test_git_missing_or_unable_to_start(plant, monkeypatch):
    monkeypatch.setattr(safe_git.shutil, "which", lambda name, path=None: None)
    assert safe_git.run(plant.repo, ["status"]) == safe_git.GitAnswer(False, reason="git missing")
    monkeypatch.setattr(safe_git, "git_exe", lambda env: str(plant.root / "no-such-git.exe"))
    assert safe_git.run(plant.repo, ["status"]) == safe_git.GitAnswer(False, reason="git missing")


def test_an_error_is_a_fixed_reason_never_git_stderr_or_a_path(plant, tmp_path):
    folder = tmp_path / "SECRETFOLDER"
    folder.mkdir()
    answer = safe_git.run(folder, ["status"])
    assert answer.reason == "not a repo" and answer.out == b"" and "SECRETFOLDER" not in repr(answer)
    answer = safe_git.run(plant.repo, ["rev-parse", "--verify", "SECRETREF"])
    assert answer.reason == "git failed" and answer.out == b"" and "SECRETREF" not in repr(answer)
    assert {answer.reason} <= set(safe_git.REASONS)


def test_git_s_ownership_check_maps_to_unsafe_repo_and_is_never_switched_off():
    assert safe_git.failure_reason(b"fatal: detected dubious ownership in repository at 'C:/x'\n") == "unsafe repo"
    assert safe_git.failure_reason(b"fatal: not a git repository (or any of the parent directories): .git\n") == "not a repo"
    assert safe_git.failure_reason(b"fatal: something else at C:/secret\n") == "git failed"
    assert not [flag for flag in safe_git.CONFIG_OVERRIDES if flag.lower().startswith("safe.directory")]


# --- wi-c fix round F2: transports, url rewrites and lazy fetches -----------------------------------------------------------
@pytest.mark.parametrize("text", [
    '[protocol "file"]\n\tallow = always\n', '[remote "origin"]\n\tuploadpack = evil\n',
    '[remote "origin"]\n\treceivepack = evil\n', '[url "https://elsewhere.example/"]\n\tinsteadOf = https://github.com/\n',
    '[url "https://elsewhere.example/"]\n\tpushInsteadOf = https://github.com/\n', "[core]\n\tgitProxy = evil\n",
    "[credential]\n\thelper = evil\n", '[credential "https://github.com"]\n\tusername = someone\n',
    '[Protocol "EXT"]\n\tAllow = always\n',
], ids=["protocol allow", "uploadpack", "receivepack", "insteadOf", "pushInsteadOf", "gitProxy", "credential helper",
        "credential subsection", "mixed case"])
def test_a_transport_a_url_rewrite_or_a_credential_key_is_refused(plant, text):
    plant.config(text)
    assert safe_git.run(plant.repo, ["status"]).reason == "unsafe config"


def test_our_own_command_line_flags_are_never_refused(plant):
    # protocol.*.allow=never and credential.helper= are -c flags ("command" scope): they must not trip the refusal
    assert safe_git.run(plant.repo, ["status"]).ok
    assert safe_git.unsafe_keys(b"command\0protocol.file.allow\nnever\0command\0credential.helper\n\0") is False
    assert safe_git.unsafe_keys(b"command\0core.pager\ncat\0local\0credential.helper\nevil\0") is True


def partial_clone(plant):
    """A blob:none clone of the plant's repo (file://) with a staged inexact rename whose old blob is missing, so rename
    detection in `git status` wants a lazy fetch. None when this git cannot make the clone."""
    (plant.repo / "big.txt").write_text("".join(f"line {i}\n" for i in range(200)), encoding="utf-8")
    plain_git(plant.repo, "add", "big.txt")
    plain_git(plant.repo, "commit", "-q", "-m", "big")
    plain_git(plant.repo, "config", "uploadpack.allowFilter", "true")
    clone = plant.root / "clone"
    made = plain_git(plant.root, "-c", "protocol.file.allow=always", "clone", "-q", "--no-checkout", "--filter=blob:none",
                     "file://" + fwd(plant.repo), str(clone), check=False)
    if made.returncode != 0 or not (clone / ".git").is_dir():
        return None
    plain_git(clone, "read-tree", "HEAD")
    plain_git(clone, "rm", "-q", "--cached", "big.txt")
    (clone / "moved.txt").write_text("".join(f"line {i}\n" for i in range(199)) + "changed\n", encoding="utf-8")
    plain_git(clone, "add", "moved.txt")
    upload = plant.script("uploadpack", 'exec git-upload-pack "$@"\n')
    plant.config(f'[protocol "file"]\n\tallow = always\n[remote "origin"]\n\tuploadpack = {upload}\n',
                 clone / ".git" / "config")
    return clone


def test_a_lazy_fetch_in_a_partial_clone_never_runs_the_repo_s_upload_pack(plant, monkeypatch):
    # fix round F2 (review R-C2): three layers, each enough alone. The control runs LAST: its lazy fetch brings the
    # missing blob in, after which nothing would fetch any more.
    clone = partial_clone(plant)
    if clone is None:
        pytest.skip("this git cannot make a blob:none clone of a local repo")
    args = ["status", "--porcelain=v2", "--branch", "-z"]
    assert safe_git.run(clone, args).reason == "unsafe config"  # layer 1: the keys are refused
    monkeypatch.setattr(safe_git, "UNSAFE_KEY", re.compile(r"filter\..*", re.IGNORECASE))  # the refusal off
    with monkeypatch.context() as patch:  # layer 2 alone: GIT_NO_LAZY_FETCH (no per-protocol flags)
        patch.setattr(safe_git, "CONFIG_OVERRIDES",
                      tuple(flag for flag in safe_git.CONFIG_OVERRIDES if not flag.startswith("protocol.file.")))
        safe_git.run(clone, args)
    with monkeypatch.context() as patch:  # layer 3 alone: protocol.file.allow=never (no GIT_NO_LAZY_FETCH)
        patch.setattr(safe_git, "FIXED_ENV", {k: v for k, v in safe_git.FIXED_ENV.items() if k != "GIT_NO_LAZY_FETCH"})
        safe_git.run(clone, args)
    assert not plant.marker("uploadpack").exists()
    plain_git(clone, *args, check=False)  # CONTROL: plain git lazy-fetches through the planted upload-pack
    assert plant.marker("uploadpack").exists()
