"""Stage 5.1 C5a: the loop runner core (core/agents/loop_runner.py), a pure state machine, driven with fakes only (no
processes, git, model calls or clocks). Scenario and table tests per transition; the restart replay and the property
test of the invariants are in test_loop_runner_c5a_props.py."""

from __future__ import annotations

import json
import math
import re

import pytest

from core.agents import loop_runner as lr
from core.agents import loops
from core.agents import loop_gates
from tests.loop_runner_fakes import (ITEMS, PIN, START, T0, Sim, check_feed_words, commit, eval_file, facts, loop_json,
                                     roundtrip, run_spec, sha, tree)


def happy(sim: Sim | None = None) -> Sim:
    sim = sim or Sim()
    sim.setup()
    sim.candidate(1)
    sim.holdout()
    return sim


# --- the setup phase (plan §8.3, review L3) ---------------------------------------------------------------------------------
def test_the_first_tick_starts_the_run_and_asks_for_the_baseline_on_practice_items():
    sim = Sim()
    out = sim.tick()
    assert [c.type for c in out if isinstance(c, lr.EmitEvent)] == ["loop.started"]
    started = sim.events("loop.started")[0].fields
    assert started == {"run_id": "run1", "version": 5, "iterations": 10, "best_of": 1, "cost_cap_usd": 8.0}
    child = sim.of(lr.StartChild)[-1]
    assert (child.role, child.split, child.repeat, child.version, child.commit) == ("eval", "train", 1, 5, START["commit"])
    assert sim.s["phase"] == "setup"


def test_setup_scores_the_start_version_then_k_check_reruns_then_unseen_items_and_measures_the_noise():
    sim = Sim()
    sim.tick()
    sim.end_eval(eval_file("train", 0.4, artifact="failures/t.json"))
    dev = sim.of(lr.StartChild)[-1]
    assert (dev.split, dev.repeat) == ("dev", lr.K_RERUNS)
    sim.end_eval(eval_file("dev", [[0.5] * 6, [0.6] * 6, [0.7] * 6], runs=3,
                           passes=[[True] * 6, [True, False, True, True, True, True], [True] * 6]))
    assert sim.of(lr.StartChild)[-1].split == "holdout"
    sim.end_eval(eval_file("holdout", [0.2, 0.4, 0.6, 0.8]))
    start = sim.s["versions"]["5"]
    assert start["scores"] == {"train": 0.4, "dev": pytest.approx(0.6), "holdout": pytest.approx(0.5)}
    assert start["artifact"] == "failures/t.json"
    assert sim.s["noise"]["dev_means"] == pytest.approx([0.5, 0.6, 0.7])
    assert sim.s["noise"]["dev_passes"][1][ITEMS["dev"][1]] is False
    assert start["holdout_items"] == dict(zip(ITEMS["holdout"], [0.2, 0.4, 0.6, 0.8]))
    assert sim.s["phase"] == "iterating" and sim.s["iteration"] == 1
    assert sim.s["looks"][PIN] == {"train": 1, "dev": 1, "holdout": 1}
    proposer = sim.of(lr.StartChild)[-1]
    assert proposer.role == "propose" and proposer.parent == {"number": 5, "commit": START["commit"], "practice": 0.4,
                                                              "check": pytest.approx(0.6),
                                                              "artifact": "failures/t.json"}


def test_a_setup_crash_is_retried_with_a_new_key_and_three_in_a_row_stop_with_one_alert():
    sim = Sim()
    sim.tick()
    keys = []
    for _ in range(3):
        keys.append(sim.work["key"] if sim.work else None)
        sim.end_eval(outcome="error")
    assert len(set(keys)) == 3 and all(k.endswith("setup.practice") for k in keys)
    assert sim.s["stop_reason"] == "crashes" and len(sim.of(lr.RaiseAlert)) == 1
    assert "Setting up crashed: the grader stopped with an error" in sim.feed()


def test_a_setup_success_breaks_the_crash_row():
    sim = Sim()
    sim.tick()
    sim.end_eval(outcome="error")
    sim.end_eval(outcome="error")
    sim.end_eval(eval_file("train", 0.5))
    assert sim.s["crashes"] == 0
    sim.end_eval(outcome="no_file")
    sim.end_eval(outcome="no_file")
    assert sim.s["phase"] == "setup"


@pytest.mark.parametrize("file", [eval_file("dev", 0.5, runs=1), eval_file("train", 0.5, runs=3)])
def test_a_setup_check_result_of_the_wrong_shape_is_a_crash(file):
    sim = Sim()
    sim.tick()
    sim.end_eval(eval_file("train", 0.5))
    sim.end_eval(file)
    assert sim.s["crashes"] == 1 and sim.s["noise"] is None
    assert "Setting up crashed: the grader wrote a result of the wrong shape" in sim.feed()


def test_a_refused_start_harness_export_at_setup_is_a_crash_not_a_turn_down():
    sim = Sim()
    sim.tick()
    sim.end_eval(outcome="harness_refused", message="The harness holds a link.")
    assert sim.s["crashes"] == 1 and not sim.events("harness.rejected")


# --- one iteration (plan §6.3) ----------------------------------------------------------------------------------------------
def test_a_happy_loop_reaches_a_card_with_every_gate_line_and_the_fixed_events():
    sim = happy()
    card = sim.card()
    assert card["version"] == 6 and card["parent"] == 5 and card["against"] == 5 and card["status"] == "pending"
    assert card["improvement"] == pytest.approx(0.2) and card["bar"] == pytest.approx(0.02)
    assert card["items"] == 4 and card["looks"] == 2 and card["replaces"] is None
    assert card["cost"] == pytest.approx(0.30 + 0.01 * 3)  # the proposal and its three scorings, not the setup
    assert [g["gate"] for g in card["gates"]] == ["scope", "tamper", "repeat", "budget", "rung", "hard_checks",
                                                  "hard_checks", "check_score", "hard_checks", "noise_floor",
                                                  "item_check", "cost_quality"]  # 5.2 D5: the cost and quality rule
    assert all(g["passed"] and g["code"] == "passed" for g in card["gates"])
    assert [c.card["id"] for c in sim.of(lr.RecordCard)] == ["run1:card1"]
    proposed = sim.events("harness.proposed")[0].fields
    assert proposed == {"run_id": "run1", "version": 6, "commit": commit(1), "tree_hash": tree(1), "parent": 5,
                        "iteration": 1}
    assert not sim.events("harness.rejected") and not sim.events("harness.accepted")
    assert sim.s["iterations_log"][-1] == {"iteration": 1, "outcome": "card", "tried": 1, "picked": 6, "parent": 5}
    assert sim.s["versions"]["6"]["judgement"] == {"improvement": pytest.approx(0.2), "bar": pytest.approx(0.02),
                                                    "label": "better", "against": 5}
    # the next try builds on the pending candidate, tentatively
    assert sim.s["iteration"] == 2 and sim.s["parent"] == 6
    assert sim.of(lr.StartChild)[-1].parent["number"] == 6
    assert sim.feed()[-1] == "Try 2 of 10: building on version 6, waiting for your OK"
    check_feed_words(sim.feed())


def test_the_children_come_one_at_a_time_in_the_plan_order():
    sim = happy()
    order = [(c.role, c.split, c.version) for c in sim.of(lr.StartChild)]
    assert order == [("eval", "train", 5), ("eval", "dev", 5), ("eval", "holdout", 5), ("propose", None, None),
                     ("eval", "train", 6), ("eval", "dev", 6), ("eval", "holdout", 6), ("propose", None, None)]
    gates = sim.of(lr.RunPreGates)
    assert [(g.commit, g.parent_commit) for g in gates] == [(commit(1), START["commit"])]
    keys = [c.key for c in sim.of(lr.StartChild)]
    assert len(set(keys)) == len(keys)


