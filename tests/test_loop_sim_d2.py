"""Stage 5.2 D2: typed self-improvement memory (SIM) on the leak line (docs/briefs/s5-2-d2-typed-sim.md, plan §5, §11).

What is pinned here:
- the try kind, two sides: the writer's CLAIMED kind (a fixed word on its last line; free text refused) and the kind
  DERIVED from fixture diffs (each kind, and a mismatch: "other" claimed for a delete);
- target slices come from PRACTICE results only; "within the noise on the check items" (check_label);
- the new skip rule (twice within noise on the check items: skipped with its reason; once: not; other slices: not;
  practice-only noise: not), and the exact-repeat rule unchanged;
- the writer's frame (tried.json): its exact shape and bounds, and the leak rule per field (a field decided at or after
  the try's unseen look says only "not kept", one case per field, and one with the look arriving out of order); the
  unseen gain is stored in the lineage and never in the frame;
- the lineage's new fields (kinds and counts only), a refold and a restart give the same SIM, files written before D2
  still fold; transfer across tasks is "unproven" until a second task gains;
- privacy canaries at off, semi and full: content-like slice names and paths are never stored in the lineage, the events
  or any answer.
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest

from core.agents import lineage, loop_gates as G, loop_runner as lr, loop_wiring as W, loops
from loop_runner_fakes import ITEMS, PIN, Sim, commit, eval_file, roundtrip, sha, tree
from loop_wiring_harness import LH, git, result

pytestmark = pytest.mark.timeout(240)

KINDS = G.TRY_KINDS


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


# --- the claimed kind: enums only ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind", KINDS)
def test_each_claimed_kind_is_read_from_the_last_line(kind):
    assert G.claimed_kind(f"I changed the rules.\n\n{kind}\n") == kind
    assert G.claimed_kind(f"  `{kind.upper()}`  ") == kind


@pytest.mark.parametrize("text", [
    "I added a rule about Mondays", "add_rule because it helps", "add rule", "kind: add_rule", "add_rule\nthanks",
    "", "   \n  ", "delete", "add_rules", "not_given", None, 3, ["add_rule"]])
def test_free_text_or_anything_off_the_list_is_not_given(text):
    assert G.claimed_kind(text) == G.NOT_GIVEN


def test_only_the_tail_of_a_long_message_is_read():
    assert G.claimed_kind("x" * 100_000 + "\nreorder") == "reorder"


def test_the_wiring_reads_the_claim_from_the_cli_result_only():
    raw = json.dumps(result(result="Done.\nchange_rule")).encode()
    assert W.claimed_of(raw) == "change_rule"
    assert W.claimed_of(b"noise\n" + raw) == "change_rule"  # the last line holds the result
    assert W.claimed_of(json.dumps(result(result="change_rule, I think")).encode()) == G.NOT_GIVEN
    assert W.claimed_of(json.dumps({"type": "assistant", "result": "add_rule"}).encode()) == G.NOT_GIVEN
    assert W.claimed_of(b"\xff\xfe") == W.claimed_of(b"") == G.NOT_GIVEN


# --- the derived kind, from fixture diffs ----------------------------------------------------------------------------------
def diff_of(*files: tuple[str, list[str], list[str]]) -> str:
    """A `git diff -U0` text: per (path, removed lines, added lines) one hunk."""
    out = []
    for path, removed, added in files:
        out += [f"diff --git a/{path} b/{path}", f"--- a/{path}", f"+++ b/{path}",
                f"@@ -1,{len(removed)} +1,{len(added)} @@", *(f"-{x}" for x in removed), *(f"+{x}" for x in added)]
    return "\n".join(out) + "\n"


R = "harness/rules.md"
CASES = {
    "add_rule": ((("M", R),), diff_of((R, [], ["- Answer with the number only."]))),
    "change_rule": ((("M", R),), diff_of((R, ["- Be brief."], ["- Be very brief."]))),
    "delete_rule": ((("M", R),), diff_of((R, ["- Be brief.", "## Old section"], []))),
    "reorder": ((("M", R),), diff_of((R, ["- a", "- b"], ["- b", "- a"]))),
    "add_skill": ((("A", "harness/skills/dates.md"),), diff_of(("harness/skills/dates.md", [], ["rule: dates"]))),
    "change_skill": ((("M", "harness/skills/dates.md"),),
                     diff_of(("harness/skills/dates.md", ["rule: a"], ["rule: b"]))),
    "other": ((("M", R), ("A", "harness/skills/x.md")),
              diff_of((R, [], ["- new"]), ("harness/skills/x.md", [], ["rule: x"]))),
}


@pytest.mark.parametrize("kind", KINDS)
def test_each_kind_is_derived_from_its_diff(kind):
    names, text = CASES[kind]
    shape = G.edit_shape(names, [(1, 1, p) for _s, p in names], text, True)
    assert set(shape) == set(G.SHAPE_KEYS) and all(type(v) is int and v >= 0 for v in shape.values())
    assert G.derive_kind(shape) == kind


def test_the_shape_counts_rule_lines_sections_and_moves():
    text = diff_of((R, ["- old", "## A", "", "- keep"], ["- new", "## B", "## C", "- keep"]))
    shape = G.edit_shape([("M", R)], [(4, 3, R)], text, True)
    assert (shape["rule_added"], shape["rule_removed"]) == (4, 3)  # blank lines don't count
    assert (shape["sections_added"], shape["sections_removed"], shape["moved"]) == (2, 1, 1)
    # a removed line that starts with "--" and an added one with "++" are content, not headers
    tricky = diff_of((R, ["-- dash"], ["++ plus"]))
    assert G.edit_shape([("M", R)], [], tricky, True)["rule_added"] == 1
    assert G.derive_kind(G.edit_shape([("M", R)], [], tricky, True)) == "change_rule"
    # a rule line with a form feed, a vertical tab or U+2028 in it is one line, not a forged header (review finding 1)
    forged = diff_of((R, [], ["- a\x0c+++ b/harness/skills/x.md", "- b\x0b@@ -1 +1,5 @@", "- c --- a/q"]))
    shape = G.edit_shape([("M", R)], [], forged, True)
    assert (shape["rule_added"], shape["rule_removed"], G.derive_kind(shape)) == (3, 0, "add_rule")


def test_other_for_a_binary_file_a_cut_diff_or_no_real_change():
    names, text = CASES["add_rule"]
    assert G.derive_kind(G.edit_shape(names, [(None, None, R)], text, True)) == "other"
    assert G.derive_kind(G.edit_shape(names, [(1, 0, R)], text, False)) == "other"  # cut: not guessed
    assert G.derive_kind(G.edit_shape([("M", R)], [], diff_of((R, [""], ["  "])), True)) == "other"
    assert G.derive_kind(G.edit_shape([], [], "", True)) == "other"
    assert G.derive_kind(None) is None and G.derive_kind({"rule_added": 1}) is None
    # a deleted skill file changes the library: change_skill; a deleted rule file: delete_rule
    gone = G.edit_shape([("D", "harness/skills/x.md")], [], diff_of(("harness/skills/x.md", ["rule: x"], [])), True)
    assert G.derive_kind(gone) == "change_skill"
    deleted = "diff --git a/harness/r.md b/harness/r.md\n--- a/harness/r.md\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-a\n-b\n"
    assert G.derive_kind(G.edit_shape([("D", "harness/r.md")], [], deleted, True)) == "delete_rule"
    # a new rule file (outside skills/) is rule lines, not a skill; a new skill beside a changed one: change_skill
    new_rule = G.edit_shape([("A", "harness/extra.md")], [], diff_of(("harness/extra.md", [], ["- x"])), True)
    assert (new_rule["skills_added"], G.derive_kind(new_rule)) == (0, "add_rule")
    both = G.edit_shape([("A", "harness/skills/n.md"), ("M", "harness/skills/o.md")], [],
                        diff_of(("harness/skills/n.md", [], ["rule: n"]), ("harness/skills/o.md", ["a"], ["b"])), True)
    assert G.derive_kind(both) == "change_skill"


def test_the_shape_never_holds_a_path_or_line_text():
    names = [("A", "harness/skills/jane-doe-dentist.md"), ("M", "harness/rules.md")]
    text = diff_of(("harness/rules.md", [], ["- Jane Doe's dentist is on Tuesday"]))
    dumped = json.dumps(G.edit_shape(names, [], text, True))
    assert "jane" not in dumped.lower() and "dentist" not in dumped and "harness" not in dumped


def test_the_wiring_counts_a_real_git_diff(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "diff.noprefix", "true")  # the repo's own config can't change the prefixes read
    (repo / "harness").mkdir()
    (repo / "harness" / "rules.md").write_text("# Rules\n- a\n- b\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "1")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "harness" / "rules.md").write_text("# Rules\n- b\n", encoding="utf-8")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", "2")
    head = git(repo, "rev-parse", "HEAD")
    runner = loops.LoopGitRunner()
    names = loops.diff_name_status(runner, repo, base, head)
    numstat = loops.diff_numstat(runner, repo, base, head)
    shape = W.edit_shape_of(runner, repo, base, head, names, numstat)
    assert shape["rule_removed"] == 1 and shape["rule_added"] == 0 and G.derive_kind(shape) == "delete_rule"
    assert W.edit_shape_of(runner, repo, "HEAD", head, names, numstat) is None  # commits only
    # a non-ASCII file name (git quotes it unless told not to) and a line holding a form feed and U+2028: the writer's
    # line content can't move the parser onto another file or forge a header
    (repo / "harness" / "café.md").write_text("- é\x0c+++ b/harness/skills/x.md @@ -1 +1 @@\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "3")
    third = git(repo, "rev-parse", "HEAD")
    names = loops.diff_name_status(runner, repo, head, third)
    shape = W.edit_shape_of(runner, repo, head, third, names, loops.diff_numstat(runner, repo, head, third))
    assert (shape["rule_added"], shape["rule_removed"], shape["skills_added"]) == (1, 0, 0)
    assert G.derive_kind(shape) == "add_rule"


def git_commit_all(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def shape_between(repo: Path, base: str, head: str) -> dict:
    runner = loops.LoopGitRunner()
    return W.edit_shape_of(runner, repo, base, head, loops.diff_name_status(runner, repo, base, head),
                           loops.diff_numstat(runner, repo, base, head))


def test_a_rule_file_moved_into_skills_and_a_coloured_repo_count_right(tmp_path):
    """D2 review 2: renames are a delete and an add (a rule file moved unchanged into skills/ is not add_skill: its rule
    lines went), and a repo that asks for colour everywhere still gives plain counts."""
    repo = tmp_path / "r"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "color.ui", "always")
    git(repo, "config", "color.diff", "always")
    git(repo, "config", "diff.renames", "true")
    (repo / "harness").mkdir()
    (repo / "harness" / "rules.md").write_text("# Rules\n- a\n- b\n", encoding="utf-8")
    base = git_commit_all(repo, "1")
    (repo / "harness" / "skills").mkdir()
    (repo / "harness" / "rules.md").rename(repo / "harness" / "skills" / "rules.md")
    moved = git_commit_all(repo, "2")
    shape = shape_between(repo, base, moved)
    assert (shape["rule_removed"], shape["files_removed"], shape["skills_added"]) == (3, 1, 1)
    assert G.derive_kind(shape) == "other"
    (repo / "harness" / "rules2.md").write_text("- c\n", encoding="utf-8")
    added = git_commit_all(repo, "3")
    shape = shape_between(repo, moved, added)
    assert (shape["rule_added"], G.derive_kind(shape)) == (1, "add_rule")


# --- target slices: practice only --------------------------------------------------------------------------------------
def test_target_slices_are_the_largest_practice_gains_at_most_three():
    parent = {"a": 0.5, "b": 0.5, "c": 0.5, "d": 0.5, "e": 0.5}
    mine = {"a": 0.9, "b": 0.6, "c": 0.7, "d": 0.8, "e": 0.4, "new": 1.0}  # "new" is not the parent's
    assert G.target_slices(mine, parent, "max") == ["a", "c", "d"]
    assert G.target_slices(mine, parent, "min") == ["e"]
    assert G.target_slices({"a": 0.5}, {"a": 0.5}, "max") == []  # a tie is no gain
    assert G.target_slices(mine, None, "max") == G.target_slices({}, parent, "max") == []
    assert G.target_slices({"a": 0.6, "b": 0.6}, {"a": 0.5, "b": 0.5}, "max") == ["a", "b"]
    with pytest.raises(loops.LoopError):
        G.target_slices(mine, parent, "up")


def test_the_check_label_uses_the_check_reruns_spread():
    reruns = [0.50, 0.52, 0.48]  # sd 0.02
    bar_k = 2 * 0.02 * (1 + 1 / 3) ** 0.5  # against a start version (K runs): about 0.046
    assert G.check_label(0.5 + bar_k + 0.001, 0.5, 3, reruns, margin=0.01, direction="max") == "better"
    assert G.check_label(0.5 + bar_k - 0.001, 0.5, 3, reruns, margin=0.01, direction="max") == "within_noise"
    assert G.check_label(0.5 + bar_k + 0.001, 0.5, 1, reruns, margin=0.01, direction="max") == "within_noise"  # 1 run
    assert G.check_label(0.40, 0.5, 3, reruns, margin=0.01, direction="max") == "worse"
    assert G.check_label(0.40, 0.5, 3, reruns, margin=0.01, direction="min") == "better"
    assert G.check_label(0.5, 0.5, 3, reruns, margin=0.2, direction="max") == "within_noise"
    assert G.check_label(0.62, 0.5, 3, [0.5, 0.5], margin=0.1, direction="max") == "better"  # the margin's floor
    assert G.check_label(0.55, 0.5, 3, [0.5, 0.5], margin=0.1, direction="max") == "within_noise"  # no spread: margin
    assert G.check_label(0.9, 0.5, 3, [0.5], margin=0.01, direction="max") is None
    assert G.check_label(float("nan"), 0.5, 3, reruns, margin=0.01, direction="max") is None


# --- the skip rule (pure) -----------------------------------------------------------------------------------------------
def skip(derived, targets, history):
    return G.gate_repeat_kind(derived, targets, history, check_words="check days")


def test_twice_within_noise_on_the_check_items_is_skipped_with_its_reason():
    hist = [("delete_rule", ["mondays"], "within_noise"), ("delete_rule", ["mondays"], "within_noise")]
    got = skip("delete_rule", ["mondays"], hist)
    assert not got.passed and got.skipped and got.gate == "repeat_kind" and got.numbers == {"earlier": 2}
    # (the words name neither the derived kind nor a slice: the outcome reaches the writer's frame)
    assert got.reason == "Skipped: too like 2 earlier tries that made no clear difference on the check days"
    assert lr.reason_code(got) == "repeat_kind"


@pytest.mark.parametrize("history, targets, derived", [
    pytest.param([("delete_rule", ["mondays"], "within_noise")], ["mondays"], "delete_rule", id="once"),
    pytest.param([("delete_rule", ["fridays"], "within_noise")] * 2, ["mondays"], "delete_rule", id="other-slices"),
    pytest.param([("delete_rule", ["mondays", "fridays"], "within_noise")] * 2, ["mondays"], "delete_rule",
                 id="more-slices"),
    pytest.param([("add_rule", ["mondays"], "within_noise")] * 2, ["mondays"], "delete_rule", id="other-kind"),
    # practice-only noise: within the noise on practice, but the check items said better, worse or nothing yet
    pytest.param([("delete_rule", ["mondays"], "better"), ("delete_rule", ["mondays"], "worse"),
                  ("delete_rule", ["mondays"], None)], ["mondays"], "delete_rule", id="practice-only-noise"),
    pytest.param([("delete_rule", [], "within_noise")] * 3, [], "delete_rule", id="no-slices"),
    pytest.param([(None, ["mondays"], "within_noise")] * 3, ["mondays"], None, id="no-derived-kind"),
])
def test_the_skip_rule_does_not_fire(history, targets, derived):
    got = skip(derived, targets, history)
    assert got.passed and not got.skipped


# --- the runner -------------------------------------------------------------------------------------------------------
def slice_file(split, score, slices, runs=1, **kw):
    base = eval_file(split, score, runs=runs, **kw)
    return dataclasses.replace(base, runs=tuple(dataclasses.replace(r, slices=dict(slices)) for r in base.runs))


def shape_of(kind):
    names, text = CASES[kind]
    return G.edit_shape(names, [(1, 1, p) for _s, p in names], text, True)


def started(train_slices=None, dev=0.5, dev_runs=None) -> Sim:
    sim = Sim(loop=None)
    sim.tick()
    sim.end_eval(slice_file("train", 0.5, train_slices or {"mondays": 0.4, "fridays": 0.4}, artifact="failures/t.json"))
    sim.end_eval(eval_file("dev", dev_runs or [[0.50] * 6, [0.52] * 6, [0.48] * 6], runs=lr.K_RERUNS))
    sim.end_eval(eval_file("holdout", 0.5))
    return sim


def candidate(sim, i, *, claimed="change_rule", kind="change_rule", train_slices=None, dev=0.51, dev_slices=None):
    """Propose (with a claimed kind), gate (with the edit's counts) and score on practice and check items."""
    work = sim.work
    sim.launch()
    sim.send(lr.ProposerEnded(work["key"], True, commit(i), 0.3, claimed))
    sim.gates(tree(i), shape=shape_of(kind))
    if sim.cand_status() != "eval_train":
        return
    sim.end_eval(slice_file("train", 0.6, train_slices or {"mondays": 0.8, "fridays": 0.4}))
    if sim.cand_status() != "eval_dev":
        return
    sim.end_eval(slice_file("dev", dev, dev_slices or {"tuesdays": 0.9}))


def version(sim, number):
    return sim.s["versions"][str(number)]


def test_both_kinds_are_recorded_and_other_for_a_delete_is_a_mismatch():
    sim = started()
    candidate(sim, 1, claimed="other", kind="delete_rule")
    v = version(sim, 6)
    assert (v["sim"]["claimed"], v["sim"]["derived"], v["sim"]["mismatch"]) == ("other", "delete_rule", True)
    assert v["sim"]["shape"]["rule_removed"] == 2
    sim2 = started()
    candidate(sim2, 1, claimed="delete_rule", kind="delete_rule")
    assert version(sim2, 6)["sim"]["mismatch"] is False
    sim3 = started()
    candidate(sim3, 1, claimed="I removed the second rule", kind="delete_rule")  # free text: refused
    assert (version(sim3, 6)["sim"]["claimed"], version(sim3, 6)["sim"]["mismatch"]) == (G.NOT_GIVEN, False)


def test_no_edit_counts_means_no_derived_kind_and_no_skip():
    sim = started()
    sim.end_proposer(1)
    sim.gates(tree(1))  # PreGateFacts without a shape (a caller that gathered none)
    v = version(sim, 6)
    assert v["sim"]["derived"] is None and v["sim"]["mismatch"] is None and v["sim"]["claimed"] == G.NOT_GIVEN
    for bad in ({"rule_added": 1}, {**dict.fromkeys(G.SHAPE_KEYS, 0), "rule_added": -1},
                {**dict.fromkeys(G.SHAPE_KEYS, 0), "rule_added": True}):
        other = started()
        other.end_proposer(1)
        with pytest.raises(lr.RunnerError):
            other.gates(tree(1), shape=bad)


def test_target_slices_come_from_practice_only_and_the_check_label_from_the_check_items():
    sim = started(train_slices={"mondays": 0.4, "fridays": 0.4, "sundays": 0.9})
    candidate(sim, 1, train_slices={"mondays": 0.8, "fridays": 0.5, "sundays": 0.1},
              dev_slices={"sundays": 1.0, "fridays": 0.0})  # the check slices change nothing
    v = version(sim, 6)
    assert v["sim"]["targets"] == ["fridays", "mondays"]
    assert v["sim"]["practice_slices"] == {"fridays": 0.5, "mondays": 0.8, "sundays": 0.1}
    assert v["sim"]["check_label"] == "within_noise" and v["sim"]["check_runs"] == 1
    start = version(sim, 5)
    assert start["sim"]["check_runs"] == lr.K_RERUNS and start["sim"]["targets"] is None


def drive_skip(dev_values):
    """Iterations of best_of 1: each candidate a delete on the same practice slice, scored `dev_values` on check."""
    sim = started()
    for i, dev in enumerate(dev_values, start=1):
        if sim.s["phase"] == "stopped":
            break
        candidate(sim, i, kind="delete_rule", claimed="delete_rule", dev=dev)
        if sim.work is not None and sim.work["split"] == "holdout":
            sim.holdout(0.5)  # a check winner: scored on the unseen items (within the noise: turned down)
    return sim


def test_the_third_same_kind_try_on_the_same_slices_is_skipped():
    sim = drive_skip([0.505, 0.495, 0.5])  # each within the noise of the start's check score
    v6, v7, v8 = (version(sim, n) for n in (6, 7, 8))
    assert v6["sim"]["check_label"] == v7["sim"]["check_label"] == "within_noise"
    assert v8["status"] == "turned_down" and v8["gate"]["gate"] == "repeat_kind" and v8["scores"]["dev"] is None
    assert v8["gate"]["code"] == "repeat_kind" and v8["gate"]["numbers"] == {"earlier": 2}
    log = sim.s["iterations_log"]
    assert [x["outcome"] for x in log][-1] == "skipped"
    assert sim.s["turndowns"] == 3  # two turned down on check, then the kind skip: it counts toward the plateau
    assert sum(1 for c in sim.out if isinstance(c, lr.StartChild) and c.split == "dev" and c.version == 8) == 0
    events = [e.fields for e in sim.events("harness.rejected") if e.fields["version"] == 8]
    assert events == [{"run_id": "run1", "by": "gate", "gate": "repeat_kind", "reason": "repeat_kind", "version": 8}]
    assert any(t.startswith("Version 8 skipped: too like 2 earlier tries that made no clear difference on the ")
               for t in sim.feed())


def test_kind_skips_stop_the_run_at_the_plateau():
    sim = started()
    sim.runner.s["run"]["plateau"] = 3
    for i, dev in enumerate([0.505, 0.495, 0.5, 0.5], start=1):
        if sim.s["phase"] == "stopped":
            break
        candidate(sim, i, kind="delete_rule", claimed="delete_rule", dev=dev)
        if sim.work is not None and sim.work["split"] == "holdout":
            sim.holdout(0.5)
        sim.tick()
    assert sim.s["phase"] == "stopped" and sim.s["stop_reason"] == "plateau" and "9" not in sim.s["versions"]


def test_one_within_noise_try_is_not_enough_and_a_better_one_does_not_count():
    sim = drive_skip([0.505, 0.60, 0.5])  # the second one was better beyond the noise on check
    assert version(sim, 7)["sim"]["check_label"] == "better"
    assert version(sim, 8)["gate"] is None or version(sim, 8)["gate"]["gate"] != "repeat_kind"
    assert version(sim, 8)["scores"]["dev"] is not None


def test_the_exact_repeat_rule_is_unchanged():
    sim = started()
    candidate(sim, 1, dev=0.4)  # not better on check: turned down, next try
    sim.end_proposer(2)
    before = sim.s["turndowns"]
    sim.gates(tree(1), shape=shape_of("change_rule"))  # the same harness tree as version 6
    assert sim.s["turndowns"] == before  # an exact repeat still doesn't count toward the plateau (5.1)
    assert sim.s["iterations_log"][-1]["outcome"] == "skipped" and "7" not in sim.s["versions"]
    assert not [e for e in sim.events("harness.rejected") if e.fields.get("gate") == "repeat_kind"]
    assert any("same as version 6: skipped" in t for t in sim.feed())


def test_the_unseen_look_is_stamped_after_every_field_and_a_restart_keeps_the_sim():
    sim = drive_skip([0.6])
    v = version(sim, 6)
    at = v["sim"]["at"]
    assert at["claimed"] < at["derived"] < at["train"] < at["dev"] < at["look"] <= sim.s["sim_clock"]
    again = roundtrip(sim.runner)
    assert again.s["versions"] == sim.s["versions"] and again.s["sim_clock"] == sim.s["sim_clock"]


def test_a_record_saved_before_d2_loads_with_no_sim():
    sim = drive_skip([0.505])
    rec = json.loads(json.dumps(sim.runner.record()))
    for v in rec["versions"].values():
        del v["sim"]
    for c in rec["candidates"]:
        c.pop("claimed", None)
    del rec["sim_clock"]
    loaded = lr.LoopRunner.load(rec)
    assert all(v["sim"] is None for v in loaded.s["versions"].values()) and loaded.s["sim_clock"] == 0
    bad = json.loads(json.dumps(sim.runner.record()))
    bad["versions"]["6"]["sim"]["at"]["dev"] = bad["sim_clock"] + 1
    with pytest.raises(lr.RunnerError):
        lr.LoopRunner.load(bad)
    for value in (-1, 10 ** 9 + 1):  # an edit count out of range
        bad = json.loads(json.dumps(sim.runner.record()))
        assert bad["versions"]["6"]["sim"]["shape"] is not None
        bad["versions"]["6"]["sim"]["shape"]["rule_removed"] = value
        with pytest.raises(lr.RunnerError):
            lr.LoopRunner.load(bad)
    bad = json.loads(json.dumps(sim.runner.record()))
    bad["versions"]["6"]["sim"]["claimed"] = "I deleted the rule"
    with pytest.raises(lr.RunnerError):
        lr.LoopRunner.load(bad)


# --- the writer's frame ----------------------------------------------------------------------------------------------------
UNSEEN = {"holdout": 0.8765, "improvement": 0.1357, "bar": 0.0246, "item": 0.9135}


def frame_version(number, *, stamps, look=None, status="turned_down", gate="check_score"):
    v = lr._new_version(number, f"{number}" * 40, "a" * 64, 1, 1, status)
    v["scores"].update({"train": 0.111, "dev": 0.222})
    v["gate"] = {"gate": gate, "passed": False, "reason": "Not better than version 1 on the check days", "code": gate}
    v["sim"].update(claimed="delete_rule", derived="delete_rule", mismatch=False, targets=["mondays"],
                    check_label="within_noise", shape=dict.fromkeys(G.SHAPE_KEYS, 0))
    v["sim"]["at"].update(stamps)
    v["sim"]["at"]["look"] = look
    if look is not None:  # what the unseen look leaves behind: none of it may reach the frame
        v["scores"]["holdout"] = UNSEEN["holdout"]
        v["holdout_items"] = {"b" * 64: UNSEEN["item"]}
        v["judgement"] = {"improvement": UNSEEN["improvement"], "bar": UNSEEN["bar"], "label": "better", "against": 1}
    return v


def frame_of(*siblings):
    start = lr._new_version(1, "1" * 40, "f" * 64, None, 0, "start")
    start["scores"].update({"train": 0.333, "dev": 0.444, "holdout": 0.7771})
    versions = {"1": start, **{str(v["number"]): v for v in siblings}}
    data = W.tried_doc(versions, 1, lambda a, b: ("+x\n", False))
    return data.decode("utf-8"), json.loads(data)


STAMPS = {"claimed": 1, "derived": 2, "train": 3, "dev": 4}


def test_the_frame_has_exactly_the_typed_summary():
    text, doc = frame_of(frame_version(2, stamps=STAMPS))
    assert doc == {"format": lineage.SIM_FORMAT, "parent": 1, "tried": [{
        "try": 1, "kind": "delete_rule", "target_slices": ["mondays"], "harness_diff": "+x\n",
        "practice": {"version": 0.111, "parent": 0.333}, "check": {"version": 0.222, "parent": 0.444},
        "outcome": "Not better than version 1 on the check days"}]}
    assert lineage.SIM_FORMAT == 1
    # the dashboard's own fields stay out: derived kind, mismatch, check label, edit counts
    for word in ("derived", "mismatch", "within_noise", "check_label", "shape", "rule_removed"):
        assert word not in text


def test_before_the_look_every_field_shows_and_the_outcome_alone_is_not_kept():
    text, doc = frame_of(frame_version(2, stamps=STAMPS, look=5, status="rejected"))
    entry = doc["tried"][0]
    assert entry["kind"] == "delete_rule" and entry["target_slices"] == ["mondays"]
    assert entry["practice"] == {"version": 0.111, "parent": 0.333} and entry["outcome"] == W.NOT_KEPT
    for value in UNSEEN.values():  # the unseen gain is never in the frame, in any rendering
        assert f"{value:.3f}" not in text and repr(value) not in text and f"{value:.3f}"[1:] not in text
    assert "better" not in text and "0.777" not in text


@pytest.mark.parametrize("field", sorted(W.FRAME_STAMPS))
def test_a_field_decided_at_or_after_the_look_is_not_kept(field):
    for late in (5, 6):  # at the look, after it
        stamps = dict(STAMPS)
        stamps[W.FRAME_STAMPS[field]] = late
        _text, doc = frame_of(frame_version(2, stamps=stamps, look=5))
        entry = doc["tried"][0]
        assert entry[field] == W.NOT_KEPT, (field, late)
        assert all(entry[f] != W.NOT_KEPT for f in W.FRAME_STAMPS if W.FRAME_STAMPS[f] != W.FRAME_STAMPS[field])


def test_a_look_arriving_out_of_order_hides_what_came_after_it():
    """The unseen look stamped before the check score was recorded (a late end, a replay): the check numbers are
    decided after the look, so they are not kept; a field with no stamp at all beside a look is not kept either."""
    _t, doc = frame_of(frame_version(2, stamps={"claimed": 1, "derived": 2, "train": 3, "dev": 9}, look=4))
    assert doc["tried"][0]["check"] == W.NOT_KEPT and doc["tried"][0]["practice"] != W.NOT_KEPT
    _t, doc = frame_of(frame_version(2, stamps={"claimed": None, "derived": None, "train": None, "dev": None}, look=4))
    assert all(doc["tried"][0][f] == W.NOT_KEPT for f in W.FRAME_STAMPS)
    assert W.reached_unseen(frame_version(2, stamps=STAMPS, look=4))
    # the look stamp alone (trimmed gate lines, nothing else left behind): still reached the unseen items, not kept
    bare = frame_version(2, stamps=STAMPS)
    bare["sim"]["at"]["look"] = 9
    assert W.reached_unseen(bare)
    assert not W.reached_unseen(frame_version(2, stamps=STAMPS))
    assert frame_of(bare)[1]["tried"][0]["outcome"] == W.NOT_KEPT


def test_a_try_saved_before_d2_reads_as_in_5_1():
    v = frame_version(2, stamps=STAMPS)
    v["sim"] = None
    _t, doc = frame_of(v)
    entry = doc["tried"][0]
    assert entry["kind"] is None and entry["target_slices"] is None and entry["check"]["version"] == 0.222


def test_the_frame_stays_within_its_bounds():
    siblings = []
    for n in range(2, 12):
        v = frame_version(n, stamps=STAMPS)
        v["sim"]["targets"] = ["a" * 40, "b" * 40, "c" * 40]
        siblings.append(v)
    big = lambda a, b: ("".join("+" + "y" * 90 + "\n" for _ in range(80)), False)  # noqa: E731
    start = lr._new_version(1, "1" * 40, "f" * 64, None, 0, "start")
    data = W.tried_doc({"1": start, **{str(v["number"]): v for v in siblings}}, 1, big)
    doc = json.loads(data)
    assert len(data) <= W.MAX_TRIED_BYTES and len(doc["tried"]) <= W.MAX_TRIED
    assert all(len(e["target_slices"]) <= G.MAX_TARGETS for e in doc["tried"])


# --- the lineage: kinds and counts only, refold, transfer ---------------------------------------------------------------
def meta_of(sim):
    return {"run_id": "run1", "repo_id": "h:" + "1" * 16, "created_wall": 1.0, "loop_version_id": None,
            "diffs": {}, "loop_sha": None}


def store_of(sim):
    store = lineage.Store()
    events = lineage.plan_sync(store, meta_of(sim), sim.s, 1000.0)
    raw, _seq, _h = lineage.to_append(store, events)
    return lineage.fold(raw), raw


def test_the_lineage_keeps_both_kinds_the_slice_count_and_the_unseen_gain():
    sim = drive_skip([0.6])  # version 6: better on check, scored on the unseen items
    store, raw = store_of(sim)
    e = next(e for e in store.entries.values() if e["commit"] == commit(1))
    assert e["kind"]["claimed"] == e["kind"]["derived"] == "delete_rule" and e["kind"]["mismatch"] is False
    ap = e["appearances"][0]
    assert ap["sim"] == {"targets": 1, "check_label": "better"}
    assert ap["judgement"] is not None and ap["judgement"]["label"] in G.CHECK_LABELS  # stored for the user, stage 6
    assert b"mondays" not in raw and b"fridays" not in raw  # slice names: never
    # a refold and a restart give the same SIM
    assert lineage.fold(raw).entries == store.entries
    again = roundtrip(sim.runner)
    assert lineage.plan_sync(store, meta_of(sim), again.s, 2000.0) == []
    view = lineage.entry_view(e)
    assert view["kind"] == e["kind"] and view["appearances"][0]["sim"] == ap["sim"]


def test_a_file_written_before_d2_still_folds_and_views():
    sim = drive_skip([0.505])
    store = lineage.Store()
    events = lineage.plan_sync(store, meta_of(sim), sim.s, 1000.0)
    old = []
    for etype, at, data in events:  # strip the D2 fields: a line as D1 wrote it
        data = json.loads(json.dumps(data))
        if etype == "entry.created":
            del data["kind"]
        if etype == "appearance.added":
            del data["appearance"]["sim"]
        old.append((etype, at, data))
    raw, _s, _h = lineage.encode_events(old)
    folded = lineage.fold(raw)
    view = lineage.entry_view(next(iter(folded.entries.values())))
    assert view["kind"] is None and view["appearances"][0]["sim"] is None
    bad = json.loads(json.dumps(events[0][2]))
    bad["kind"] = {"claimed": "free words", "derived": None, "mismatch": None, "shape": None}
    with pytest.raises(lineage.LineageError):
        lineage.encode_events([("entry.created", 1.0, bad)])
    bad["kind"] = {"claimed": "other", "derived": None, "mismatch": None, "shape": {"path": 1}}
    with pytest.raises(lineage.LineageError):
        lineage.encode_events([("entry.created", 1.0, bad)])


def gained_store(kind: str, label: str) -> lineage.Store:
    store = lineage.Store()
    store.entries["x"] = {"kind": {"claimed": kind, "derived": kind, "mismatch": False, "shape": None},
                          "appearances": [{"judgement": {"improvement": 0.1, "bar": 0.05, "label": label,
                                                         "against": 1}}]}
    return store


TASKS = {"h:a": "dates", "h:b": "sums"}


def test_transfer_is_unproven_until_a_second_task_gains():
    one = lineage.transfer_view({"h:a": gained_store("add_rule", "better"), "h:b": gained_store("add_rule", "worse")},
                                TASKS)
    assert one == [{"kind": "add_rule", "tasks_tried": 2, "tasks_gained": 1, "status": "unproven"}]
    # within the noise on the unseen items is not a gain either
    noise = lineage.transfer_view({"h:a": gained_store("add_rule", "better"),
                                   "h:b": gained_store("add_rule", "within_noise")}, TASKS)
    assert noise[0]["tasks_gained"] == 1 and noise[0]["status"] == "unproven"
    two = lineage.transfer_view({"h:a": gained_store("add_rule", "better"), "h:b": gained_store("add_rule", "better")},
                                TASKS)
    assert two[0]["status"] == "proven" and two[0]["tasks_gained"] == 2
    same_task = lineage.transfer_view({"h:a": gained_store("add_rule", "better")}, TASKS)
    assert same_task[0]["status"] == "unproven"
    assert lineage.transfer_view({}, {}) == []


def test_a_task_counts_once_and_fixture_or_demo_loops_never():
    """D2 review 2: a copied or moved repo (a new repo id, the same declared task) is one task; a repo with no declared
    task name, or a fixture, demo or template loop, is not counted at all."""
    stores = {"h:a": gained_store("add_rule", "better"), "h:copy": gained_store("add_rule", "better")}
    copied = lineage.transfer_view(stores, {"h:a": lineage.task_key("Dates"), "h:copy": lineage.task_key(" dates ")})
    assert copied == [{"kind": "add_rule", "tasks_tried": 1, "tasks_gained": 1, "status": "unproven"}]
    assert lineage.transfer_view(stores, {"h:a": "dates", "h:copy": None}) == copied
    for name, labels in (("Calendar fixture", ()), ("Sums", ("Demo loop",)), ("Sums", (None, "mc-loop-fixtures")),
                         ("Sums", ("loop-template",)), ("", ()), (None, ()), ("  ", ())):
        assert lineage.task_key(name, *labels) is None, (name, labels)
    assert lineage.task_key("Calendar  Scheduling", "Real loop", "mc-loop-calendar") == "calendar scheduling"


# --- end to end: the frame a writer gets, and the privacy canaries ------------------------------------------------------
CANARY_SLICE = "jane_doe_dentist_tuesday"
CANARY_PATH = "jane-doe-dentist-visit"


def play(rule: str, claim: str, name: str = "skill"):
    def go(h: LH, spawned: dict) -> None:
        wt = Path(spawned["cwd"])
        (wt / "harness" / "skills").mkdir(parents=True, exist_ok=True)
        (wt / "harness" / "skills" / f"{name}-{spawned['pid']}.md").write_text(rule, encoding="utf-8")
        h.jobs.finish(spawned["pid"], result(session_id=None, total_cost_usd=0.05, result=f"Done.\n{claim}"))
    return go


def outside(h: LH, spawned: dict) -> None:
    (Path(spawned["cwd"]) / "outside.txt").write_text("not the harness\n", encoding="utf-8")
    h.jobs.finish(spawned["pid"], result(session_id=None, total_cost_usd=0.05, result="other"))


def with_slices(monkeypatch):
    """Every eval file gets a content-like slice: low for the start version, high for any other (so it is a target)."""
    original = W.LoopWiring._read_eval

    def read(self, run, child):
        file = original(self, run, child)
        value = 0.1 if child.get("version") == run.runner.s["run"]["start"]["number"] else 0.9
        return dataclasses.replace(file, runs=tuple(dataclasses.replace(r, slices={CANARY_SLICE: value})
                                                    for r in file.runs))
    monkeypatch.setattr(W.LoopWiring, "_read_eval", read)


def test_a_fixture_loop_gives_the_writer_three_earlier_tries_with_not_kept_where_the_rule_applies(tmp_path,
                                                                                                  monkeypatch, capsys):
    with_slices(monkeypatch)
    h = LH(tmp_path)
    frames: list = []
    plays = [outside, play("rule: sub\nrule: mul\n", "add_skill", CANARY_PATH)]

    def propose(h_, spawned):
        tried = Path(spawned["cwd"]) / W.NOTES_DIR / W.TRIED_FILE
        frames.append(tried.read_text("utf-8") if tried.exists() else None)
        n = len(frames)
        # later tries: a new skill file each, but the writer names it add_rule (a mismatch the writer is not told of)
        (plays[n - 1] if n <= len(plays) else play(f"rule: try{n}\n", "add_rule", f"n{n}"))(h_, spawned)

    def three():
        return [f for f in frames if f is not None and len(json.loads(f)["tried"]) >= 3]

    run_id = h.start_loop(iterations=8, plateau=8)
    h.drive(run_id, propose=propose)
    run = h.run(run_id)
    assert run.runner.pending_card() is not None  # the second try beat the start on the unseen items
    h.decide(run_id, approve_it=False)  # the user turns it down: decided at and after its unseen look
    h.drive(run_id, propose=propose, until=lambda: bool(three()) or run.stopped())
    assert frames[0] is None and three()
    text = three()[0]
    doc = json.loads(text)
    print("\nD2 frame for a writer with three earlier tries from the same parent:\n" + text)
    tries = doc["tried"]
    assert [t["try"] for t in tries] == [1, 2, 3] and doc["format"] == lineage.SIM_FORMAT
    newest, carded, first = tries
    assert first["kind"] == "other" and first["outcome"] == "Edited files outside harness/"
    assert carded["kind"] == "add_skill" and carded["outcome"] == W.NOT_KEPT
    assert carded["target_slices"] == [CANARY_SLICE]  # practice only, decided before the look: shown to the writer
    assert carded["practice"] != W.NOT_KEPT and carded["check"] != W.NOT_KEPT
    assert newest["kind"] == "add_rule"  # the writer's claim (the diff says add_skill: a mismatch, not shown here)
    versions = run.runner.s["versions"]
    claimed_rule = [v for v in versions.values() if v.get("sim") and v["sim"]["claimed"] == "add_rule"]
    assert claimed_rule and all(v["sim"]["mismatch"] is True and v["sim"]["derived"] == "add_skill"
                                for v in claimed_rule)
    carded_v = next(v for v in versions.values() if v["status"] == "rejected" and v.get("judgement"))
    unseen = carded_v["scores"]["holdout"]
    judgement = carded_v["judgement"]
    shown = {t[s][w] for t in tries for s in ("practice", "check") if isinstance(t[s], dict) for w in t[s]}
    # (the fake model can score 1.0 on every split: a value that equals a shown practice or check score proves nothing)
    planted = [x for x in (unseen, judgement["improvement"], judgement["bar"]) if round(x, 3) not in shown]
    for value in planted:
        assert f"{value:.3f}" not in text and repr(value) not in text
    assert "judgement" not in text and "holdout" not in text
    assert "noise" not in text.lower() and "unseen" not in text.lower()

    # --- the privacy canaries: nothing content-like is stored or served, at any level ---
    secret = re.compile(r"jane|dentist|SECRET", re.IGNORECASE)
    lineage_dir = h.store_dir / "launch" / W.LOOPS_DIR / W.LINEAGE_DIR
    stored = b"".join(p.read_bytes() for p in lineage_dir.rglob("*") if p.is_file())
    assert stored and not secret.search(stored.decode("utf-8", "replace"))
    assert not secret.search(json.dumps(h.events))
    for privacy in ("off", "semi", "full"):
        for answer in (h.wiring.lineage({"repo": h.repo_id, "privacy": privacy}),
                       h.wiring.timeline({"privacy": privacy})):
            dumped = json.dumps(answer)
            assert not secret.search(dumped), privacy
        timeline = h.wiring.timeline({"privacy": privacy})
        assert {t["kind"] for t in timeline["transfer"]} <= set(G.TRY_KINDS)
        entries = h.wiring.lineage({"repo": h.repo_id, "privacy": privacy})["entries"]
        kinds = {(e["kind"] or {}).get("derived") for e in entries}
        assert {"add_skill", "other"} <= kinds, privacy  # both kinds shown at every level
        counts = [a["sim"]["targets"] for e in entries for a in e["appearances"] if a["sim"]]
        assert 1 in counts  # the slice as a count only
    for privacy in ("semi", "full"):
        assert not secret.search(json.dumps(h.wiring.detail({"run_id": run_id, "privacy": privacy})))
    assert not secret.search(json.dumps(lr.view_model(run.runner)))  # the run's own view and its feed
    assert not secret.search(json.dumps(run.runner.s["feed"]))
    state = (h.store_dir / "launch" / "launches.json").read_text("utf-8")
    assert CANARY_PATH not in state and "SECRET" not in state  # paths are never stored, not even in the run's state
