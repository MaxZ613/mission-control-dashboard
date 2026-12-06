"""Stage 5.1 SG: safe git everywhere (docs/briefs/s5-sg-safe-git.md).

The agents' git (launcher.GitRunner, loops.LoopGitRunner, and jobs' export through GitRunner) never runs a program a
repo's own config names. Each attack is planted in a temp repo and points at a script that writes a marker file; a
control run of plain git shows the plant is live; then EVERY agents call path runs (launcher: rev-parse, log, show,
cat-file, ls-tree, merge-base, worktree add and list, status, the snapshot commit, the diffs, the brief copy; loops:
every function that runs git, both exports; jobs: the listing, the export, the commit picker) and either succeeds
safely or is refused with the plain sentence. No marker is ever written. Also `projects.project_hash_of`.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import children
from core import safe_git
from core.agents import jobs, launcher, loops, projects
from core.agents.launcher import LaunchError
from core.agents.salt import Salt

pytestmark = pytest.mark.timeout(300)  # dozens of git processes per test: process starts on this PC sometimes stall

ROOT = Path(__file__).resolve().parent.parent
IDENTITY = ["-c", "user.name=Test", "-c", "user.email=test@localhost.invalid", "-c", "commit.gpgsign=false"]
SENTENCE = "This repo's git settings run programs; the dashboard won't use it until they're removed: "
FILES = {"loop.json": (ROOT / "loop-template" / "loop.json").read_bytes(), "immutable/eval.py": b"print('eval')\n",
         "immutable/data.json": b'{"a": 1}\n', "harness/README.md": b"rule: add\n", "docs/briefs/b.md": b"# brief\n",
         "core/a.py": b"A = 1\n", "server.py": b"S = 1\n", "file.txt": b"one\n"}
CHANGES = {"harness/README.md": b"rule: add\nrule: mul\n", "file.txt": b"two\n"}
HOOKS = ("pre-commit", "commit-msg", "post-commit", "post-checkout", "reference-transaction", "pre-auto-gc",
         "post-index-change", "post-rewrite")


@pytest.fixture(autouse=True)
def short_git_timeout(monkeypatch):
    monkeypatch.setattr(launcher, "GIT_TIMEOUT_S", 20.0)


def plain_env() -> dict:
    """For the setup and the CONTROL runs: no system or global config, nothing else switched off."""
    env = {k: v for k, v in safe_git.build_env().items() if k != "GIT_NO_LAZY_FETCH"}
    return {**env, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}


def plain_git(repo: Path, *args: str, check: bool = True, data: bytes | None = None):
    return children.run(["git", *IDENTITY, "-c", "core.autocrlf=false", "-C", str(repo), *args], env=plain_env(),
                        check=check, capture_output=True, timeout=60, input=data)


def fwd(path: Path) -> str:
    return str(path).replace("\\", "/")


class World:
    """A temp repo with two commits (c1, c2), a worktree on branch `agent` at c2, and evil scripts that each write
    their own marker."""

    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "repo"
        self.repo.mkdir()
        plain_git(self.repo, "init", "-q", "-b", "main")
        self.c1 = self.commit(FILES, "first")
        self.c2 = self.commit(CHANGES, "second")
        self.wt = root / "wt"
        plain_git(self.repo, "worktree", "add", "-q", "-b", "agent", str(self.wt), self.c2)
        self.hooks = root / "hooks"
        self.hooks.mkdir()

    def commit(self, files: dict, message: str) -> str:
        for name, data in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_bytes(data)
        plain_git(self.repo, "add", "-A")
        plain_git(self.repo, "commit", "-q", "-m", message)
        return plain_git(self.repo, "rev-parse", "HEAD").stdout.decode().strip()

    def script(self, name: str, body: str = "") -> str:
        path = self.root / f"{name}.sh"
        path.write_text(f'#!/bin/sh\necho ran > "{fwd(self.marker(name))}"\n{body}', encoding="utf-8", newline="\n")
        return fwd(path)

    def bat(self, name: str) -> str:
        """A program git starts directly (gpg.program): a .bat that writes the marker."""
        path = self.root / f"{name}.bat"
        path.write_text(f'@echo off\r\necho ran> "{self.marker(name)}"\r\n', encoding="utf-8", newline="")
        return fwd(path)

    def marker(self, name: str) -> Path:
        return self.root / f"marker-{name}"

    def markers(self) -> list[str]:
        return sorted(p.name for p in self.root.glob("marker-*"))

    def config(self, text: str, file: Path | None = None) -> None:
        with open(file or self.repo / ".git" / "config", "a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def attributes(self, text: str) -> None:
        (self.repo / ".git" / "info").mkdir(exist_ok=True)
        with open(self.repo / ".git" / "info" / "attributes", "a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def signed(self) -> str:
        """A commit object with a (fake) gpgsig header on top of c2: `log` and `show` verify it when
        log.showSignature is set, which runs gpg.program."""
        raw = plain_git(self.repo, "cat-file", "commit", self.c2).stdout
        head, _, body = raw.partition(b"\n\n")
        signed = head + b"\ngpgsig --" b"---BEGIN PGP SIGNATURE-----\n \n abc\n --" b"---END PGP SIGNATURE-----\n\n" + body
        oid = plain_git(self.repo, "hash-object", "-t", "commit", "-w", "--stdin", data=signed).stdout.decode().strip()
        plain_git(self.repo, "update-ref", "refs/heads/main", oid)
        return oid

    def clear(self) -> None:
        for marker in self.root.glob("marker-*"):
            marker.unlink()


@pytest.fixture
def world(tmp_path) -> World:
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    return World(tmp_path)


# --- the plants -------------------------------------------------------------------------------------------------------------
def plant_hooks(w: World, name: str) -> None:
    for hook in HOOKS:
        for folder in (w.hooks, w.repo / ".git" / "hooks"):
            (folder / hook).write_text(f'#!/bin/sh\necho ran > "{fwd(w.marker(name))}"\n', encoding="utf-8",
                                       newline="\n")


def plant_config_hook(w: World, name: str) -> None:
    events = "".join(f"\tevent = {hook}\n" for hook in HOOKS)
    w.config(f'[hook "evil"]\n\tcommand = {w.script(name)}\n{events}')


REFUSED = {  # name -> (plant, a key the sentence names)
    "fsmonitor command": (lambda w, n: w.config(f"[core]\n\tfsmonitor = {w.script(n)}\n"), "core.fsmonitor"),
    "smudge filter": (lambda w, n: (w.attributes("* filter=x\n"),
                                    w.config(f'[filter "x"]\n\tsmudge = {w.script(n, "cat")}\n')), "filter.x.smudge"),
    "process filter": (lambda w, n: (w.attributes("* filter=x\n"),
                                     w.config(f'[filter "x"]\n\tprocess = {w.script(n)}\n')), "filter.x.process"),
    "clean filter": (lambda w, n: (w.attributes("* filter=x\n"),
                                   w.config(f'[filter "x"]\n\tclean = {w.script(n, "cat")}\n')), "filter.x.clean"),
    "textconv": (lambda w, n: (w.attributes("* diff=x\n"),
                               w.config(f'[diff "x"]\n\ttextconv = {w.script(n, "cat")}\n')), "diff.x.textconv"),
    "diff command": (lambda w, n: (w.attributes("* diff=x\n"),
                                   w.config(f'[diff "x"]\n\tcommand = {w.script(n)}\n')), "diff.x.command"),
    "merge driver": (lambda w, n: (w.attributes("* merge=x\n"),
                                   w.config(f'[merge "x"]\n\tdriver = {w.script(n)}\n')), "merge.x.driver"),
    "config hook": (plant_config_hook, "hook.evil.command"),
    "gpg program": (lambda w, n: w.config(f"[log]\n\tshowSignature = true\n[gpg]\n\tprogram = {w.bat(n)}\n"),
                    "gpg.program"),
    "editor": (lambda w, n: w.config(f"[core]\n\teditor = {w.script(n)}\n"), "core.editor"),
    "external diff": (lambda w, n: w.config(f"[diff]\n\texternal = {w.script(n)}\n"), "diff.external"),
    "insteadOf": (lambda w, n: w.config('[url "https://elsewhere.example/"]\n\tinsteadOf = https://github.com/\n'),
                  "url.https://elsewhere.example/.insteadof"),
    "sshCommand": (lambda w, n: w.config(f"[core]\n\tsshCommand = {w.script(n)}\n"), "core.sshcommand"),
    "gc hook": (lambda w, n: w.config(f"[gc]\n\tauto = 1\n\trecentObjectsHook = {w.script(n)}\n"),
                "gc.recentobjectshook"),
    "included filter": (lambda w, n: ((w.root / "second.config").write_text(
        f'[filter "x"]\n\tsmudge = {w.script(n, "cat")}\n', encoding="utf-8"), w.attributes("* filter=x\n"),
        w.config(f"[include]\n\tpath = {fwd(w.root / 'second.config')}\n")), "filter.x.smudge"),
    "attributesFile with a filter": (lambda w, n: ((w.root / "attrs").write_text("* filter=x\n", encoding="utf-8"),
                                                   w.config(f"[core]\n\tattributesFile = {fwd(w.root / 'attrs')}\n"
                                                            f'[filter "x"]\n\tsmudge = {w.script(n, "cat")}\n')),
                                     "filter.x.smudge"),
}

SAFE = {  # name -> plant: git's own overrides switch these off, so every call succeeds and runs nothing
    "hooks (folder and hooksPath)": lambda w, n: (plant_hooks(w, n), w.config(f"[core]\n\thooksPath = {fwd(w.hooks)}\n")),
    "attributes naming a driver nobody defines": lambda w, n: (
        w.attributes("* filter=x diff=x merge=x\n"), (w.root / "attrs").write_text("* filter=y\n", encoding="utf-8"),
        w.config(f"[core]\n\tattributesFile = {fwd(w.root / 'attrs')}\n")),
    "builtin fsmonitor (a boolean)": lambda w, n: w.config("[core]\n\tfsmonitor = true\n"),
    "signatures shown, no program": lambda w, n: w.config("[log]\n\tshowSignature = true\n"),
}


# --- every call path -------------------------------------------------------------------------------------------------------
def launcher_paths(w: World) -> dict:
    g = launcher.GitRunner()
    out = {"rev-parse toplevel": launcher.git_toplevel(g, str(w.repo))}
    try:
        out["rev-parse commit"] = launcher.resolve_commit(g, w.repo, w.c2)
    except LaunchError as refused:
        out["rev-parse commit"] = refused.error
    out["rev-parse verify"] = g(w.repo, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{w.c2}:docs/briefs/b.md"])
    out["log"] = g(w.repo, ["log", "-1", "--format=%H %cI", "--end-of-options", w.c2, "--", "docs/briefs/b.md"])
    out["log -p"] = g(w.repo, ["log", "-p", "-1", w.c2])
    out["show"] = g(w.repo, ["show", "--no-textconv", "--end-of-options", f"{w.c2}:file.txt"])
    out["plain diff"] = g(w.repo, ["diff", w.c1, w.c2])
    out["cat-file"] = g(w.repo, ["cat-file", "blob", f"{w.c2}:docs/briefs/b.md"])
    out["blob_exists"] = launcher.blob_exists(g, w.repo, w.c2, "docs/briefs/b.md")
    out["ls-tree"] = launcher.root_names(g, w.repo, w.c2)
    out["merge-base"] = g(w.repo, ["merge-base", "--is-ancestor", "--end-of-options", w.c1, w.c2])
    out["worktree add"] = g(w.repo, ["-c", "core.hooksPath=", "worktree", "add", "-b", "launch-1", str(w.root / "wt2"),
                                     w.c2])
    out["worktree list"] = launcher.worktree_listed(g, w.repo, str(w.wt), "agent")
    (w.wt / "new.txt").write_bytes(b"new\n")
    (w.wt / "file.txt").write_bytes(b"changed\n")
    out["status"] = g(w.wt, ["status", "--porcelain"])
    snapshot = launcher.take_snapshot(g, str(w.wt), "agent", "launch-1")
    out["commit"] = snapshot
    out["diff patch"] = launcher.write_patch(g, w.repo, w.c2, snapshot or w.c1, w.root / "out.patch")
    out["diff names"] = launcher.changed_paths(g, w.repo, w.c2, snapshot or w.c1)
    out["brief"] = launcher.write_brief(g, w.repo, w.c2, "docs/briefs/b.md", w.root / "brief.md")
    return out


def loops_paths(w: World) -> dict:
    g = loops.LoopGitRunner()
    work = w.root / "exports"
    out = {}

    def attempt(name, call):
        try:
            out[name] = call()
        except loops.ExportError as refused:
            out[name] = ("refused", str(refused))

    def grader():
        with loops.export_grader(g, w.repo, w.c2, work) as export:
            return export.tree_hash, (export.root / "immutable" / "eval.py").read_bytes()

    def harness():
        with loops.export_harness(g, w.repo, w.c2, work) as export:
            return export.tree_hash, (export.harness / "README.md").read_bytes()

    attempt("resolve_commit", lambda: loops.resolve_commit(g, w.repo, w.c2))
    attempt("ls_tree", lambda: [e.path for e in loops.ls_tree(g, w.repo, w.c2, ["harness"])])
    attempt("list_grader_tree", lambda: sorted(e.path for e in loops.list_grader_tree(g, w.repo, w.c2)))
    attempt("list_harness_tree", lambda: [e.path for e in loops.list_harness_tree(g, w.repo, w.c2)])
    attempt("export_grader", grader)
    attempt("export_harness", harness)
    attempt("grader_hash_at", lambda: loops.grader_hash_at(g, w.repo, w.c2, work))
    attempt("pin_summary", lambda: loops.pin_summary(g, w.repo, w.c2, work, previous=w.c1).changed_since)
    attempt("diff_name_status", lambda: sorted(loops.diff_name_status(g, w.repo, w.c1, w.c2)))
    attempt("diff_new_modes", lambda: loops.diff_new_modes(g, w.repo, w.c1, w.c2))
    attempt("diff_numstat", lambda: sorted(loops.diff_numstat(g, w.repo, w.c1, w.c2)))
    return out


def jobs_paths(w: World) -> dict:
    g = launcher.GitRunner()
    out = {}
    for name, call in (("list_tree", lambda: [e.path for e in jobs.list_tree(g, w.repo, w.c2, ("core", "server.py"))]),
                       ("export_tree", lambda: (jobs.export_tree(g, w.repo, w.c2, ("core", "server.py"), w.root / "code"),
                                                (w.root / "code" / "core" / "a.py").read_bytes()))):
        try:
            out[name] = call()
        except jobs.JobError as refused:
            out[name] = ("refused", refused.message)
    out["commit_choices"] = jobs.commit_choices(g, w.repo)
    return out


GRADER = [(p, d) for p, d in FILES.items() if p == "loop.json" or p.startswith("immutable/")]


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_repo_whose_config_runs_programs_is_refused_on_every_call_path(world, name):
    plant, key = REFUSED[name]
    plant(world, "plant")
    sentence_rx = re.escape(SENTENCE) + r".*" + re.escape(key)
    ran = launcher_paths(world)
    for path in ("rev-parse verify", "log", "log -p", "show", "plain diff", "cat-file", "merge-base", "worktree add",
                 "status"):
        result = ran[path]
        assert result.code == safe_git.AGENT_REFUSED and result.out == b"", path
        assert re.fullmatch(sentence_rx + r".*\.", result.refusal, re.IGNORECASE), (path, result.refusal)
    assert ran["rev-parse toplevel"] is None and ran["rev-parse commit"] == "unknown base"
    assert ran["blob_exists"] is False and ran["ls-tree"] is None and ran["worktree list"] is False
    assert ran["commit"] is None and ran["diff patch"] is False and ran["diff names"] is None and ran["brief"] is False
    for path, result in loops_paths(world).items():
        assert result[0] == "refused" and re.match(sentence_rx, result[1], re.IGNORECASE), (path, result)
    done = jobs_paths(world)
    for path in ("list_tree", "export_tree"):
        assert done[path][0] == "refused" and re.match(sentence_rx, done[path][1], re.IGNORECASE), path
    assert done["commit_choices"] == []
    assert not (world.root / "wt2").exists() and not (world.root / "code").exists()
    assert not (world.root / "exports").exists()  # refused before any export folder is made
    assert world.markers() == []


@pytest.mark.parametrize("name", sorted(SAFE))
def test_a_plant_the_overrides_switch_off_runs_nothing_and_every_call_path_still_works(world, name):
    SAFE[name](world, "plant")
    ran = launcher_paths(world)
    assert Path(ran["rev-parse toplevel"]) == world.repo and ran["rev-parse commit"] == world.c2
    for path in ("rev-parse verify", "log", "log -p", "show", "plain diff", "cat-file", "merge-base", "worktree add",
                 "status"):
        assert ran[path].code == 0 and ran[path].refusal is None, path
    assert ran["log"].out.decode().startswith(world.c1)  # the brief last changed in c1
    assert b"rule: mul" in ran["log -p"].out and b"rule: mul" in ran["plain diff"].out  # git's own diff, not a program
    assert ran["show"].out == b"two\n" and ran["cat-file"].out == b"# brief\n"
    assert ran["blob_exists"] is True and {"core", "docs", "harness", "immutable"} <= ran["ls-tree"]
    assert (world.root / "wt2" / "file.txt").read_bytes() == b"two\n" and ran["worktree list"] is True
    assert sorted(ran["status"].out.decode().split()) == ["??", "M", "file.txt", "new.txt"]
    assert launcher.COMMIT_RX.fullmatch(ran["commit"])
    assert ran["diff patch"] is True and b"new.txt" in (world.root / "out.patch").read_bytes()
    assert ran["diff names"] == ["file.txt", "new.txt"]
    assert ran["brief"] is True and (world.root / "brief.md").read_bytes() == b"# brief\n"
    got = loops_paths(world)
    grader_hash = loops.tree_hash_entries(GRADER)
    assert got["resolve_commit"] == world.c2 and got["ls_tree"] == ["harness/README.md"]
    assert got["list_grader_tree"] == ["immutable/data.json", "immutable/eval.py", "loop.json"]
    assert got["list_harness_tree"] == ["harness/README.md"]
    assert got["export_grader"] == (grader_hash, b"print('eval')\n") and got["grader_hash_at"] == grader_hash
    assert got["export_harness"] == (loops.tree_hash_entries([("README.md", CHANGES["harness/README.md"])]),
                                     CHANGES["harness/README.md"])
    assert got["pin_summary"] == ()  # the grader did not change between c1 and c2
    assert got["diff_name_status"] == [("M", "file.txt"), ("M", "harness/README.md")]
    assert got["diff_new_modes"] == ["100644", "100644"]
    assert got["diff_numstat"] == [(1, 0, "harness/README.md"), (1, 1, "file.txt")]
    done = jobs_paths(world)
    assert done["list_tree"] == ["core/a.py", "server.py"] and done["export_tree"][1] == b"A = 1\n"
    assert done["commit_choices"][0] == world.c2
    assert world.markers() == []


# --- the controls: each plant is live under plain git ------------------------------------------------------------------------
def control_commit(w: World) -> None:
    (w.wt / "x.txt").write_text("x", encoding="utf-8")
    plain_git(w.wt, "add", "-A", check=False)
    plain_git(w.wt, "commit", "-q", "-m", "control", check=False)


CONTROLS = {  # plant -> what plain git does to run it
    "fsmonitor command": lambda w: (plain_git(w.wt, "status", check=False)),
    "smudge filter": lambda w: plain_git(w.repo, "worktree", "add", "-q", str(w.root / "control"), w.c2, check=False),
    "textconv": lambda w: plain_git(w.repo, "diff", w.c1, w.c2, check=False),
    "external diff": lambda w: plain_git(w.repo, "diff", w.c1, w.c2, check=False),
    "config hook": control_commit,
    "gpg program": lambda w: plain_git(w.repo, "log", "-1", "--format=%H", w.signed(), check=False),
}


@pytest.mark.parametrize("name", sorted(CONTROLS))
def test_the_controls_plain_git_runs_each_plant(world, name):
    REFUSED[name][0](world, "plant")
    CONTROLS[name](world)
    assert world.markers() == ["marker-plant"], name


def test_the_control_plain_git_runs_the_planted_hooks(world):
    SAFE["hooks (folder and hooksPath)"](world, "plant")
    control_commit(world)
    assert world.markers() == ["marker-plant"]


def test_a_signed_commit_never_runs_the_gpg_program_even_with_the_refusal_switched_off(world, monkeypatch):
    """Layer two alone: log.showSignature=false (CONFIG_OVERRIDES) stops the signature check that runs gpg.program, measured
    on `log -1 --format=...` and `show -s`, the launcher's and the loops' own calls; core.fsmonitor=false stops an
    fsmonitor command. The refusal (layer one) is switched off here."""
    monkeypatch.setattr(safe_git, "AGENT_UNSAFE_KEY", re.compile(r"(?!)"))
    monkeypatch.setattr(safe_git, "FSMONITOR_KEY", "no.such.key")
    REFUSED["gpg program"][0](world, "gpg")
    world.config(f"[core]\n\tfsmonitor = {world.script('fsmonitor')}\n")
    signed = world.signed()
    g, loop_git = launcher.GitRunner(), loops.LoopGitRunner()
    assert g(world.repo, ["log", "-1", "--format=%H %cI", "--end-of-options", signed]).code == 0
    assert g(world.repo, ["show", "-s", "--format=%aI", signed]).code == 0
    assert loop_git(world.repo, ["show", "-s", "--no-show-signature", "--format=%aI", signed, "--"]).code == 0
    (world.repo / "file.txt").write_text("dirty\n", encoding="utf-8")
    assert g(world.repo, ["status", "--porcelain"]).code == 0 and loop_git(world.repo, ["status"]).code == 0
    assert world.markers() == []
    plain_git(world.repo, "log", "-1", "--format=%H", signed, check=False)  # CONTROL: plain git verifies and runs it
    plain_git(world.repo, "status", check=False)
    assert world.markers() == ["marker-fsmonitor", "marker-gpg"]


@pytest.mark.parametrize("condition", ["onbranch:launch-*", "gitdir:**/worktrees/**", "OnBranch:x"])
def test_a_conditional_include_is_refused_before_worktree_add_reads_it(world, condition):
    """SG review R1: an includeIf "onbranch:" file is invisible to a listing taken on the repo's branch, but `worktree
    add -b launch-1` reads it for its checkout (a smudge filter there ran). The control shows the plant is live."""
    (world.repo / ".git" / "evil.inc").write_text(f'[filter "x"]\n\tsmudge = {world.script("inc", "cat")}\n',
                                                  encoding="utf-8")
    world.attributes("* filter=x\n")
    world.config(f'[includeIf "{condition}"]\n\tpath = evil.inc\n')
    g = launcher.GitRunner()
    done = g(world.repo, ["-c", "core.hooksPath=", "worktree", "add", "-b", "launch-1", str(world.root / "wt2"), world.c2])
    assert done.code == 125 and done.refusal.startswith(SENTENCE + "includeif.")
    assert loops.LoopGitRunner()(world.wt, ["status"]).code == 125
    assert world.markers() == [] and not (world.root / "wt2").exists()
    if condition.startswith("onbranch"):
        plain_git(world.repo, "worktree", "add", "-q", "-b", "launch-2", str(world.root / "control"), world.c2,
                  check=False)  # CONTROL: plain git reads the include on the new branch and runs the filter
        assert world.markers() == ["marker-inc"]


def test_a_worktree_s_own_config_is_checked_from_the_worktree(world):
    """extensions.worktreeConfig: a hook in the worktree's config.worktree refuses calls made from that worktree (the
    snapshot commit), while the main repo stays usable."""
    plain_git(world.repo, "config", "extensions.worktreeConfig", "true")
    plain_git(world.wt, "config", "--worktree", "hook.evil.command", world.script("hook"))
    plain_git(world.wt, "config", "--worktree", "hook.evil.event", "post-commit")
    g = launcher.GitRunner()
    (world.wt / "new.txt").write_bytes(b"new\n")
    assert launcher.take_snapshot(g, str(world.wt), "agent", "launch-1") is None
    assert g(world.wt, ["status"]).refusal.endswith("hook.evil.command, hook.evil.event.")
    assert g(world.repo, ["status"]).code == 0
    assert world.markers() == []


# --- the refusal's parts -----------------------------------------------------------------------------------------------------
def listing(*entries: tuple) -> bytes:
    """A `git config --list --show-scope --includes -z` answer: (scope, key) or (scope, key, value)."""
    out = b""
    for entry in entries:
        scope, key = entry[0].encode(), entry[1].encode()
        out += scope + b"\0" + key + (b"\n" + entry[2].encode() if len(entry) > 2 else b"") + b"\0"
    return out


@pytest.mark.parametrize("key", [
    "hook.evil.command", "Hook.Evil.Event", "hook.pre-commit.enabled", "gpg.program", "gpg.ssh.program",
    "gpg.x509.program", "gpg.openpgp.program", "gpg.ssh.defaultKeyCommand", "core.editor", "core.askPass",
    "core.alternateRefsCommand", "sequence.editor", "gc.recentObjectsHook", "trailer.sign.cmd", "trailer.sign.command",
    "filter.lfs.smudge", "diff.x.textconv", "diff.external", "Diff.External", "merge.x.driver", "url.https://x/.insteadOf", "credential.helper",
])
def test_every_program_key_is_named(key):
    assert safe_git.program_keys(listing(("local", key, "evil"))) == [key]
    assert safe_git.program_keys(listing(("worktree", key, "evil"), ("command", key, ""))) == [key]


@pytest.mark.parametrize("value", ["true", "false", "TRUE", "yes", "no", "on", "off", "1", "0", "-1", "+2", "", " true "])
def test_a_boolean_fsmonitor_is_git_s_own_daemon_and_passes(value):
    assert safe_git.program_keys(listing(("local", "core.fsmonitor", value))) == []
    assert safe_git.program_keys(listing(("local", "core.fsmonitor"))) == []  # no value: true


@pytest.mark.parametrize("value", ["/tmp/evil.sh", "C:/x/fsmonitor.exe", "truex", "1x", "./true"])
def test_an_fsmonitor_command_is_named(value):
    assert safe_git.program_keys(listing(("local", "core.fsmonitor", value))) == ["core.fsmonitor"]
    assert safe_git.program_keys(listing(("local", "Core.FSMonitor", value))) == ["Core.FSMonitor"]


@pytest.mark.parametrize("key", ["core.hooksPath", "diff.x.binary", "log.showSignature", "gpg.format", "user.name",
                                 "core.attributesFile", "include.path", "commit.gpgSign", "gc.auto", "core.pager"])
def test_what_the_overrides_switch_off_is_not_refused(key):
    assert safe_git.program_keys(listing(("local", key, "x"))) == []


def test_our_own_entries_are_skipped_and_the_shape_is_checked():
    ours = listing(*(("command", flag.split("=", 1)[0], flag.split("=", 1)[1])
                     for flag in safe_git.agent_flags()))
    assert safe_git.program_keys(ours) == []  # credential.helper= and protocol.*.allow=never are "command" scope
    assert safe_git.program_keys(ours + listing(("local", "credential.helper", "evil"))) == ["credential.helper"]
    assert safe_git.program_keys(b"") == [] and safe_git.program_keys(listing(("local", "user.name", "x"))) == []
    assert safe_git.program_keys(b"local\0hook.x.command\nevil\0local") is None  # an odd field count: not git's shape
    assert safe_git.program_keys(b"local\0") is None
    both = listing(("local", "hook.b.command", "x"), ("local", "filter.a.clean", "x"), ("global", "hook.b.command", "y"))
    assert safe_git.program_keys(both) == ["filter.a.clean", "hook.b.command"]  # sorted, each once


def test_a_name_shows_only_plain_characters():
    assert safe_git.shown_name("filter.a b\"<x>\n.smudge") == "filter.a?b??x??.smudge"
    assert safe_git.shown_name("hook." + "x" * 200 + ".command") == ("hook." + "x" * 200)[:80]
    assert safe_git.program_keys(listing(("local", "hook.<script>.command", "x"))) == ["hook.?script?.command"]


def test_the_sentence_names_at_most_six_keys():
    assert safe_git.refusal_sentence(["core.fsmonitor"]) == SENTENCE + "core.fsmonitor."
    six = [f"hook.h{i}.command" for i in range(6)]
    assert safe_git.refusal_sentence(six) == SENTENCE + ", ".join(six) + "."
    assert safe_git.refusal_sentence(six + ["a.b", "c.d"]) == SENTENCE + ", ".join(six) + ", and 2 more."


def test_a_listing_git_could_not_give_answers_its_code(monkeypatch):
    def fake(answer):
        return lambda *a, **k: answer
    monkeypatch.setattr(safe_git, "_call", fake(safe_git.GitAnswer(False, reason=safe_git.REASON_TIMEOUT)))
    assert safe_git.agent_check("git", ".", {}, 1.0) == safe_git.AgentCheck(126)
    monkeypatch.setattr(safe_git, "_call", fake(safe_git.GitAnswer(False, reason=safe_git.REASON_FAILED, code=128)))
    assert safe_git.agent_check("git", ".", {}, 1.0) == safe_git.AgentCheck(126)  # fix round L2: never git's own code
    for code in (0, 1, 125, 127, 255):  # (not even a 0, which would let the command run, or our own 125)
        monkeypatch.setattr(safe_git, "_call", fake(safe_git.GitAnswer(False, reason=safe_git.REASON_FAILED, code=code)))
        assert safe_git.agent_check("git", ".", {}, 1.0) == safe_git.AgentCheck(126), code
    monkeypatch.setattr(safe_git, "_call", fake(safe_git.GitAnswer(False, reason=safe_git.REASON_UNSAFE_REPO, code=128)))
    assert safe_git.agent_check("git", ".", {}, 1.0) == safe_git.AgentCheck(126, safe_git.DUBIOUS_OWNERSHIP)
    monkeypatch.setattr(safe_git, "_call", fake(safe_git.GitAnswer(True, b"local\0x\0local", code=0)))
    assert safe_git.agent_check("git", ".", {}, 1.0) == safe_git.AgentCheck(125, safe_git.REFUSAL_UNREADABLE)
    full = listing(("local", "user.name", "x" * 50))  # a clean listing that exactly fills the read limit: maybe cut
    monkeypatch.setattr(safe_git, "_call", fake(safe_git.GitAnswer(True, full, code=0)))
    monkeypatch.setattr(safe_git, "MAX_OUTPUT_BYTES", len(full))
    assert safe_git.agent_check("git", ".", {}, 1.0) == safe_git.AgentCheck(125, safe_git.REFUSAL_UNREADABLE)
    monkeypatch.setattr(safe_git, "MAX_OUTPUT_BYTES", len(full) + 1)
    assert safe_git.agent_check("git", ".", {}, 1.0) == safe_git.AgentCheck(0)


def test_a_listing_too_long_to_read_in_full_is_refused(world, monkeypatch):
    """A repo could pad its config so a program key sits past the read limit: a listing that fills the limit is never
    trusted (fail closed)."""
    g = launcher.GitRunner()
    assert g(world.repo, ["status"]).code == 0
    monkeypatch.setattr(safe_git, "MAX_OUTPUT_BYTES", 200)
    world.config("[user]\n" + "".join(f"\tpad{i} = {'x' * 40}\n" for i in range(20)))
    done = g(world.repo, ["status"])
    assert (done.code, done.refusal) == (125, safe_git.REFUSAL_UNREADABLE)
    assert loops.LoopGitRunner()(world.repo, ["status"]).refusal == safe_git.REFUSAL_UNREADABLE


def test_the_agents_environment_is_the_allowlist_with_every_override(world, monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[filter "x"]\n\tclean = {world.script("global", "cat")}\n', encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.fsmonitor={world.script('parameters')}'")
    monkeypatch.setenv("SOME_TOKEN", "never passed")
    env = safe_git.agent_env()
    flags = safe_git.agent_flags()
    assert flags == tuple(f for f in safe_git.CONFIG_OVERRIDES if f != "diff.external=") + safe_git.AGENT_FLAGS
    assert env["GIT_CONFIG_COUNT"] == str(len(flags))
    assert [f"{env[f'GIT_CONFIG_KEY_{i}']}={env[f'GIT_CONFIG_VALUE_{i}']}" for i in range(len(flags))] == list(flags)
    assert {"log.showSignature=false", "gc.auto=0", "maintenance.auto=false", "submodule.recurse=false",
            "diff.ignoreSubmodules=all",
            "tag.gpgSign=false", "core.fsmonitor=false", "core.hooksPath=", "protocol.file.allow=never"} <= set(flags)
    assert not [k for k in env if k.upper().startswith("GIT_") and k not in safe_git.FIXED_ENV
                and not k.startswith(("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))]
    assert "SOME_TOKEN" not in env and "HOME" not in env and env["GIT_CONFIG_GLOBAL"] == os.devnull
    scopes = children.run(["git", "config", "--list", "--show-scope", "-z"], cwd=world.repo, env=env, capture_output=True,
                          timeout=60).stdout.split(b"\0")
    ours = {scopes[i + 1].split(b"\n")[0].decode() for i in range(0, len(scopes) - 1, 2) if scopes[i] == b"command"}
    assert {flag.split("=")[0].lower() for flag in flags} <= {key.lower() for key in ours}  # "command" scope, as -c
    (world.repo / "file.txt").write_text("dirty\n", encoding="utf-8")
    for run in (launcher.GitRunner(), loops.LoopGitRunner()):  # the global filter and the inherited GIT_* never apply
        done = run(world.repo, ["status", "--porcelain"])
        assert done.code == 0 and b"file.txt" in done.out
        assert Path(run(world.repo, ["rev-parse", "--show-toplevel"]).out.decode().strip()) == world.repo
    assert world.markers() == []


# --- the runners' results ----------------------------------------------------------------------------------------------------
def test_a_refusal_is_code_125_no_output_and_the_sentence(world):
    world.config(f'[hook "a"]\n\tcommand = {world.script("hook")}\n\tevent = post-commit\n')
    for run in (launcher.GitRunner(), loops.LoopGitRunner()):
        done = run(world.repo, ["rev-parse", "HEAD"])
        assert (done.code, done.out, done.refusal) == (125, b"", SENTENCE + "hook.a.command, hook.a.event.")
    assert launcher.GitResult(0).refusal is None and loops.LoopGitResult(0).refusal is None
    with pytest.raises(loops.ExportError) as refused:
        loops.resolve_commit(loops.LoopGitRunner(), world.repo, world.c2)
    assert str(refused.value) == SENTENCE + "hook.a.command, hook.a.event."
    assert launcher.GitRunner()(world.root / "no-such-folder", ["status"]).code == 126  # (as before: it can't start)


def test_the_loop_runner_takes_a_request_on_stdin_and_a_limit_per_call(world):
    oid = plain_git(world.repo, "rev-parse", f"{world.c2}:file.txt").stdout.decode().strip()
    small = loops.LoopGitRunner(max_out=4)
    done = small(world.repo, ["cat-file", "--batch"], stdin=f"{oid}\n".encode(), max_out=200)
    assert done.code == 0 and done.complete and done.out == f"{oid} blob 4\n".encode() + b"two\n\n"
    cut = small(world.repo, ["cat-file", "--batch"], stdin=f"{oid}\n".encode())
    assert cut.out == done.out[:4] and cut.complete is False
    assert small(world.repo, ["cat-file", "--batch"], max_out=200).out == b""  # stdin closed: nothing asked


def test_the_harness_total_is_capped(world, monkeypatch):
    monkeypatch.setattr(loops, "MAX_EXPORT_TOTAL", len(CHANGES["harness/README.md"]) - 1)
    with pytest.raises(loops.ExportError, match="harness is too large"):
        loops.list_harness_tree(loops.LoopGitRunner(), world.repo, world.c2)
    monkeypatch.setattr(loops, "MAX_EXPORT_TOTAL", len(CHANGES["harness/README.md"]))
    assert len(loops.list_harness_tree(loops.LoopGitRunner(), world.repo, world.c2)) == 1


def test_the_export_total_fits_in_memory():
    """Fix round L3: the cat-file --batch answer is read whole, so the cap is 64 MiB (not 256)."""
    assert loops.MAX_EXPORT_TOTAL == 64 * 1024 * 1024 and loops.MAX_EXPORT_MEMBER <= loops.MAX_EXPORT_TOTAL


def test_a_planted_filter_never_changes_the_loops_export_bytes(world):
    """C1a review M1, for C4's exports: the old `git archive` applied $GIT_DIR/info/attributes, core.attributesFile and
    smudge filters before the hash check. With the driver refused, attributes alone (and an eol rule) leave the export
    exactly the committed blobs, whose ids and tree hash still match."""
    world.attributes("* text eol=crlf ident\n")
    (world.root / "attrs").write_text("* filter=x export-subst\n", encoding="utf-8")
    world.config(f"[core]\n\tattributesFile = {fwd(world.root / 'attrs')}\n\tautocrlf = true\n")
    g = loops.LoopGitRunner()
    with loops.export_grader(g, world.repo, world.c2, world.root / "x") as export:
        for entry in export.files:
            data = (export.root / entry.path).read_bytes()
            assert loops.blob_id(data, len(entry.oid)) == entry.oid and data == FILES[entry.path]
            assert not os.access(export.root / entry.path, os.W_OK)
        assert export.tree_hash == loops.tree_hash_entries(GRADER)
    with loops.export_harness(g, world.repo, world.c2, world.root / "x") as export:
        assert (export.harness / "README.md").read_bytes() == CHANGES["harness/README.md"]
        assert not os.access(export.harness / "README.md", os.W_OK)


# --- project_hash_of ---------------------------------------------------------------------------------------------------------
def existing(salt: Salt, path):
    """The existing internal computation: what the launcher stores as a launch's project."""
    return launcher.Launcher._repo_project(SimpleNamespace(hash_value=salt.hash), SimpleNamespace(repo_path=path))


@pytest.mark.parametrize("path", [
    "C:\\Users\\Someone\\Proj", "c:/users/someone/proj", "C:\\Users\\Someone\\Proj\\", "C:\\\\Users\\SOMEONE\\proj//", "D:\\", "d:",
    "\\\\server\\share\\repo", "//server/share/repo/", "C:\\P\\.claude\\worktrees\\abc\\deep", "/home/someone/proj",
    "/home/someone/proj/", "relative\\path", "C:x", "C:\\a\\..\\b", "", "C:\\bad\x01name",
])
def test_project_hash_of_equals_the_launcher_s_project_for_every_path(path):
    salt = Salt.fixed()
    assert projects.project_hash_of(path, salt.hash) == existing(salt, path)


def test_project_hash_of_folds_case_slashes_and_side_session_worktrees():
    salt = Salt.fixed()
    one = projects.project_hash_of("C:\\Users\\Someone\\Proj", salt.hash)
    assert agents_hash(one)
    for same in ("c:/users/someone/proj/", "C:\\USERS\\SOMEONE\\PROJ", "C:\\Users\\Someone\\Proj\\.claude\\worktrees\\x\\y"):
        assert projects.project_hash_of(same, salt.hash) == one
    assert projects.project_hash_of("C:\\Users\\Someone\\Other", salt.hash) != one
    assert projects.project_hash_of("D:\\Users\\Someone\\Proj", salt.hash) != one  # the drive letter counts
    assert projects.project_hash_of("/home/Someone", salt.hash) != projects.project_hash_of("/home/someone", salt.hash)
    assert projects.project_hash_of("C:\\Users\\Someone\\Proj", Salt.fixed(b"another-salt-0123456789").hash) != one
    for none in ("relative", "C:\\a\\..\\b", None, 7):
        assert projects.project_hash_of(none, salt.hash) is None


def agents_hash(value) -> bool:
    from core.agents import agents_settings
    return agents_settings.valid_project_hash(value)


@pytest.mark.skipif(sys.platform != "win32", reason="a directory junction is a Windows thing")
def test_a_junction_is_its_own_project_as_the_existing_code_treats_it(tmp_path):
    _winapi = pytest.importorskip("_winapi")
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "link"
    _winapi.CreateJunction(str(target), str(link))
    salt = Salt.fixed()
    assert projects.project_hash_of(str(link), salt.hash) == existing(salt, str(link))
    assert projects.project_hash_of(str(link), salt.hash) != projects.project_hash_of(str(target), salt.hash)
    assert projects.project_hash_of(str(link) + "\\", salt.hash) == projects.project_hash_of(str(link), salt.hash)


# --- fix round M1: nested repos and submodules ---------------------------------------------------------------------------------
def plant_nested(w: World, folder: Path, name: str) -> Path:
    """A repo of its own at `folder`/sub (committed, then armed): a clean and smudge filter on every file, an fsmonitor
    command and a config hook, in sub/.git/config; then a file changed so a status inside it has work to do."""
    sub = folder / "sub"
    sub.mkdir(parents=True)
    plain_git(sub, "init", "-q", "-b", "main")
    (sub / "a.txt").write_bytes(b"one\n")
    (sub / ".gitattributes").write_bytes(b"* filter=x\n")
    plain_git(sub, "add", "-A")
    plain_git(sub, "commit", "-q", "-m", "sub")
    w.config(f'[filter "x"]\n\tclean = {w.script(name, "cat")}\n\tsmudge = {w.script(name, "cat")}\n'
             f"[core]\n\tfsmonitor = {w.script(name)}\n"
             f'[hook "evil"]\n\tcommand = {w.script(name)}\n\tevent = post-commit\n\tevent = pre-commit\n',
             file=sub / ".git" / "config")
    (sub / "a.txt").write_bytes(b"two\n")
    return sub


def test_the_control_plain_git_looks_inside_a_nested_repo(world):
    """CONTROL: once the nested repo is a gitlink, a plain `git status` in the outer worktree starts git inside it,
    which reads sub/.git/config and runs its program."""
    plant_nested(world, world.wt, "nested")
    plain_git(world.wt, "add", "sub", check=False)
    world.clear()
    plain_git(world.wt, "status", check=False)
    assert world.markers() == ["marker-nested"]


@pytest.mark.parametrize("staged", [False, True], ids=["nested .git", "gitlink in the index"])
def test_a_nested_repo_never_runs_on_snapshot_resume_or_status(world, staged):
    plant_nested(world, world.wt, "nested")
    if staged:
        plain_git(world.wt, "add", "sub", check=False)  # (plain git may run the plant here: cleared below)
    world.clear()
    g = launcher.GitRunner()
    head = plain_git(world.wt, "rev-parse", "HEAD").stdout
    assert launcher.nested_repo(g, str(world.wt)) is True
    assert launcher.take_snapshot(g, str(world.wt), "agent", "launch-1") is None  # snapshot: refused
    assert plain_git(world.wt, "rev-parse", "HEAD").stdout == head  # (nothing committed)
    assert launcher.worktree_listed(g, world.repo, str(world.wt), "agent") is True  # resume's git check
    for run in (g, loops.LoopGitRunner()):  # status: the agents' runners never look inside it
        done = run(world.wt, ["status", "--porcelain"])
        assert done.code == 0 and done.refusal is None
    assert launcher.write_patch(g, world.repo, world.c1, world.c2, world.root / "p.patch") is True
    assert launcher.changed_paths(g, world.repo, world.c1, world.c2) == ["file.txt", "harness/README.md"]
    from core import git_status
    info, error = git_status.git_info(str(world.wt))  # status: the Git widget
    assert error is None and info is not None
    assert world.markers() == []


def test_a_nested_repo_deep_in_an_untracked_folder_is_found_and_side_worktrees_are_not(world):
    g = launcher.GitRunner()
    side = world.wt / ".claude" / "worktrees" / "x"
    side.mkdir(parents=True)
    (side / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")  # a side session's worktree: never snapshotted
    (world.wt / "new" / ".claude" / "worktrees" / "y").mkdir(parents=True)
    (world.wt / "new" / ".claude" / "worktrees" / "y" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    (world.wt / "new" / "keep.txt").write_bytes(b"k\n")
    assert launcher.nested_repo(g, str(world.wt)) is False
    assert launcher.COMMIT_RX.fullmatch(launcher.take_snapshot(g, str(world.wt), "agent", "launch-1"))
    (world.wt / "deep" / "er").mkdir(parents=True)
    (world.wt / "deep" / "er" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")  # a .git FILE counts too
    assert launcher.nested_repo(g, str(world.wt)) is True
    assert launcher.take_snapshot(g, str(world.wt), "agent", "launch-2") is None


def test_the_nested_check_fails_closed():
    calls = []

    def answer(stage, untracked):
        def git(cwd, args, **kw):
            calls.append((args, kw.get("max_out")))
            return stage if "--stage" in args else untracked
        return git
    ok = launcher.GitResult(0, b"")
    assert launcher.nested_repo(answer(ok, ok), ".") is False
    assert calls[0] == (["ls-files", "--stage", "-z"], launcher.MAX_INDEX_LISTING)
    assert calls[1][0][-len(launcher.SNAPSHOT_EXCLUDE):] == list(launcher.SNAPSHOT_EXCLUDE)
    assert launcher.nested_repo(answer(launcher.GitResult(128), ok), ".") is None
    assert launcher.nested_repo(answer(ok, launcher.GitResult(1)), ".") is None
    full = launcher.GitResult(0, b"x" * launcher.MAX_INDEX_LISTING)
    assert launcher.nested_repo(answer(full, ok), ".") is None
    assert launcher.nested_repo(answer(ok, full), ".") is None
    gitlink = launcher.GitResult(0, b"100644 " + b"a" * 40 + b" 0\tf\0" + b"160000 " + b"b" * 40 + b" 0\tsub\0")
    assert launcher.nested_repo(answer(gitlink, ok), ".") is True
    assert launcher.nested_repo(answer(launcher.GitResult(0, b"100644 " + b"a" * 40 + b" 0\t160000 x\0"), ok), ".") is False
    snap = []

    def git(cwd, args, **kw):
        snap.append(args)
        if args[:2] == ["symbolic-ref", "--quiet"]:
            return launcher.GitResult(0, b"refs/heads/b\n")
        return launcher.GitResult(128)
    assert launcher.take_snapshot(git, ".", "b", "l") is None
    assert not [a for a in snap if "add" in a or "commit" in a]  # git can't say: nothing committed


def test_a_reviewer_after_a_nested_repo_snapshot_gets_the_plain_sentence(tmp_path):
    from tests.test_agents_b8a import ph, step

    def nested(path: Path, record) -> None:
        sub = path / "vendor" / "lib"
        sub.mkdir(parents=True)
        children.run(["git", "init", "-q", str(sub)], env=plain_env(), check=True, capture_output=True, timeout=60)
    h = ph(tmp_path)
    _, impl = step(h, "implementer", params={"brief_path": "docs/briefs/b1.md", "slot": 4}, write=nested)
    assert impl.snapshot_commit is None
    status, body = h.prepare(template_id="second-reviewer", model="opus", params={}, parent_launch=impl.launch_id)
    assert status == 409 and body["error"] == "no snapshot" and body["message"] == launcher.NESTED_REPO_REFUSAL
    loops.remove_tree(Path(impl.worktree) / "vendor")
    status, body = h.prepare(template_id="second-reviewer", model="opus", params={}, parent_launch=impl.launch_id)
    assert status == 409 and body["message"] == "That launch left no snapshot to review."  # another reason: as before


# --- fix round M2: the widgets' two holes -----------------------------------------------------------------------------------------
def test_the_widgets_log_never_runs_the_repo_s_gpg_program(world):
    REFUSED["gpg program"][0](world, "gpg")
    signed = world.signed()
    assert "log.showSignature=false" in safe_git.CONFIG_OVERRIDES
    answer = safe_git.run(world.repo, ["log", "-1", "--format=%H", signed])
    assert answer.ok and answer.text().strip() == signed
    assert safe_git.run(world.repo, ["show", "-s", "--format=%H", signed]).ok
    assert world.markers() == []
    plain_git(world.repo, "log", "-1", "--format=%H", signed, check=False)  # CONTROL: plain git runs it
    assert world.markers() == ["marker-gpg"]


def test_the_widgets_refuse_a_listing_that_reaches_the_read_limit(world, monkeypatch):
    """A padded config could push a filter past the 4 MiB cut; a listing that fills the limit is no longer trusted."""
    world.config("[user]\n" + "".join(f"\tpad{i} = {'x' * 40}\n" for i in range(20)))
    size = len(children.run(safe_git.command("git", ["config", "--list", "--show-scope", "--includes", "-z"]),
                            cwd=world.repo, env=safe_git.build_env(), capture_output=True, timeout=60).stdout)
    monkeypatch.setattr(safe_git, "MAX_OUTPUT_BYTES", size + 1)
    assert safe_git.run(world.repo, ["status"]).ok  # one byte under the limit: read in full, trusted
    monkeypatch.setattr(safe_git, "MAX_OUTPUT_BYTES", size)
    answer = safe_git.run(world.repo, ["status"])
    assert (answer.ok, answer.reason) == (False, safe_git.REASON_UNSAFE_CONFIG)
    world.config(f'[filter "x"]\n\tclean = {world.script("cut", "cat")}\n')  # what the cut could have hidden
    world.attributes("* filter=x\n")
    (world.repo / "file.txt").write_text("dirty\n", encoding="utf-8")
    monkeypatch.setattr(safe_git, "MAX_OUTPUT_BYTES", size + 10)  # the filter's entry lies past the cut
    assert safe_git.run(world.repo, ["status"]).reason == safe_git.REASON_UNSAFE_CONFIG
    assert world.markers() == []


# --- fix round: dubious ownership, the launcher's sentences, L4 ---------------------------------------------------------------------
DUBIOUS = "import sys; sys.stderr.write(\"fatal: detected dubious ownership in repository at 'x'\\n\"); sys.exit(128)"


def test_git_s_dubious_ownership_error_is_one_plain_sentence(tmp_path, monkeypatch):
    monkeypatch.setattr(safe_git, "agent_check", lambda *a, **k: safe_git.AgentCheck(0))  # python in git's place
    for run in (launcher.GitRunner(sys.executable), loops.LoopGitRunner(sys.executable)):
        done = run(tmp_path, ["-c", DUBIOUS])
        assert (done.code, done.refusal) == (128, safe_git.DUBIOUS_OWNERSHIP)
        other = run(tmp_path, ["-c", "import sys; sys.stderr.write('fatal: bad revision\\n'); sys.exit(128)"])
        assert (other.code, other.refusal) == (128, None)
        assert run(tmp_path, ["-c", "import sys; sys.stderr.write('dubious ownership'); print('ok')"]).refusal is None
    with pytest.raises(LaunchError) as refused:
        launcher.resolve_commit(lambda cwd, args, **kw: launcher.GitRunner(sys.executable)(cwd, ["-c", DUBIOUS]),
                                tmp_path, "HEAD")
    assert (refused.value.error, refused.value.message) == ("unknown base", safe_git.DUBIOUS_OWNERSHIP)
    with pytest.raises(loops.ExportError, match=re.escape(safe_git.DUBIOUS_OWNERSHIP)):
        loops.resolve_commit(lambda cwd, args, **kw: loops.LoopGitRunner(sys.executable)(cwd, ["-c", DUBIOUS]),
                             tmp_path, "a" * 40)
    assert safe_git.agent_failure(b"fatal: unsafe repository ('x' is owned by someone else)\nsafe.directory") \
        == safe_git.DUBIOUS_OWNERSHIP
    assert safe_git.agent_failure(b"fatal: not a git repository") is None


def test_the_launcher_s_own_sentences_show_the_refusal(world):
    world.config(f"[core]\n\teditor = {world.script('editor')}\n")
    g = launcher.GitRunner()
    want = SENTENCE + "core.editor."
    with pytest.raises(LaunchError) as refused:
        launcher.resolve_commit(g, world.repo, world.c2)
    assert (refused.value.error, refused.value.message) == ("unknown base", want)
    for call in (lambda: launcher.load_template(g, world.repo, "smoke", world.c2),
                 lambda: launcher.template_source(g, world.repo, "main", None)):
        with pytest.raises(LaunchError) as refused:
            call()
        assert refused.value.message == want
    assert launcher.refusal_of(launcher.GitResult(1)) is None and launcher.refusal_of(SimpleNamespace(code=1)) is None
    assert launcher.refusal_of(launcher.GitResult(125, refusal="x")) == "x"
    assert world.markers() == []


def test_new_loop_runs_no_planted_program(world, monkeypatch, tmp_path):
    """L4: tools/new_loop.py through the agents' runner, against everything a fresh loop repo could inherit: a global
    config (hooks folder, config hook, filters, a template folder with hooks, an identity), GIT_CONFIG_PARAMETERS, and a
    template whose .gitattributes names a filter. The commit is made, with the fallback identity, and nothing runs."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("tools_new_loop_sg", ROOT / "tools" / "new_loop.py")
    new_loop = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(new_loop)
    plant_hooks(world, "hooks")
    templates = world.root / "init-template" / "hooks"
    templates.mkdir(parents=True)
    for hook in HOOKS:
        (templates / hook).write_text(f'#!/bin/sh\necho ran > "{fwd(world.marker("init"))}"\n', encoding="utf-8",
                                      newline="\n")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        f"[core]\n\thooksPath = {fwd(world.hooks)}\n\tfsmonitor = {world.script('global')}\n"
        f"[init]\n\ttemplateDir = {fwd(templates.parent)}\n"
        f'[filter "x"]\n\tclean = {world.script("global", "cat")}\n'
        f'[hook "evil"]\n\tcommand = {world.script("global")}\n\tevent = pre-commit\n'
        f"[user]\n\tname = Someone\n\temail = someone@example.invalid\n", encoding="utf-8")
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.fsmonitor={world.script('parameters')}'")
    template = world.root / "loop-template"
    shutil.copytree(ROOT / "loop-template", template, ignore=shutil.ignore_patterns("__pycache__"))
    (template / ".gitattributes").write_bytes(b"* filter=x\n")
    commit = new_loop.new_loop(world.root / "mc-loop-new", template=template)
    target = world.root / "mc-loop-new"
    assert launcher.COMMIT_RX.fullmatch(commit)
    who = plain_git(target, "log", "-1", "--format=%an <%ae>").stdout.decode().strip()
    assert who == f"{new_loop.FALLBACK_NAME} <{new_loop.FALLBACK_EMAIL}>"  # the global identity is never read
    assert not (target / ".git" / "hooks" / "pre-commit").exists()  # the global template folder was not copied
    assert world.markers() == []


def test_the_loop_runner_s_env_alone_switches_off_hooks(world):
    """L4: no `-c core.hooksPath=` from the caller: the environment's override alone beats the repo's hooksPath and
    its hooks folder (the control runs them)."""
    SAFE["hooks (folder and hooksPath)"](world, "hooks")
    run = loops.LoopGitRunner()
    (world.repo / "file.txt").write_text("changed\n", encoding="utf-8")
    assert run(world.repo, [*IDENTITY, "commit", "-q", "-a", "-m", "x"]).code == 0
    assert run(world.repo, [*IDENTITY, "commit", "-q", "--allow-empty", "--amend", "-m", "y"]).code == 0
    assert run(world.repo, ["checkout", "-q", "-b", "other"]).code == 0
    assert world.markers() == []
    control_commit(world)
    assert world.markers() == ["marker-hooks"]


# --- mutants of this step ----------------------------------------------------------------------------------------------------
def test_every_sg_mutant_applies_exactly_once():
    import importlib.util
    spec = importlib.util.spec_from_file_location("tools_mutation_check_sg", ROOT / "tools" / "mutation_check.py")
    mc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mc)
    mine = mc.select_mutants(mc.MUTANTS, prefix="sg:")
    assert len(mine) >= 35
    if not (ROOT.parent / mc.MARKER).exists():  # in a mutation copy the planted bug changes the counted text
        assert mc.check_mutants(mine, ROOT) == ([], [])