TURN_DOWNS = [
    # (name, facts overrides, gate, fixed reason, words in the feed)
    ("outside harness", dict(changed_paths=("harness/a.md", "loop.json")), "scope", "outside_harness",
     "edited files outside harness/"),
    ("claude settings", dict(changed_paths=("harness/.claude/settings.json",)), "scope", "claude_settings",
     "added Claude settings inside harness/"),
    ("a link", dict(new_modes=("120000",)), "scope", "link_or_submodule", "added a link or a submodule"),
    ("harness export refused", dict(export_error=("harness", "The harness holds a link or a special file."),
                                    tree_hash=None), "scope", "harness_export_refused",
     "could not read the version's harness/ (the harness holds a link or a special file)"),
    ("grader changed", dict(grader_hash="d" * 64), "tamper", "grader_changed", "grader files changed"),
    ("grader export refused", dict(export_error=("grader", "The grader holds a link or a special file."),
                                   grader_hash=None), "tamper", "grader_changed",
     "grader files changed (the grader holds a link or a special file)"),
    ("too many files", dict(line_counts={f"f{i}.md": (1, 1) for i in range(201)}), "budget", "too_many_files",
     "too many files: 201 of 200"),
    ("too long", dict(line_counts={f"f{i}.md": (390, 1) for i in range(4)}), "budget", "too_long",
     "too long: over the size budget (1,560 of 1,500 lines)"),
    ("one file too long", dict(line_counts={"a.md": (401, 1)}), "budget", "file_too_long",
     "too long: over the size budget (one file has 401 of 400 lines)"),
    ("a long line", dict(line_counts={"a.md": (3, 2001)}), "budget", "line_too_long", "over 2,000 characters"),
    ("patch too big", dict(numstat=((30, 11, "harness/rules.md"),)), "rung", "patch_too_big",
     "patch too big: 41 of 40 changed lines"),
]


@pytest.mark.parametrize("name,over,gate,code,words", TURN_DOWNS, ids=[t[0] for t in TURN_DOWNS])
def test_each_pre_gate_turns_a_candidate_down_with_its_reason_and_nothing_is_scored(name, over, gate, code, words):
    sim = Sim()
    sim.setup()
    sim.candidate(1, **over)
    rejected = sim.events("harness.rejected")
    assert [e.fields for e in rejected] == [{"run_id": "run1", "by": "gate", "gate": gate, "reason": code,
                                             "version": 6}]
    version = sim.s["versions"]["6"]
    assert version["status"] == "turned_down" and version["gate"]["code"] == code
    turned = [t for t in sim.feed() if t.startswith("Version 6 rejected by the rules: ")]
    assert len(turned) == 1 and words in turned[0]
    assert sim.s["looks"][PIN] == {"train": 1, "dev": 1, "holdout": 1}  # only the setup's
    assert sim.s["iterations_log"][-1]["outcome"] == "turned_down" and sim.s["turndowns"] == 1
    assert [c.role for c in sim.of(lr.StartChild)][-1] == "propose"  # straight on to the next try
    if over.get("export_error"):
        assert sim.s["versions"]["6"]["tree_hash"] is None and tree(1) not in sim.s["seen"]


def test_the_pre_gates_stop_at_the_first_failure_in_the_plan_order():
    sim = Sim()
    sim.setup()
    sim.candidate(1, changed_paths=("loop.json",), grader_hash="d" * 64, numstat=((99, 99, "x"),))
    assert sim.s["versions"]["6"]["gate"]["gate"] == "scope"
    assert sim.s["versions"]["6"]["lines"] == [sim.s["versions"]["6"]["gate"]]


@pytest.mark.parametrize("over,code", [
    (dict(name_status=(("M", "harness/skills/a.md"),)), "add_only"),
    (dict(line_counts={f"f{i}.md": (300, 1) for i in range(6)}), "library_full"),
    (dict(line_counts={f"f{i}.md": (1, 1) for i in range(201)}), "library_full"),
])
def test_rung_5a_turn_downs(over, code):
    sim = Sim(loop_json(rung="5A"))
    sim.setup()
    sim.candidate(1, **over)
    assert sim.events("harness.rejected")[0].fields["reason"] == code


def test_rung_5a_has_no_item_check_on_its_card():
    sim = happy(Sim(loop_json(rung="5A")))
    assert "item_check" not in [g["gate"] for g in sim.card()["gates"]]


@pytest.mark.parametrize("split", ["train", "dev"])
def test_a_failed_hard_check_on_practice_or_check_items_turns_down_before_the_next_scoring(split):
    sim = Sim()
    sim.setup()
    sim.end_proposer(1)
    sim.gates(tree(1))
    if split == "dev":
        sim.end_eval(eval_file("train", 0.6))
    sim.end_eval(eval_file(split, 0.6, checks={"no_double_booking": False, "deadlines": True}))
    assert sim.events("harness.rejected")[0].fields["reason"] == "failed_check"
    assert "Version 6 rejected by the rules: it broke the rule 'no double booking'" in sim.feed()
    assert sim.s["looks"][PIN]["holdout"] == 1


def test_a_failed_hard_check_on_unseen_items_turns_down_after_the_look():
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    sim.holdout(0.9, checks={"no_overlap_with_fixed": False})
    assert sim.card() is None and sim.events("harness.rejected")[0].fields["gate"] == "hard_checks"
    assert sim.s["looks"][PIN]["holdout"] == 2


def test_a_candidate_not_better_on_check_items_is_turned_down_and_never_looks_at_unseen_items():
    sim = Sim()
    sim.setup()
    sim.candidate(1, dev=0.5)  # equal to the parent: not better
    assert sim.events("harness.rejected")[0].fields == {"run_id": "run1", "by": "gate", "gate": "check_score",
                                                        "reason": "not_better_on_check", "version": 6}
    assert "Version 6 rejected by the rules: not better than version 5 on check days" in sim.feed()
    assert not [c for c in sim.of(lr.StartChild) if c.split == "holdout" and c.version == 6]
    assert sim.s["looks"][PIN]["holdout"] == 1


@pytest.mark.parametrize("scores,code,label", [(0.51, "within_noise", "within_noise"),
                                               (0.5, "not_better", "within_noise"),
                                               (0.49, "not_better", "within_noise"),
                                               (0.3, "not_better", "worse")])
def test_the_noise_floor_turns_down_a_small_or_negative_change(scores, code, label):
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    sim.holdout(scores)
    assert sim.card() is None
    assert sim.events("harness.rejected")[0].fields["reason"] == code
    assert sim.s["versions"]["6"]["judgement"]["label"] == label
    assert sim.s["last_bar"] == pytest.approx(0.02)


def test_the_noise_floor_uses_the_k_reruns_and_the_check_item_count():
    sim = Sim()
    sim.setup(dev=[[0.5] * 6, [0.6] * 6, [0.7] * 6])
    sim.candidate(1, dev=0.7)
    sim.holdout(0.7)
    expected = loop_gates.noise_floor(dict.fromkeys(ITEMS["holdout"], 0.5), dict.fromkeys(ITEMS["holdout"], 0.7),
                                 [0.5, 0.6, 0.7], dev_items=6, margin=0.02, direction="max")
    assert sim.s["versions"]["6"]["judgement"]["bar"] == pytest.approx(expected.bar)
    assert expected.bar > 0.2  # 2σ with σ_run 0.1: within noise
    assert sim.events("harness.rejected")[0].fields["reason"] == "within_noise"


def test_the_item_check_turns_down_a_candidate_that_broke_items():
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    sim.holdout(0.9, passes=[False, False, True, True])
    assert sim.events("harness.rejected")[0].fields["reason"] == "broke_items"
    assert "Version 6 rejected by the rules: broke 2 days that used to pass" in sim.feed()


def test_the_item_allowance_comes_from_the_parents_flips_between_check_reruns():
    flaky = [[True] * 6, [False, False, False, False, True, True], [True] * 6]  # 8 flips in 18 comparisons
    sim = Sim()
    sim.setup(dev_passes=flaky)
    sim.candidate(1)
    sim.holdout(0.9, passes=[False, False, True, True])  # broke 2; allowed round(8/18 x 4) = 2
    assert sim.card() is not None
    assert sim.card()["gates"][-2]["reason"] == "Broke 2 days that used to pass (allowed 2)"  # (5.2 D5: then cost)


def test_a_harness_refused_while_scoring_a_candidate_is_a_scope_turn_down_not_a_crash():
    sim = Sim()
    sim.setup()
    sim.end_proposer(1)
    sim.gates(tree(1))
    sim.end_eval(outcome="harness_refused", message="The harness holds a link or a special file.", cost_usd=0.002)
    assert sim.events("harness.rejected")[0].fields["reason"] == "harness_export_refused"
    assert sim.s["crashes"] == 0 and sim.s["turndowns"] == 1
    assert sim.s["spent"] == pytest.approx(0.03 + 0.30 + 0.002)


def test_direction_min_prefers_lower_scores():
    sim = Sim(loop_json(direction="min"))
    sim.setup(train=0.5, dev=0.5, holdout=0.5, holdout_passes=True)
    sim.candidate(1, dev=0.4)
    sim.holdout(0.3, passes=True)
    assert sim.card()["version"] == 6 and sim.card()["improvement"] == pytest.approx(0.2)


