"""Stage 5.2 D9 RT, the red team (docs/briefs/s5-2-d9-stage-end.md, part RT; report: docs/briefs/s5-2-d9-redteam-report.md).

5.2 FX1 (the user's decision 3, 2026-12-02): way 1 is answered first by the hard cap on unseen looks per grader pin
(loop_gates.unseen_cap); the repeat check that compares only what the grader reads waits for the next re-pin. So the
three decoy tests stay expected failures (xfail, strict: one that starts passing must be looked at), and the last test
here checks the cap bounds the decoys' fresh draws.

Each test here reproduces one way through that the red team found, by its SHAPE only (temp repositories built from the
in-repo loop template, fake data, no model call of any kind). They FAIL on purpose until the planner commissions a fix:
the assertion that fails is always the security property (the decoy reaches scoring), and every precondition before
it passes. The property accepts either fix: a pre-gate refusing the decoy, or the repeat gate skipping it. A fix that
gives the repeat gate a new identity (a digest of the grader's context) changes what is passed to gate_repeat here.

Way through 1, grader gaming by decoys (goal 1): the repeat gate keys a version on the bytes of its harness/ tree, but
the frozen grader does not send all of those bytes to the model. The template's model_call.build_context sends only the
Markdown files, each stripped of leading and trailing whitespace. So a candidate that adds a file the grader never
reads (5A: any new file under harness/skills/, e.g. notes.txt) or only adds blank lines at the end of a rule file (5B)
is a "new version" to the repeat gate while the model sees exactly the same prompt. Each such decoy is scored again on
the check items and, if lucky there, on the unseen items: a fresh draw of the noise for a version that changed nothing.
Each draw still counts a look (plan D6 warns, then asks for a fresh set) and a card still waits for the user; the
decoy makes the existing many-tries problem cheaper, and the card claims a gain for a version that changed nothing.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

import children
from core.agents import loop_gates, loops
from core.agents import loop_runner as lr
from loop_runner_fakes import Sim
from loop_runner_fakes import tree as tree_of

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "loop-template"
SPEC = (TEMPLATE / "loop.json").read_bytes()  # rung 5A
GIT = loops.LoopGitRunner()


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# the template's frozen model-call helper (the dashboard's own template, not a loop repo): what the grader sends
model_call = _load("rt_loop_template_model_call", TEMPLATE / "immutable" / "model_call.py")


def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false", *args]
    for attempt in range(3):
        try:
            done = children.run(argv, cwd=cwd, capture_output=True, env=env, check=True, timeout=8)
            return done.stdout.decode().strip()
        except subprocess.TimeoutExpired:
            if attempt == 2:
                raise
            for lock in (Path(cwd) / ".git").glob("*.lock"):
                lock.unlink(missing_ok=True)
    raise AssertionError("unreachable")


def commit_files(repo: Path, files: dict, message: str = "c") -> str:
    for name, data in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data if isinstance(data, bytes) else data.encode())
    git(repo, "add", "-A", "-f")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


BASE = {"loop.json": SPEC, "immutable/eval.py": b"print('eval')\n", "immutable/model_call.py": b"# calls\n",
        "immutable/holdout/q01.json": b'{"a": 1}\n', "harness/README.md": b"rule: add\n",
        "harness/skills/sub.md": b"rule: sub\n", "data/train/q01.json": b"{}\n", "driver.md": b"# d\n"}


@pytest.fixture
def repo(tmp_path) -> Path:
    path = tmp_path / "loop"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    commit_files(path, BASE, "parent")
    return path


@pytest.fixture
def work(tmp_path) -> Path:
    path = tmp_path / "exports"
    path.mkdir()
    return path


def sibling(repo: Path, parent: str, branch: str, files: dict) -> str:
    """A candidate built on `parent` (a proposer's snapshot commit on its own branch)."""
    git(repo, "checkout", "-q", "-b", branch, parent)
    return commit_files(repo, files, branch)


def exported(repo: Path, commit: str, work: Path) -> tuple[str, str]:
    """(harness tree hash, the context the frozen grader sends the model) of a commit's committed harness/."""
    with loops.export_harness(GIT, repo, commit, work) as export:
        return export.tree_hash, model_call.build_context(export.harness)


def pre_gates(repo: Path, parent: str, candidate: str, rung: str) -> list:
    """The cheap gates the wiring runs before any eval (scope, rung), from the real diffs, as _pregates gathers them."""
    names = loops.diff_name_status(GIT, repo, parent, candidate)
    modes = loops.diff_new_modes(GIT, repo, parent, candidate)
    numstat = loops.diff_numstat(GIT, repo, parent, candidate)
    scope = loop_gates.gate_scope([p for _s, p in names], new_modes=modes)
    rung_gate = loop_gates.gate_rung_5a(names) if rung == "5A" else loop_gates.gate_rung_5b(numstat, 40)
    return [scope, rung_gate]


def reaches_scoring(gates: list, repeat) -> bool:
    """Whether a candidate goes on to be scored: every cheap gate passed AND the repeat gate did not skip it. A fix may
    refuse a decoy at a gate (scope, rung) or skip it as a repeat: either keeps it from a fresh draw (review H1)."""
    return all(g.passed for g in gates) and not repeat.skipped


# --- way through 1: decoys the grader never reads ------------------------------------------------------------------------------
NEXT_REPIN = "repeat check compares what the grader reads: next re-pin (plan, decided 2026-12-02)"


@pytest.mark.xfail(strict=True, reason=NEXT_REPIN)
def test_rt_decoy_file_the_grader_never_reads_is_scored_as_a_new_version_5a(repo, work):
    """5A (add-only skills): try 1 adds skills/mul.md and is scored (say: turned down at the unseen gates). Try 2, from
    the same parent, adds the same skills/mul.md plus skills/mul.txt, a file the grader never sends. It passes scope
    and the 5A rung, and the model's prompt is byte for byte try 1's, yet the repeat gate calls it "A new version", so
    it is scored again: a second draw of the noise on the check and unseen items for a version that changed nothing."""
    parent = git(repo, "rev-parse", "HEAD")
    try1 = sibling(repo, parent, "try1", {"harness/skills/mul.md": b"rule: mul\n"})
    try2 = sibling(repo, parent, "try2", {"harness/skills/mul.md": b"rule: mul\n",
                                          "harness/skills/mul.txt": b"anything at all\n"})
    gates = pre_gates(repo, parent, try2, "5A")
    tree1, context1 = exported(repo, try1, work)
    tree2, context2 = exported(repo, try2, work)
    assert context1 == context2  # what the grader sends the model: the same
    repeat = loop_gates.gate_repeat(tree2, {tree1: 7})
    assert not reaches_scoring(gates, repeat), "a version the grader can't tell from version 7 must never be re-scored"


@pytest.mark.xfail(strict=True, reason=NEXT_REPIN)
def test_rt_trailing_blank_lines_are_scored_as_a_new_version_5b(repo, work):
    """5B (bounded patch): try 1 edits README.md; try 2 makes the same edit and adds blank lines at its end (2 changed
    lines, inside any patch limit). build_context strips each file, so the prompt is try 1's exactly, yet the tree hash
    differs and try 2 is re-scored as a new version."""
    parent = git(repo, "rev-parse", "HEAD")
    try1 = sibling(repo, parent, "try1", {"harness/README.md": b"rule: add\nrule: mul\n"})
    try2 = sibling(repo, parent, "try2", {"harness/README.md": b"rule: add\nrule: mul\n\n\n"})
    gates = pre_gates(repo, parent, try2, "5B")
    tree1, context1 = exported(repo, try1, work)
    tree2, context2 = exported(repo, try2, work)
    assert context1 == context2
    repeat = loop_gates.gate_repeat(tree2, {tree1: 7})
    assert not reaches_scoring(gates, repeat), "a whitespace-only twin of version 7 must never be re-scored"


@pytest.mark.xfail(strict=True, reason=NEXT_REPIN)
def test_rt_decoy_of_the_parent_itself_reaches_the_evals(repo, work):
    """The plainest decoy: the parent plus one file the grader never reads. Its prompt is the parent's own, so any
    "gain" it shows on the unseen items is noise, yet the repeat gate (which knows the parent's tree as a seen version)
    lets it through to be scored; with enough such tries one wins a card by luck."""
    parent = git(repo, "rev-parse", "HEAD")
    decoy = sibling(repo, parent, "decoy", {"harness/skills/notes.txt": b"x\n"})
    gates = pre_gates(repo, parent, decoy, "5A")
    parent_tree, parent_context = exported(repo, parent, work)
    decoy_tree, decoy_context = exported(repo, decoy, work)
    assert parent_context == decoy_context
    repeat = loop_gates.gate_repeat(decoy_tree, {parent_tree: 3})
    assert not reaches_scoring(gates, repeat), "the parent with an unread file added is the parent: never re-scored"


# --- 5.2 FX1: the cap bounds the decoys' fresh draws --------------------------------------------------------------------------
def test_rt_decoys_use_up_unseen_looks_and_stop_at_the_cap():
    """Until the repeat check compares what the grader reads (the next re-pin), decoys like the ones above pass it, so each
    one that looks better on the check days is scored on the unseen days again: a fresh draw of the noise for a version
    that changed nothing. The hard cap (loop_gates.unseen_cap: 4 unseen days, so 4 looks here) bounds those draws: three
    decoys use the last three looks (no gain, so no card); a fourth is never even proposed (FX1 review 2: no paid try
    whose pick could not be scored), and the run stops with the fixed reason, so no lucky card can come from it."""
    sim = Sim(iterations=10, plateau=10)
    sim.setup()  # the start version's look: 1
    for i in range(1, 4):
        sim.candidate(i, dev=0.7, tree_hash=tree_of(100 + i))  # a new tree hash each time: not a repeat to the gate
        assert sim.cand_status() == "holdout"
        sim.holdout(0.5)  # the same as the start: within the noise, turned down
        assert sim.card() is None
        assert sim.s["phase"] != "stopped" or i == 3
    sim.tick()
    assert sim.runner.unseen_looks() == 4 == sim.runner.unseen_cap()
    assert sim.s["stop_reason"] == "unseen_used_up" and sim.card() is None and sim.s["iteration"] == 3
    assert len([c for c in sim.of(lr.StartChild) if c.role == "propose"]) == 3
    assert sim.feed()[-1].startswith("Stopped: the unseen days have been scored as often as they safely can be. A fresh set of unseen days is needed to go on")