def test_direction_min_turns_down_a_higher_check_score():
    sim = Sim(loop_json(direction="min"))
    sim.setup()
    sim.candidate(1, dev=0.6)
    assert sim.events("harness.rejected")[0].fields["gate"] == "check_score"


# --- repeats ----------------------------------------------------------------------------------------------------------------
def test_a_repeat_is_skipped_not_numbered_not_scored_and_not_a_turn_down():
    sim = Sim(iterations=3, plateau=1)
    sim.setup()
    sim.end_proposer(1)
    sim.gates(START["tree_hash"])
    assert "A proposal was the same as version 5: skipped" in sim.feed()
    assert not sim.events("harness.proposed") and not sim.events("harness.rejected")
    assert sim.s["next_number"] == 6 and "6" not in sim.s["versions"]
    assert sim.s["iterations_log"][-1]["outcome"] == "skipped" and sim.s["turndowns"] == 0
    assert sim.s["looks"][PIN] == {"train": 1, "dev": 1, "holdout": 1}
    assert sim.s["phase"] == "iterating"  # plateau 1 is not reached by a skip


def test_a_repeat_of_a_turned_down_version_names_it_and_known_versions_count():
    sim = Sim(known_versions=[{"number": 9, "tree_hash": tree(77)}])
    assert sim.s["next_number"] == 10
    sim.setup()
    sim.candidate(1, grader_hash="d" * 64)  # version 10, turned down
    sim.end_proposer(2)
    sim.gates(tree(1))
    sim.end_proposer(3)
    sim.gates(tree(77))
    feed = sim.feed()
    assert "A proposal was the same as version 10: skipped" in feed
    assert "A proposal was the same as version 9: skipped" in feed


# --- best of N (plan §6.3 steps 3 and 5) ------------------------------------------------------------------------------------
def test_best_of_3_scores_all_on_check_items_and_only_the_winner_looks_at_unseen_items():
    sim = Sim(best_of=3)
    sim.setup()
    sim.candidate(1, dev=0.6)
    sim.candidate(2, dev=0.8)
    sim.candidate(3, dev=0.7)
    holdouts = [c for c in sim.of(lr.StartChild) if c.split == "holdout"]
    assert [c.version for c in holdouts] == [5, 7]
    assert sim.s["looks"][PIN] == {"train": 4, "dev": 4, "holdout": 1}
    sim.holdout()
    assert sim.s["looks"][PIN]["holdout"] == 2
    rejected = [(e.fields["version"], e.fields["gate"], e.fields["reason"]) for e in sim.events("harness.rejected")]
    assert rejected == [(6, "best_of", "not_picked"), (8, "best_of", "not_picked")]
    assert "Tried 3 versions at once; picked version 7, the best on check days" in sim.feed()
    assert sim.card()["version"] == 7
    assert sim.s["iterations_log"][-1] == {"iteration": 1, "outcome": "card", "tried": 3, "picked": 7, "parent": 5}
    assert [sim.s["versions"][n]["status"] for n in ("6", "7", "8")] == ["not_picked", "carded", "not_picked"]


def test_best_of_ties_keep_the_earlier_candidate():
    sim = Sim(best_of=2)
    sim.setup()
    sim.candidate(1, dev=0.7)
    sim.candidate(2, dev=0.7)
    assert [c.version for c in sim.of(lr.StartChild) if c.split == "holdout"][-1] == 6


def test_best_of_with_one_crash_and_one_turn_down_goes_on_with_the_rest():
    sim = Sim(best_of=3)
    sim.setup()
    sim.end_proposer(None, ok=False)
    sim.candidate(2, grader_hash="d" * 64)
    sim.candidate(3, dev=0.6)
    assert [c.version for c in sim.of(lr.StartChild) if c.split == "holdout"][-1] == 7
    sim.holdout()
    assert sim.card()["version"] == 7
    assert "A proposal crashed: the writer stopped with an error" in sim.feed()
    assert sim.s["crashes"] == 0 and sim.s["turndowns"] == 0


def test_best_of_where_the_winner_is_not_better_than_its_parent_is_a_turn_down():
    sim = Sim(best_of=2)
    sim.setup()
    sim.candidate(1, dev=0.4)
    sim.candidate(2, dev=0.45)
    assert not [c for c in sim.of(lr.StartChild) if c.split == "holdout" and c.version != 5]
    reasons = [(e.fields["version"], e.fields["reason"]) for e in sim.events("harness.rejected")]
    assert reasons == [(6, "not_picked"), (7, "not_better_on_check")]
    assert sim.s["iterations_log"][-1]["outcome"] == "turned_down"


def test_an_iteration_whose_candidates_all_crash_is_a_crash():
    sim = Sim(best_of=2)
    sim.setup()
    sim.end_proposer(None, ok=False)
    sim.end_proposer(1)
    sim.gates(tree(1))
    sim.end_eval(outcome="error")
    assert sim.s["iterations_log"][-1]["outcome"] == "crash" and sim.s["crashes"] == 1
    assert "Version 6 crashed: the grader stopped with an error" in sim.feed()


def test_a_winner_that_crashes_on_unseen_items_makes_the_try_a_crash():
    sim = Sim(best_of=2)
    sim.setup()
    sim.candidate(1, grader_hash="d" * 64)
    sim.candidate(2)
    sim.end_eval(outcome="no_file")
    assert sim.s["iterations_log"][-1]["outcome"] == "crash"
    assert sim.s["turndowns"] == 0 and sim.s["crashes"] == 1


def test_a_proposer_that_left_no_commit_is_a_crash():
    sim = Sim()
    sim.setup()
    sim.end_proposer(None, ok=True)
    assert "A proposal crashed: the writer left no new version" in sim.feed()


# --- plateau, crashes and the alert (plan §6.5) -----------------------------------------------------------------------------
def turn_down(sim: Sim, i: int) -> None:
    sim.candidate(i, grader_hash="d" * 64)


def crash(sim: Sim) -> None:
    sim.end_proposer(None, ok=False)


def test_plateau_stops_after_k_turn_downs_in_a_row():
    sim = Sim(plateau=2)
    sim.setup()
    turn_down(sim, 1)
    assert sim.s["phase"] == "iterating"
    turn_down(sim, 2)
    assert sim.s["stop_reason"] == "plateau"
    assert [e.fields["reason"] for e in sim.events("loop.stopped")] == ["plateau"]
    assert sim.feed()[-1] == "Stopped: 2 versions in a row were rejected by the rules"


def test_a_crash_neither_counts_as_a_turn_down_nor_breaks_the_row():
    sim = Sim(plateau=2)
    sim.setup()
    turn_down(sim, 1)
    crash(sim)
    assert sim.s["phase"] == "iterating" and sim.s["turndowns"] == 1
    turn_down(sim, 2)
    assert sim.s["stop_reason"] == "plateau"


def test_a_card_breaks_the_turn_down_row():
    sim = Sim(plateau=2)
    sim.setup()
    turn_down(sim, 1)
    sim.candidate(2)
    sim.holdout()
    assert sim.s["turndowns"] == 0
    turn_down(sim, 3)
    assert sim.s["phase"] == "iterating"


def test_three_crashes_in_a_row_stop_the_loop_with_exactly_one_alert():
    sim = Sim()
    sim.setup()
    for _ in range(3):
        crash(sim)
    assert sim.s["stop_reason"] == "crashes"
    alerts = sim.of(lr.RaiseAlert)
    assert len(alerts) == 1 and alerts[0].details == {"run_id": "run1", "reason": "crashes"}
    assert sim.feed()[-1] == "Stopped: 3 crashes in a row"
    sim.send(lr.StopRequested())
    sim.tick(10)
    assert len(sim.of(lr.RaiseAlert)) == 1 and len(sim.events("loop.stopped")) == 1


def test_a_turn_down_breaks_the_crash_row():
    sim = Sim()
    sim.setup()
    crash(sim)
    crash(sim)
    turn_down(sim, 1)
    crash(sim)
    crash(sim)
    assert sim.s["phase"] == "iterating" and sim.s["crashes"] == 2


def test_n_iterations_stop_the_loop():
    sim = Sim(iterations=2)
    sim.setup()
    turn_down(sim, 1)
    turn_down(sim, 2)
    assert sim.s["stop_reason"] == "iterations" and sim.feed()[-1] == "Stopped: 2 tries done"
    assert not sim.of(lr.KillChild)


# --- the cost cap (checked before each step) --------------------------------------------------------------------------------
EXACT = {"propose": 0.25, "eval:train": 0.125, "eval:dev": 0.125, "eval:holdout": 0.125}


def exact_setup(sim: Sim) -> None:
    sim.tick()
    for split, runs in (("train", 1), ("dev", 3), ("holdout", 1)):
        sim.end_eval(eval_file(split, 0.5, runs=runs, cost=0.125 * runs))


@pytest.mark.parametrize("first,starts", [(0.375, True), (0.5, False)])
def test_the_first_step_of_a_kind_uses_the_fixed_estimate_and_may_reach_the_cap_exactly(first, starts):
    sim = Sim(cost_cap_usd=1.0, first_estimates=dict(EXACT, propose=first))
    exact_setup(sim)
    assert sim.s["spent"] == 0.625
    proposers = [c for c in sim.of(lr.StartChild) if c.role == "propose"]
    assert bool(proposers) is starts
    if not starts:
        assert sim.s["stop_reason"] == "cost_cap"
        assert sim.feed()[-1] == "Stopped: the next step would pass the cost cap ($0.62 spent of $1.00)"
        assert sim.of(lr.Feed)[-1].details["estimate"] == 0.5


def test_the_estimate_is_the_median_of_earlier_steps_of_its_kind_per_run_unit():
    sim = Sim(first_estimates=EXACT)
    assert sim.runner.estimate("propose", 1) == 0.25 and sim.runner.estimate("eval:dev", 3) == 0.375
    sim.tick()
    sim.end_eval(eval_file("train", 0.5, cost=0.5))
    sim.end_eval(eval_file("dev", 0.5, runs=3, cost=0.75))
    assert sim.runner.estimate("eval:dev", 3) == 0.75 and sim.runner.estimate("eval:dev", 1) == 0.25
    sim.end_eval(eval_file("holdout", 0.5))
    sim.end_proposer(1, cost=0.25)
    sim.gates(tree(1))
    sim.end_eval(eval_file("train", 0.6, cost=0.25))
    assert sim.runner.estimate("eval:train", 1) == 0.375  # median of 0.5 and 0.25
    sim.end_eval(eval_file("dev", 0.4, cost=0.01))
    sim.end_proposer(2, cost=1.0)
    assert sim.runner.estimate("propose", 1) == 0.625
    assert sim.runner.estimate("eval:holdout", 1) == 0.01  # one scoring so far, from the fake's default cost


def test_the_estimate_is_a_median_not_a_mean():
    sim = Sim()
    sim.s["costs"] = [{"key": f"k{i}", "kind": "propose", "units": 1, "estimate": 0.3, "actual": a, "iteration": 1,
                       "sample": True} for i, a in enumerate([0.1, 0.2, 0.9])]
    assert sim.runner.estimate("propose", 1) == 0.2
    assert sim.runner.estimate("eval:train", 2) == 0.02  # no history of its own kind: the first estimate


def test_crashed_killed_and_free_steps_do_not_drag_the_estimate_down():
    sim = Sim(first_estimates=EXACT)
    sim.setup()
    crash(sim)  # a failed proposer at $0.30: counted, but not a sample
    sim.end_proposer(None, ok=False, cost=0.0)
    assert sim.runner.estimate("propose", 1) == 0.25  # still the first estimate
    sim.end_proposer(1, cost=0.0)  # finished but free (an unknown cost): not a sample either
    assert sim.runner.estimate("propose", 1) == 0.25
    sim.gates(tree(1))
    sim.end_eval(outcome="error", cost_usd=0.5)
    assert sim.runner.estimate("eval:train", 1) == pytest.approx(0.01)  # only the setup's real scoring
    assert sim.s["spent"] == pytest.approx(0.03 + 0.30 + 0.5)
    assert [c["sample"] for c in sim.s["costs"]] == [True, True, True, False, False, False, False]


def test_a_stop_right_after_a_card_still_logs_the_try():
    sim = Sim(loop_wall_s=600)
    sim.setup()
    sim.candidate(1)
    sim.launch()
    sim.ran(600)  # the unseen result arrives after the loop ran its 10 minutes (E-7: time it ran, not wall time)
    sim.send(lr.EvalEnded(sim.work["key"], "ok", eval_file("holdout", 0.7)))
    assert sim.s["stop_reason"] == "wall" and sim.card()["version"] == 6
    assert sim.s["iterations_log"] == [{"iteration": 1, "outcome": "card", "tried": 1, "picked": 6, "parent": 5}]
    assert sim.s["in_iteration"] is False
    assert lr.view_model(sim.runner)["tries"][0]["outcome"] == "card"


def test_trying_version_is_only_a_candidate_still_in_play():
    sim = Sim(best_of=2)
    sim.setup()
    sim.candidate(1, grader_hash="d" * 64)
    assert lr.view_model(sim.runner)["story"]["now"]["trying_version"] is None
    sim.candidate(2)
    assert lr.view_model(sim.runner)["story"]["now"]["trying_version"] == 7


def test_the_cost_cap_stops_before_a_later_step_and_spent_stays_within_the_cap():
    sim = Sim(cost_cap_usd=0.5)
    sim.setup()
    sim.candidate(1, dev=0.4)  # turned down; spent 0.03 + 0.30 + 0.02 = 0.35; next proposal 0.30 would pass
    assert sim.s["stop_reason"] == "cost_cap" and sim.s["spent"] == pytest.approx(0.35)
    assert [c.role for c in sim.of(lr.StartChild)].count("propose") == 1


def test_the_cost_check_counts_the_estimate_of_a_killed_child_whose_cost_has_not_come():
    sim = Sim(cost_cap_usd=2.0, first_estimates=EXACT)
    exact_setup(sim)
    sim.end_proposer(1, cost=0.125)
    sim.gates(tree(1))
    sim.end_eval(eval_file("train", 0.6, cost=0.0))
    sim.end_eval(eval_file("dev", 0.6, cost=0.0))
    sim.holdout()  # card for 6; try 2 builds on 6
    assert sim.card()["version"] == 6
    proposer = sim.work
    sim.launch()
    sim.send(lr.Decision("run1:card1", False))  # drops the try: its proposer is killed, cost still to come
    assert sim.runner.reserved() == proposer["estimate"] == 0.125  # the median of the one proposal so far
    assert sim.of(lr.KillChild)[-1] == lr.KillChild(proposer["key"], f"L{sim.launches}")
    assert sim.s["spent"] + 0.125 + sim.work["estimate"] <= 2.0  # the next proposer was checked with it held back
    sim.send(lr.ProposerEnded(proposer["key"], True, commit(2), 0.25))  # the late cost counts
    assert sim.runner.reserved() == 0 and sim.s["spent"] == pytest.approx(0.625 + 0.125 + 0.01 + 0.25)


def test_a_reserved_estimate_blocks_a_step_that_would_pass_the_cap():
    sim = Sim(cost_cap_usd=1.0, first_estimates=EXACT)
    exact_setup(sim)
    sim.s["killed"].append({"key": "w99.x", "kind": "propose", "units": 1, "estimate": 0.25, "iteration": 1})
    sim.s["work"] = None
    sim.s["in_iteration"] = False
    sim.s["iteration"] = 0
    sim.tick()  # 0.625 + 0.25 reserved + 0.25 > 1.0
    assert sim.s["stop_reason"] == "cost_cap"


# --- the wall and the user's Stop -------------------------------------------------------------------------------------------
def test_the_wall_stops_the_loop_and_kills_the_live_child():
    sim = Sim(loop_wall_s=3600)
    sim.setup()
    sim.launch()
    key = sim.work["key"]
    sim.tick(3599)
    assert sim.s["phase"] == "iterating"
    sim.tick(1)
    assert sim.s["stop_reason"] == "wall" and sim.of(lr.KillChild) == [lr.KillChild(key, "L4")]
    assert sim.feed()[-1] == "Stopped: the loop's time limit (1 h) was reached"
    assert sim.s["stopped_at"] == T0 + 3600


def test_stop_mid_step_kills_by_launch_id_counts_the_late_cost_and_starts_nothing_more():
    sim = Sim()
    sim.setup()
    sim.launch()
    key = sim.work["key"]
    spent = sim.s["spent"]
    sim.send(lr.StopRequested())
    assert sim.of(lr.KillChild) == [lr.KillChild(key, "L4")]
    assert sim.s["stop_reason"] == "user" and sim.feed()[-1] == "Stopped by you"
    starts = len(sim.of(lr.StartChild))
    sim.send(lr.ProposerEnded(key, True, commit(1), 0.25))
    sim.tick(5)
    assert sim.s["spent"] == pytest.approx(spent + 0.25) and sim.s["killed"] == []
    assert len(sim.of(lr.StartChild)) == starts and "6" not in sim.s["versions"]
    sim.send(lr.StopRequested())
    assert len(sim.events("loop.stopped")) == 1


def test_a_killed_evals_late_cost_counts_and_releases_its_hold():
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    sim.launch()
    key = sim.work["key"]
    spent = sim.s["spent"]
    sim.send(lr.StopRequested())
    assert sim.runner.reserved() == pytest.approx(0.01)
    sim.send(lr.EvalEnded(key, "error", cost_usd=0.07))
    assert sim.s["spent"] == pytest.approx(spent + 0.07) and sim.runner.reserved() == 0
    assert sim.s["costs"][-1]["kind"] == "eval:holdout"


def test_stop_while_the_child_was_asked_for_but_not_confirmed_cancels_it_by_key():
    sim = Sim()
    sim.setup()
    key = sim.work["key"]
    sim.send(lr.StopRequested())
    assert sim.of(lr.KillChild) == [lr.KillChild(key, None)]


def test_stop_during_the_pre_gates_or_while_waiting_kills_nothing():
    sim = Sim()
    sim.setup()
    sim.end_proposer(1)
    sim.send(lr.StopRequested())
    assert not sim.of(lr.KillChild)
    sim = Sim()
    sim.free = False
    sim.tick()
    sim.send(lr.StopRequested())
    assert not sim.of(lr.KillChild) and sim.s["waiting"] is False


# --- caps: waiting for a free slot (plan §6.2) ------------------------------------------------------------------------------
def test_a_step_refused_at_the_cap_waits_and_says_so_once():
    sim = Sim()
    sim.free = False
    sim.tick()
    sim.tick(5)
    sim.tick(5)
    assert not sim.of(lr.StartChild) and sim.s["waiting"] and sim.s["phase"] == "setup"
    assert sim.feed().count("Waiting for a free run slot") == 1
    assert lr.view_model(sim.runner)["story"]["now"]["step"] == "waiting_for_slot"
    sim.free = True
    sim.tick(5)
    assert len(sim.of(lr.StartChild)) == 1 and not sim.s["waiting"]


def test_a_launcher_refusal_holds_the_step_until_the_next_tick_with_the_same_key():
    sim = Sim()
    sim.tick()
    key = sim.work["key"]
    sim.send(lr.ChildRefused(key))
    assert len(sim.of(lr.StartChild)) == 1 and sim.work["held"] and not sim.work["started"]
    assert sim.feed()[-1] == "Waiting for a free run slot"
    sim.tick(1)
    assert [c.key for c in sim.of(lr.StartChild)] == [key, key] and sim.s["crashes"] == 0


def test_the_slot_provider_is_asked_with_the_role():
    sim = Sim()
    asked = []
    sim.runner.tick(T0, lambda role: asked.append(role) or True)
    assert asked == ["eval"]
    sim.runner.handle(lr.ChildStarted(sim.work["key"], "L1"), T0, lambda r: True)
    sim.runner.handle(lr.EvalEnded(sim.work["key"], "ok", eval_file("train", 0.5)), T0,
                      lambda role: asked.append(role) or True)
    assert asked == ["eval", "eval"]


# --- pending promotions (plan §6.4) -----------------------------------------------------------------------------------------
def test_a_descendant_replaces_the_card_a_rejection_drops_descendants_and_the_loop_resumes_from_active():
    sim = happy()
    sim.candidate(2, dev=0.7)  # builds on 6, beats 6 on check items
    sim.holdout(0.8)  # judged against the ACTIVE version 5
    first, second = sim.s["cards"]
    assert first["status"] == "superseded" and second["status"] == "pending"
    assert second["version"] == 7 and second["parent"] == 6 and second["against"] == 5
    assert second["replaces"] == "run1:card1" and second["improvement"] == pytest.approx(0.3)  # against 5, not 6
    assert sim.of(lr.SupersedeCard) == [lr.SupersedeCard("run1:card1", "run1:card2")]
    # C9 fix round E-8: the gate compared 7 with the ACTIVE version 5 only, so the line says so (never "better again")
    assert (f"Version 7 is better than the active version 5 beyond the noise (+0.300; the bar was {second['bar']:.3f}) "
            "and builds on 6; approve 7 instead?") in sim.feed()
    assert sim.s["versions"]["6"]["status"] == "superseded"
    # try 3 builds on 7; the user turns 7 down while it proposes
    assert sim.s["parent"] == 7
    sim.launch()
    key = sim.work["key"]
    sim.send(lr.Decision("run1:card2", False))
    assert sim.of(lr.KillChild)[-1] == lr.KillChild(key, f"L{sim.launches}")
    assert sim.of(lr.CloseCard)[-1] == lr.CloseCard("run1:card2", "rejected")
    assert sim.events("harness.rejected")[-1].fields == {"run_id": "run1", "by": "user", "gate": "user",
                                                         "reason": "turned_down", "version": 7}
    assert sim.s["iterations_log"][-1]["outcome"] == "dropped"
    assert sim.s["iterations_log"][-1]["parent"] == 7  # the dropped try (its candidate never got a number)
    assert "Version 7 turned down by you; going on from version 5" in sim.feed()
    assert sim.s["iteration"] == 4 and sim.s["parent"] == 5 and sim.s["active"] == 5
    assert sim.of(lr.StartChild)[-1].parent["number"] == 5
    assert sim.card() is None and not sim.of(lr.SetActive)


def test_a_descendant_must_beat_its_pending_parent_on_check_items():
    sim = happy()
    sim.candidate(2, dev=0.55)  # better than 5 (0.5) but not than its parent 6 (0.6)
    assert sim.events("harness.rejected")[-1].fields["reason"] == "not_better_on_check"
    assert sim.card()["version"] == 6


def test_a_descendant_that_fails_against_the_active_version_leaves_the_card():
    sim = happy()
    sim.candidate(2, dev=0.7)
    sim.holdout(0.51)
    assert sim.card()["version"] == 6 and len(sim.s["cards"]) == 1


def test_approve_moves_the_active_version_and_later_cards_are_judged_against_it():
    sim = happy()
    sim.send(lr.Decision("run1:card1", True))
    assert sim.s["active"] == 6 and sim.s["versions"]["6"]["status"] == "approved"
    assert sim.of(lr.SetActive) == [lr.SetActive(6, commit(1), tree(1))]
    assert sim.of(lr.CloseCard) == [lr.CloseCard("run1:card1", "approved")]
    assert sim.events("harness.accepted")[0].fields == {"run_id": "run1", "by": "user", "version": 6}
    assert "You approved version 6: the loop builds on it now (making it live is a separate step)" in sim.feed()
    sim.candidate(2, dev=0.7)
    sim.holdout(0.75)  # +0.05 over 6 (0.7)
    card = sim.card()
    assert card["against"] == 6 and card["improvement"] == pytest.approx(0.05) and card["replaces"] is None


def test_stale_or_unknown_decisions_move_nothing():
    sim = happy()
    sim.candidate(2, dev=0.7)
    sim.holdout(0.8)
    before = sim.runner.record()
    for decision in (lr.Decision("run1:card1", True), lr.Decision("nope", True), lr.Decision("run1:card1", False)):
        assert sim.send(decision) == []
    assert sim.runner.record() == before


def test_a_decision_after_the_stop_still_counts_and_starts_nothing():
    sim = happy()
    sim.send(lr.StopRequested())
    starts = len(sim.of(lr.StartChild))
    sim.send(lr.Decision("run1:card1", True))
    assert sim.s["active"] == 6 and len(sim.of(lr.StartChild)) == starts and not sim.of(lr.KillChild)[1:]


def test_a_rejection_between_tries_needs_no_drop():
    sim = Sim(iterations=1)
    happy(sim)
    assert sim.s["stop_reason"] == "iterations"
    sim.send(lr.Decision("run1:card1", False))
    assert sim.s["active"] == 5 and sim.s["iterations_log"][-1]["outcome"] == "card"


# --- events in: stale, duplicate and malformed ------------------------------------------------------------------------------
def test_stale_and_duplicate_events_change_nothing():
    sim = Sim()
    sim.setup()
    sim.launch()
    before = sim.runner.record()
    for event in (lr.ChildStarted(sim.work["key"], "L99"), lr.ChildStarted("w1.setup.practice", "L1"),
                  lr.EvalEnded(sim.work["key"], "ok", eval_file("train", 0.5)),  # an eval result for a proposer
                  lr.ProposerEnded("w1.setup.practice", True, commit(1)), lr.ChildRefused(sim.work["key"]),
                  facts("w9.i1.c1.gates", tree(1)), lr.EvalEnded("w2.setup.check", "error")):
        assert sim.send(event) == []
    assert sim.runner.record() == before


@pytest.mark.parametrize("event", [
    lr.ChildStarted("k", "bad id with spaces"), lr.EvalEnded("k", "ok"), lr.EvalEnded("k", "error", eval_file("dev", 1)),
    lr.EvalEnded("k", "maybe"), lr.EvalEnded("k", "error", cost_usd=-1), lr.ProposerEnded("k", True, None, math.nan),
    lr.ProposerEnded("k", 1), lr.Decision("x", "yes"), object(),
])
def test_malformed_events_are_refused_without_a_change(event):
    sim = Sim()
    sim.tick()
    before = sim.runner.record()
    with pytest.raises(lr.RunnerError):
        sim.runner.handle(event, T0, sim.slots)
    assert sim.runner.record() == before


@pytest.mark.parametrize("over", [dict(export_error=("other", "x")), dict(export_error=["grader", "x"]),
                                  dict(tree_hash="not a hash"), dict(tree_hash=None)])
def test_malformed_pre_gate_facts_are_refused_without_a_change(over):
    sim = Sim()
    sim.setup()
    sim.end_proposer(1)
    before = sim.runner.record()
    with pytest.raises(lr.RunnerError):
        sim.runner.handle(facts(sim.work["key"], tree(1), **over), T0, sim.slots)
    assert sim.runner.record() == before


@pytest.mark.parametrize("now", [math.nan, math.inf, "1", None, True])
def test_a_bad_time_is_refused(now):
    with pytest.raises(lr.RunnerError):
        Sim().runner.tick(now, lambda r: True)


# --- the run spec -----------------------------------------------------------------------------------------------------------
def test_the_run_spec_takes_loop_json_budgets_as_defaults():
    run = run_spec(loop_json(budgets={"iterations": 6, "plateau": 3, "cost_cap_usd": 15}, best_of=3))
    assert (run["iterations"], run["plateau"], run["cost_cap_usd"], run["best_of"]) == (6, 3, 15.0, 3)
    assert run["loop_wall_s"] == 4 * 3600 and run["prior_looks"] == {"train": 0, "dev": 0, "holdout": 0}


def test_default_first_estimates_follow_the_eval_model_and_the_item_counts():
    spec = loops.parse_loop_spec(loop_json().encode())
    assert lr.default_first_estimates(spec) == {"propose": 0.30, "eval:train": 0.012, "eval:dev": 0.024,
                                                "eval:holdout": 0.016}
    run = lr.make_run_spec(run_id="r", loop_json=loop_json(), pin_hash=PIN, start=START, started_at=T0)
    assert run["first_estimates"]["eval:dev"] == 0.024


@pytest.mark.parametrize("over", [
    dict(iterations=0), dict(iterations=51), dict(best_of=4), dict(best_of=0), dict(cost_cap_usd=0.4),
    dict(cost_cap_usd=201), dict(plateau=0), dict(plateau=21), dict(loop_wall_s=59), dict(loop_wall_s=12 * 3600 + 1),
    dict(first_estimates={"propose": 0.3}), dict(first_estimates={**{k: 0.1 for k in lr.COST_KINDS}, "propose": -1}),
    dict(pin_hash="x"), dict(run_id="bad id"), dict(start={**START, "number": 0}), dict(start={**START, "commit": "z"}),
    dict(started_at=math.nan), dict(loop_json="{}"), dict(loop_json=b"{}"), dict(iterations=True),
    dict(known_versions=[{"number": 0, "tree_hash": "b" * 64}]), dict(prior_looks={"train": -1, "dev": 0, "holdout": 0}),
    dict(baseline={"number": 1, "train": 0.5}),
])
def test_the_run_spec_refuses_values_out_of_range(over):
    with pytest.raises(lr.RunnerError):
        run_spec(**over)


# --- fixed reason labels ----------------------------------------------------------------------------------------------------
def c4_failures():
    spec5a = loops.parse_loop_spec(loop_json(rung="5A").encode())
    yield loop_gates.gate_scope(["x"], new_modes=[])
    yield loop_gates.gate_scope(["harness/.claude/x"], new_modes=[])
    yield loop_gates.gate_scope(["harness/x"], new_modes=["120000"])
    yield lr._harness_refused("The harness holds a link.")
    yield loop_gates.gate_tamper("d" * 64, PIN)
    yield loop_gates.gate_budget({f"{i}": (1, 1) for i in range(3)}, 400, 1500, 2, rung="5B")
    yield loop_gates.gate_budget({"a": (2000, 1)}, 400, 1500, 200, rung="5A")
    yield loop_gates.gate_budget({"a": (401, 1)}, 400, 1500, 200, rung="5B")
    yield loop_gates.gate_budget({"a": (1, 1)} | {f"{i}": (390, 1) for i in range(4)}, 400, 1500, 200, rung="5B")
    yield loop_gates.gate_budget({"a": (1, 2001)}, 400, 1500, 200, rung="5B")
    yield loop_gates.gate_rung(spec5a, [("M", "harness/skills/a")], [])
    yield loop_gates.gate_rung_5b([(None, None, "a")], 40)
    yield loop_gates.gate_rung_5b([(41, 0, "a")], 40)
    yield loop_gates.gate_hard_checks([{"a": False}])
    yield loop_gates.gate_noise_floor({"a": 1.0}, {"a": 1.0}, [0.1, 0.2], dev_items=2, margin=0.02, direction="max")
    yield loop_gates.gate_noise_floor({"a": 0.5, "b": 0.5}, {"a": 0.51, "b": 0.51}, [0.5, 0.5], dev_items=2, margin=0.02,
                                 direction="max")
    yield loop_gates.gate_noise_floor({"a": 0.5, "b": 0.5}, {"a": 0.4, "b": 0.4}, [0.5, 0.5], dev_items=2, margin=0.02,
                                 direction="max")
    yield loop_gates.gate_item_check({}, {}, [{"a": True}, {"a": True}], noun="day", noun_plural="days")
    yield loop_gates.gate_item_check({"a": True, "b": True}, {"a": False, "b": False}, [{"a": True}, {"a": True}],
                                noun="day", noun_plural="days")


def test_every_c4_turn_down_maps_to_a_fixed_label_of_its_own():
    codes = []
    for result in c4_failures():
        assert not result.passed
        code = lr.reason_code(result)
        assert code != result.gate, result.reason
        codes.append(code)
    assert codes == ["outside_harness", "claude_settings", "link_or_submodule", "harness_export_refused",
                     "grader_changed", "too_many_files", "library_full", "file_too_long", "too_long", "line_too_long",
                     "add_only", "patch_too_big", "patch_too_big", "failed_check", "could_not_judge", "within_noise",
                     "not_better", "could_not_judge", "broke_items"]


def test_an_unknown_wording_falls_back_to_the_gate_name():
    assert lr.reason_code(loop_gates.GateResult("budget", False, "Something new")) == "budget"


# --- the feed and the view model at each stage (C6's contract) --------------------------------------------------------------
VIEW_KEYS = {"format", "run_id", "loop", "labels", "status", "stop_reason", "story", "chart", "tries", "feed", "card",
             "superseded", "looks", "spent_usd", "cost_cap_usd", "streaks",
             "repeats", "headroom", "gain", "started_at",  # RG: readable gains
             "slices", "slices_ignored", "weakness", "tradeoff"}  # 5.2 D5


def test_the_view_model_before_and_during_setup():
    sim = Sim()
    view = lr.view_model(sim.runner)
    assert set(view) == VIEW_KEYS and view["format"] == 1 and view["status"] == "setting_up"
    assert view["labels"] == {"practice": "practice days", "check": "check days", "unseen": "unseen days"}
    assert view["loop"] == {"name": "cal", "goal": "Plan my week like I would", "noun": "day", "noun_plural": "days",
                            "primary": "accuracy", "direction": "max", "rung": "5B"}
    assert view["story"]["needs"] == {"kind": "nothing", "version": None, "card_id": None}
    assert view["chart"]["points"] == [] and view["chart"]["noise_band"] is None and view["card"] is None
    sim.tick()
    view = lr.view_model(sim.runner)
    assert view["story"]["now"]["step"] == "setting_up" and view["feed"][0]["text"].startswith("Started:")


def test_the_view_model_with_a_pending_card():
    sim = happy()
    view = lr.view_model(sim.runner)
    assert view["status"] == "running" and view["stop_reason"] is None
    story = view["story"]
    assert story["active"] == {"version": 5, "practice": 0.5, "check": pytest.approx(0.5), "unseen": pytest.approx(0.5)}
    assert story["pending"] == {"version": 6, "unseen": pytest.approx(0.7), "improvement": pytest.approx(0.2),
                                "bar": pytest.approx(0.02)}
    assert story["baseline"]["version"] == 5 and story["best_vs_baseline"] == "better"
    assert story["baseline"]["unseen_mean"] == pytest.approx(0.5)
    assert story["now"] == {"step": "proposing", "iteration": 2, "iterations": 10, "trying_version": None,
                            "building_on": 6, "waiting_for_ok": True, "spent_usd": pytest.approx(0.36),
                            "cost_cap_usd": 8.0, "best_of": 1}
    assert story["needs"] == {"kind": "approve", "version": 6, "card_id": "run1:card1"}
    card = view["card"]
    assert set(card) == {"id", "version", "parent", "against", "improvement", "bar", "unseen_items", "unseen_looks",
                         "cost_usd", "status", "replaces", "gates", "commit"}
    assert (card["unseen_items"], card["unseen_looks"], card["commit"]) == (4, 2, commit(1))
    chart = view["chart"]
    assert [p["version"] for p in chart["points"]] == [5, 6]
    assert chart["points"][1] == {"version": 6, "parent": 5, "status": "carded", "practice": 0.6, "check": 0.6,
                                  "unseen": 0.7, "unseen_mean": pytest.approx(0.7), "label": "better", "improvement": pytest.approx(0.2),
                                  "bar": pytest.approx(0.02)}
    assert chart["noise_band"] == {"center": pytest.approx(0.5), "half_width": pytest.approx(0.02)}
    assert chart["cost_per_iteration"] == [{"iteration": 0, "usd": pytest.approx(0.03)},
                                           {"iteration": 1, "usd": pytest.approx(0.33)}]
    assert view["tries"] == [{"iteration": 1, "outcome": "card", "tried": 1, "picked": 6, "parent": 5,
                              "cost_usd": pytest.approx(0.33)}]
    assert view["looks"] == {"practice": 2, "check": 2, "unseen": 2}
    assert view["feed"][0]["text"] == "Try 2 of 10: building on version 6, waiting for your OK"
    json.dumps(view, allow_nan=False)


def test_the_view_model_steps_and_trying_version():
    sim = Sim()
    sim.setup()
    steps = [lr.view_model(sim.runner)["story"]["now"]["step"]]
    sim.end_proposer(1)
    steps.append(lr.view_model(sim.runner)["story"]["now"]["step"])
    sim.gates(tree(1))
    view = lr.view_model(sim.runner)
    steps.append(view["story"]["now"]["step"])
    assert view["story"]["now"]["trying_version"] == 6
    sim.end_eval(eval_file("train", 0.6))
    steps.append(lr.view_model(sim.runner)["story"]["now"]["step"])
    sim.end_eval(eval_file("dev", 0.6))
    steps.append(lr.view_model(sim.runner)["story"]["now"]["step"])
    assert steps == ["proposing", "checking_rules", "scoring_practice", "scoring_check", "scoring_unseen"]


def test_the_view_model_after_a_stop_with_superseded_cards_prior_looks_and_a_given_baseline():
    # (5.2 FX1: 3 earlier looks plus this run's 3 pass the 4 unseen days' cap, so the cap is raised here)
    sim = Sim(loop_json(look_limits={"warn": 10, "fresh_set": 20}), prior_looks={"train": 1, "dev": 2, "holdout": 3},
              baseline={"number": 1, "train": 0.3, "dev": 0.3, "holdout": 0.3})
    happy(sim)
    sim.candidate(2, dev=0.7)
    sim.holdout(0.8)
    sim.send(lr.StopRequested())
    view = lr.view_model(sim.runner)
    assert view["status"] == "stopped" and view["stop_reason"] == "user"
    assert view["story"]["now"]["step"] == "stopped"
    # a given baseline has no item scores: not on the noise bar's scale, so no better/worse label (review L4)
    assert view["story"]["baseline"] == {"version": 1, "practice": 0.3, "check": 0.3, "unseen": 0.3,
                                         "unseen_mean": None}
    assert view["story"]["best_vs_baseline"] is None
    assert [c["id"] for c in view["superseded"]] == ["run1:card1"] and view["card"]["id"] == "run1:card2"
    assert view["looks"] == {"practice": 4, "check": 5, "unseen": 6}
    assert view["card"]["unseen_looks"] == 6
    assert view["feed"][0]["text"] == "Stopped by you"
    check_feed_words(e["text"] for e in view["feed"])


def test_the_view_model_labels_a_best_within_noise_or_worse_than_the_baseline():
    sim = happy()
    items = sim.s["versions"]["6"]["holdout_items"]
    for value, label in ((0.51, "within_noise"), (0.4, "worse"), (0.53, "better")):
        for key in items:
            items[key] = value
        assert lr.view_model(sim.runner)["story"]["best_vs_baseline"] == label


def test_the_view_model_compares_mean_item_scores_not_the_primary_metric_with_the_bar():
    """L4: the bar is on the scale of the mean item score; a primary metric on another scale is not compared."""
    sim = Sim()
    sim.setup(holdout=0.5)
    sim.candidate(1)
    sim.holdout(0.7)
    # a primary that is not the mean item score (here it even disagrees on the order)
    sim.s["versions"]["5"]["scores"]["holdout"] = 50.0
    sim.s["versions"]["6"]["scores"]["holdout"] = 0.0
    view = lr.view_model(sim.runner)
    assert view["story"]["best_vs_baseline"] == "better"  # 0.7 vs 0.5 on items, bar 0.02
    assert view["chart"]["points"][1]["unseen"] == 0.0
    assert view["chart"]["points"][1]["unseen_mean"] == pytest.approx(0.7)
    assert view["chart"]["noise_band"]["center"] == pytest.approx(0.5)


def test_the_feed_is_bounded_and_keeps_the_newest():
    sim = Sim()
    sim.free = False
    sim.tick()
    for i in range(lr.MAX_FEED + 10):
        sim.runner._now = float(i)
        sim.runner._feed(f"line {i}")
    assert len(sim.s["feed"]) == lr.MAX_FEED and sim.s["feed"][-1]["text"] == f"line {lr.MAX_FEED + 9}"


def test_feed_details_carry_the_code_names_and_the_text_never_does():
    sim = happy()
    turned = Sim()
    turned.setup()
    turned.candidate(1, grader_hash="d" * 64)
    details = [c.details for c in turned.of(lr.Feed) if c.text.startswith("Version 6 rejected by the rules")][0]
    assert details == {"version": 6, "gate": "tamper", "reason": "grader_changed", "commit": commit(1)}
    for c in sim.of(lr.Feed) + turned.of(lr.Feed):
        assert commit(1) not in c.text and PIN not in c.text and "w1." not in c.text
    check_feed_words(sim.feed() + turned.feed())


def test_the_feed_wording_for_crashes_and_turn_downs_differs():
    sim = Sim()
    sim.setup()
    crash(sim)
    turn_down(sim, 1)
    sim.end_proposer(2)
    sim.gates(tree(2))
    sim.end_eval(outcome="no_file")
    feed = sim.feed()
    assert "A proposal crashed: the writer stopped with an error" in feed
    assert "Version 6 rejected by the rules: grader files changed" in feed
    assert "Version 7 crashed: the grader wrote no valid result" in feed
    assert not any("crashed" in t and "turned down" in t for t in feed)


@pytest.mark.parametrize("seconds,words", [(14400, "4 h"), (5400, "1.5 h"), (61, "1 min"), (43200, "12 h")])
def test_the_wall_reads_in_hours_or_minutes(seconds, words):
    assert lr._hours(seconds) == words


def test_sha_helper_is_hex():  # the fakes' item keys must pass the eval file's own key check
    assert loops.SHA256_RX.fullmatch(sha("x")) and all(loops.SHA256_RX.fullmatch(k) for k in ITEMS["holdout"])


# --- edges --------------------------------------------------------------------------------------------------------------------
def test_unseen_scores_on_other_items_cannot_be_judged_and_are_a_turn_down():
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    other = eval_file("holdout", 0.9)
    moved = loops.EvalFile("holdout", (loops.EvalRun(other.runs[0].metrics,
                                                     {sha(f"other{i}"): r for i, r in
                                                      enumerate(other.runs[0].items.values())}, {}, {}),),
                           0.01, 1, None)
    sim.end_eval(moved)
    rejected = sim.events("harness.rejected")[-1].fields
    assert (rejected["gate"], rejected["reason"]) == ("noise_floor", "could_not_judge")
    assert sim.s["versions"]["6"]["judgement"] is None and sim.s["last_bar"] is None


def test_each_wait_is_said_once_however_it_began():
    sim = Sim()
    sim.free = False
    sim.tick()
    sim.tick(1)  # still the same wait
    sim.free = True
    sim.tick(1)  # started
    sim.send(lr.ChildRefused(sim.work["key"]))  # a new wait
    sim.tick(1)
    sim.send(lr.ChildRefused(sim.work["key"]))  # and another
    assert sim.feed().count("Waiting for a free run slot") == 3
    assert [c.key for c in sim.of(lr.StartChild)] == [sim.work["key"]] * 2


def test_a_rejection_while_a_descendant_is_at_its_pre_gates_kills_nothing():
    sim = happy()
    sim.end_proposer(2)
    kills = len(sim.of(lr.KillChild))
    sim.send(lr.Decision("run1:card1", False))
    assert len(sim.of(lr.KillChild)) == kills and sim.s["parent"] == 5


def test_a_rejection_keeps_the_status_of_candidates_already_turned_down():
    sim = Sim(best_of=2)
    sim.setup()
    sim.candidate(1)
    sim.candidate(2, dev=0.5)
    sim.holdout()  # card for 6
    sim.candidate(3, grader_hash="d" * 64)  # 8 turned down in try 2
    sim.send(lr.Decision("run1:card1", False))
    assert sim.s["versions"]["8"]["status"] == "turned_down"


def test_an_eval_that_ends_before_its_start_is_confirmed_counts_one_look():
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    sim.send(lr.EvalEnded(sim.work["key"], "ok", eval_file("holdout", 0.7)))  # no ChildStarted first
    assert sim.s["looks"][PIN]["holdout"] == 2 and sim.card() is not None


def test_killing_an_eval_never_confirmed_started_counts_its_look_and_a_confirmed_one_once():
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    sim.send(lr.StopRequested())
    assert sim.s["looks"][PIN]["holdout"] == 2
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    sim.launch()
    sim.send(lr.StopRequested())
    assert sim.s["looks"][PIN]["holdout"] == 2


def test_the_view_model_between_tries():
    sim = Sim()
    sim.setup()
    sim.s["work"] = None
    assert lr.view_model(sim.runner)["story"]["now"]["step"] == "between_tries"


@pytest.mark.parametrize("path,value", [(("run", "loop_json"), 5), (("alert_raised",), 1), (("versions",), []),
                                        (("feed", 0, "details", "key"), "x" * 401), (("cards",), {})])
def test_the_schema_refuses_wrong_types_everywhere(path, value):
    sim = Sim()
    sim.tick()
    record = sim.runner.record()
    node = record
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    with pytest.raises(lr.RunnerError):
        lr.LoopRunner.load(record)


# --- second review fix round ------------------------------------------------------------------------------------------------
def test_a_grader_refused_while_scoring_a_candidate_is_a_tamper_turn_down_with_c4s_reason():
    sim = Sim()
    sim.setup()
    sim.end_proposer(1)
    sim.gates(tree(1))
    sim.end_eval(outcome="grader_refused", message="The grader holds a link or a special file.", cost_usd=0.002)
    fields = sim.events("harness.rejected")[0].fields
    assert (fields["gate"], fields["reason"]) == ("tamper", "grader_changed")
    assert sim.s["versions"]["6"]["gate"]["reason"] == \
        "Grader files changed (the grader holds a link or a special file)"
    assert sim.s["crashes"] == 0 and sim.s["turndowns"] == 1
    assert sim.s["spent"] == pytest.approx(0.03 + 0.30 + 0.002)


def test_a_grader_refused_at_setup_is_a_crash_not_a_turn_down():
    sim = Sim()
    sim.tick()
    sim.end_eval(outcome="grader_refused", message="The grader holds a link.")
    assert sim.s["crashes"] == 1 and not sim.events("harness.rejected")


SPLIT_CODE_WORDS = re.compile(r"\b(train|dev|holdout)\b")


def test_no_split_code_name_reaches_the_ui_in_feed_details_keys_or_the_view_model():
    sim = Sim(best_of=2)
    sim.tick()
    sim.end_eval(outcome="error")  # a setup crash: its feed line names the split
    sim.setup()
    sim.candidate(1)
    sim.candidate(2, dev=0.5)
    sim.holdout()
    sim.send(lr.StopRequested())
    feeds = sim.of(lr.Feed)
    assert any("split" in f.details for f in feeds)
    for f in feeds:
        for value in f.details.values():
            assert not SPLIT_CODE_WORDS.search(str(value)), f.details
    keys = [c.key for c in sim.of(lr.StartChild)]
    assert keys and not any(SPLIT_CODE_WORDS.search(k) for k in keys)
    assert {c.split for c in sim.of(lr.StartChild) if c.split} == {"train", "dev", "holdout"}  # C5b still gets them
    view = json.dumps(lr.view_model(sim.runner))
    assert not SPLIT_CODE_WORDS.search(view)


@pytest.mark.parametrize("direction,cand,dev", [("max", [0.15, 0.35, 0.65, 0.95], 0.6),
                                                ("min", [0.05, 0.25, 0.55, 0.85], 0.4)])
def test_the_noise_floor_pairs_unequal_item_scores(direction, cand, dev):
    """Items spread 0.1 to 0.9: unpaired, their spread would swamp a 0.05 change; paired, every item moved by 0.05,
    so the bar is the margin and the change carries (and direction "min" counts a drop as the improvement)."""
    sim = Sim(loop_json(direction=direction))
    sim.setup(holdout=[0.1, 0.3, 0.6, 0.9], holdout_passes=True)
    sim.candidate(1, dev=dev)
    sim.holdout(cand, passes=True)
    card = sim.card()
    assert card is not None
    assert card["improvement"] == pytest.approx(0.05) and card["bar"] == pytest.approx(0.02)
    assert lr.view_model(sim.runner)["story"]["best_vs_baseline"] == "better"


def test_the_noise_floor_turns_down_unequal_items_whose_mean_does_not_move_enough():
    sim = Sim(loop_json(direction="min"))
    sim.setup(holdout=[0.1, 0.3, 0.6, 0.9], holdout_passes=True)
    sim.candidate(1, dev=0.4)
    sim.holdout([0.09, 0.29, 0.59, 0.89], passes=True)  # better by 0.01, under the 0.02 margin
    assert sim.card() is None
    assert sim.events("harness.rejected")[0].fields["reason"] == "within_noise"


@pytest.mark.parametrize("number,ok", [(lr.MAX_VERSION - 10, True), (lr.MAX_VERSION - 9, False)])
def test_version_numbers_stop_at_999999(number, ok):
    start = dict(START, number=number)
    if not ok:
        with pytest.raises(lr.RunnerError, match="999,999"):
            run_spec(start=start, iterations=10, best_of=1)
        with pytest.raises(lr.RunnerError, match="999,999"):
            run_spec(start=dict(START), iterations=10, best_of=1, known_versions=[{"number": number, "tree_hash": tree(1)}])
        return
    sim = Sim(start=start, iterations=5, best_of=2)
    sim.setup()
    for i in range(1, 11):
        sim.end_proposer(i)
        sim.gates(tree(i))
        if sim.work and sim.work["op"] == "child" and sim.work["role"] == "eval":
            sim.end_eval(eval_file("train", 0.6))
            sim.end_eval(eval_file("dev", 0.4))  # not better on check items
        if sim.s["phase"] == "stopped":
            break
    assert sim.s["stop_reason"] in ("iterations", "plateau")
    assert max(int(k) for k in sim.s["versions"]) <= lr.MAX_VERSION
    record = sim.runner.record()
    assert lr.LoopRunner.load(json.loads(json.dumps(record))).record() == record
