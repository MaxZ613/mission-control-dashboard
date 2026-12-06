"""Stage 5.2 BR: a run's setup reuses the stored baseline score (docs/briefs/s5-2-br-baseline-reuse.md).

FX1 made the unseen-look cap per grader pin hard, and every setup scored its start version R more times on the unseen
items. Now each version's unseen scores from the collector's own grader runs are stored, keyed by the grader pin hash,
the pin's dataset version, the version's tree hash, R and the eval model; a setup whose start version matches the WHOLE
key takes those scores and no unseen look. A partial match, a missing or tampered entry, or old state scores as before.

Tidy cases first (one rule each, on the runner Sim and on the store), then the realistic shapes on the real wiring and
the D5 fixture loop: two runs back to back on one pin, a restart in between, a tampered state file, a dataset change, a
summary whose entry vanished before the commit, and the 4-question template with 3 repeats.
Fakes only: no model, no cost, no loop repo of the user's (the template's toy loop, copied under tmp_path).
"""
from __future__ import annotations

import json

import pytest

from core.agents import launcher
from core.agents import loop_gates
from core.agents import loop_runner as lr
from core.agents import loop_wiring as W
from core.agents import loops
from core.agents.loops import EvalFile, EvalRun, ItemResult
from loop_runner_fakes import PIN, START, Sim, check_feed_words, eval_file, loop_json, roundtrip, sha, tree

# 5.2 DF-A: the room line's reuse sentence (the old "(the setup takes none: ...)" part): present only when it reuses
SETUP_REUSES = "The setup reuses the start version's stored unseen scores, so it takes no looks."

pytestmark = pytest.mark.timeout(900)  # (the wiring cases drive the real fixture loop, as the FX1 and D5 tests)

# --- the runner (a loop with 8 unseen days, so R = 3 fits a setup and a try under the cap, and the paired gate's
# 5-item rule can pass) ---------------------------------------------------------------------------------------------------
HKEYS = [sha(f"unseen8-{i}") for i in range(8)]
LOOP8 = loop_json(splits={"train": 3, "dev": 6, "holdout": 8}, rung="5B")
# untidy: each of the 3 runs differs, and items differ within a run (the R-run means are what is stored)
BASE_RUNS = [[0.5, 0.4, 0.6, 0.5, 0.3, 0.7, 0.5, 0.4], [0.6, 0.4, 0.5, 0.5, 0.4, 0.6, 0.5, 0.5],
             [0.4, 0.5, 0.6, 0.6, 0.3, 0.7, 0.4, 0.4]]
BETTER_RUNS = [[0.9, 0.8, 0.9, 1.0, 0.7, 0.9, 0.8, 0.9], [0.8, 0.9, 0.9, 0.9, 0.8, 1.0, 0.9, 0.8],
               [0.9, 0.9, 0.8, 1.0, 0.8, 0.9, 0.9, 0.9]]


def unseen8(runs: list[list[float]], cost: float = 0.03) -> EvalFile:
    out = []
    for row in runs:
        items = {k: ItemResult(float(s), s >= 0.5) for k, s in zip(HKEYS, row)}
        out.append(EvalRun({"accuracy": sum(row) / len(row)}, items, {}, {}))
    return EvalFile("holdout", tuple(out), cost, 1, None)


def setup_to_holdout(sim: Sim) -> None:
    sim.tick()
    sim.end_eval(eval_file("train", 0.5, artifact="failures/train.json"))
    sim.end_eval(eval_file("dev", [[0.5] * 6, [0.52] * 6, [0.48] * 6], runs=lr.K_RERUNS))


def one_try(sim: Sim, runs=BETTER_RUNS) -> None:
    sim.candidate(6, dev=0.7)
    assert sim.cand_status() == "holdout"
    sim.end_eval(unseen8(runs))


def fresh_run(repeats: int = 3) -> Sim:
    sim = Sim(LOOP8, repeats=repeats)
    setup_to_holdout(sim)
    sim.end_eval(unseen8(BASE_RUNS[:repeats]))
    return sim


def reuse_of(sim: Sim, **over) -> dict:
    """What the wiring would put in the run spec for the start version `sim` scored (loop_wiring._reuse_record)."""
    v = sim.s["versions"][str(START["number"])]
    rec = {"run_id": "earlier-run", "run": 1, "tree_hash": v["tree_hash"], "repeats": sim.s["run"]["repeats"],
           "pin_hash": sim.s["run"]["pin_hash"], "eval_model": sim.runner.spec.eval_model, "dataset": None,
           "score": v["scores"]["holdout"], "items": dict(v["holdout_items"]), "passes": dict(v["holdout_passes"]),
           "stats": v["stats"]["holdout"]}
    rec.update(over)
    return rec


def setup_unseen_children(sim: Sim) -> list:
    return [c for c in sim.of(lr.StartChild) if c.split == "holdout" and c.key.split(".", 1)[1].startswith("setup")]


def test_an_exact_reuse_takes_no_look_and_gives_the_same_gate_result_as_fresh_scoring():
    fresh = fresh_run()
    reused = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh))
    setup_to_holdout(reused)
    assert setup_unseen_children(fresh) and not setup_unseen_children(reused)  # no child for the reused scoring
    assert reused.s["phase"] == "iterating" and reused.s["reused"] is True
    assert reused.runner.unseen_looks() == 0 and fresh.runner.unseen_looks() == 3
    # the start version is exactly what a fresh scoring left (score, item means, passes, stats, the SIM look stamp)
    assert reused.s["versions"]["5"] == fresh.s["versions"]["5"]
    one_try(fresh)
    one_try(reused)
    assert fresh.card() is not None  # (the paired gate passed: a real decision, not "could not judge")
    assert reused.s["versions"]["6"] == fresh.s["versions"]["6"]  # every gate line, the judgement, the numbers
    a, b = dict(fresh.card()), dict(reused.card())
    assert a.pop("looks") == b.pop("looks") + 3  # the same card, 3 fewer looks
    assert a.pop("cost") == pytest.approx(b.pop("cost")) and a == b  # (the try's cost: float sums in another order)
    assert reused.runner.unseen_looks() == 3


def test_a_turn_down_on_reused_scores_is_the_same_turn_down():
    fresh = fresh_run()
    reused = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh))
    setup_to_holdout(reused)
    worse = [[s - 0.05 for s in row] for row in BASE_RUNS]  # better on the check days, worse on the unseen ones
    one_try(fresh, worse)
    one_try(reused, worse)
    assert fresh.card() is None and fresh.s["versions"]["6"]["status"] == "turned_down"
    assert reused.s["versions"]["6"] == fresh.s["versions"]["6"]


def test_the_setup_feed_says_reused_and_the_card_line_carries_it_under_details():
    fresh = fresh_run()
    reused = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh, run=4))
    setup_to_holdout(reused)
    line = [f for f in reused.of(lr.Feed) if "already scored" in f.text][-1]
    assert line.text == ("Version 5 was already scored on unseen days under this grader pin with the same data and "
                         "settings, so its score from run 4 is reused: "
                         f"{fresh.s['versions']['5']['scores']['holdout']:.3f} (average of 3 runs), no unseen looks")
    assert line.details == {"version": 5, "baseline": "reused from run 4"}
    one_try(reused)
    card_line = [f for f in reused.of(lr.Feed) if f.details.get("card")][-1]
    assert card_line.details["baseline"] == "reused from run 4"
    check_feed_words(reused.feed())
    # a fresh run's lines carry no such detail
    one_try(fresh)
    assert not [f for f in fresh.of(lr.Feed) if "baseline" in f.details]


def test_an_unknown_source_run_number_is_said_as_an_earlier_run():
    reused = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh_run(), run=None))
    setup_to_holdout(reused)
    assert [f.details["baseline"] for f in reused.of(lr.Feed) if "baseline" in f.details] == \
        ["reused from an earlier run"]


def test_a_card_against_a_later_active_version_does_not_say_reused():
    """Only a card judged against the start version (whose scores were reused) says so; once a version is approved and
    active, its unseen scores are this run's own."""
    reused = Sim(LOOP8, repeats=3, iterations=2, reuse=reuse_of(fresh_run()))
    setup_to_holdout(reused)
    one_try(reused)
    reused.send(lr.Decision(reused.card()["id"], True))
    assert reused.s["active"] == 6
    reused.candidate(7, dev=0.8)
    assert reused.cand_status() == "holdout"
    reused.end_eval(unseen8([[1.0] * 8] * 3))
    card = reused.card()
    assert card is not None and card["version"] == 7 and card["against"] == 6
    card_line = [f for f in reused.of(lr.Feed) if f.details.get("card") == card["id"]][-1]
    assert "baseline" not in card_line.details


@pytest.mark.parametrize("part, over", [
    ("tree", {"tree_hash": tree(99)}),
    ("repeats", {"repeats": 1}),
    ("pin", {"pin_hash": "d" * 64}),
    ("eval model", {"eval_model": "sonnet"}),
])
def test_each_key_part_the_runner_sees_forces_fresh_scoring(part, over):
    reused = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh_run(), **over))
    setup_to_holdout(reused)
    assert setup_unseen_children(reused), part  # scored afresh
    assert reused.s["reused"] is False and reused.s["versions"]["5"]["scores"]["holdout"] is None
    reused.end_eval(unseen8(BASE_RUNS))
    assert reused.runner.unseen_looks() == 3


def _dev_with_dataset(version: str | None, split: str = "dev") -> EvalFile:
    f = eval_file(split, 0.5, runs=lr.K_RERUNS if split == "dev" else 1)
    return EvalFile(f.split, f.runs, f.cost_usd, f.model_calls, f.artifact,
                    dataset=None if version is None else loops.DatasetReport(version))


def test_a_setup_eval_reporting_other_data_drops_the_reuse_and_scores_afresh():
    """Review 1: the data changed after the launch's check (no re-pin; only an eval sees it): the setup's own check-item
    eval reports another dataset version, so the stored scores (made on the old data) are not reused."""
    reused = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh_run()))  # stored on data that reported no version
    reused.tick()
    reused.end_eval(eval_file("train", 0.5, artifact="failures/train.json"))
    reused.end_eval(_dev_with_dataset("export-2"))
    assert setup_unseen_children(reused) and reused.s["reused"] is False and reused.s["run"]["reuse"] is None
    assert "The data changed since the stored unseen scores were made: the setup scores the start version on unseen " \
           "days afresh" in reused.feed()
    check_feed_words(reused.feed())
    assert roundtrip(reused.runner).s["run"]["reuse"] is None  # (and a restart keeps it dropped)


def test_a_setup_eval_reporting_the_stored_data_version_still_reuses():
    from core.agents import lineage
    rec = reuse_of(fresh_run(), dataset=lineage.dataset_hash(PIN, "export-2"))
    same = Sim(LOOP8, repeats=3, reuse=rec)
    same.tick()
    same.end_eval(_dev_with_dataset("export-2", "train"))
    same.end_eval(_dev_with_dataset("export-2"))
    assert not setup_unseen_children(same) and same.s["reused"] is True
    # fix round 2: stored with a version; a setup eval that reports none says nothing about the data: still reused
    silent = Sim(LOOP8, repeats=3, reuse=rec)
    silent.tick()
    silent.end_eval(_dev_with_dataset(None, "train"))
    silent.end_eval(_dev_with_dataset(None))
    assert not setup_unseen_children(silent) and silent.s["reused"] is True and silent.runner.unseen_looks() == 0
    assert "data changed" not in silent.feed()
    other = Sim(LOOP8, repeats=3, reuse=rec)  # (and another version after a silent one still drops it)
    other.tick()
    other.end_eval(_dev_with_dataset(None, "train"))
    other.end_eval(_dev_with_dataset("export-3"))
    assert setup_unseen_children(other) and other.s["reused"] is False


def _one_try_of_room(sim_loop=LOOP8) -> dict:
    """Prior unseen looks that leave room for exactly one try's R = 3 looks (not the setup's 3 as well)."""
    cap = Sim(sim_loop, repeats=3).runner.unseen_cap()
    return {"train": 0, "dev": 0, "holdout": cap - 3}


def test_a_reuse_dropped_by_other_data_with_room_for_one_try_only_stops_before_any_unseen_look():
    """Fix round 2 (S1 + E3): the launch counted one try's looks because the setup would reuse; the check eval then
    reports other data. Scoring the start afresh would take the try's looks, so the run stops before any unseen look
    and says to prepare the launch again."""
    prior = _one_try_of_room()
    sim = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh_run()), prior_looks=prior)
    sim.tick()
    sim.end_eval(eval_file("train", 0.5, artifact="failures/train.json"))
    sim.end_eval(_dev_with_dataset("export-9"))
    assert sim.s["stop_reason"] == "unseen_used_up" and sim.s["run"]["reuse"] is None and sim.s["reused"] is False
    assert not setup_unseen_children(sim) and sim.runner.unseen_looks() == prior["holdout"]  # 0 spent here
    assert not [c for c in sim.of(lr.StartChild) if c.role == "propose"]
    words = sim.feed()
    assert "The data changed since the stored unseen scores were made: scoring the start version afresh and one try " \
           "would need 6 looks on unseen days, more than are left. Prepare the launch again" in words
    at = {line.split(":")[0]: i for i, line in enumerate(words)}
    assert at["Measured the noise"] < at["The data changed since the stored unseen scores were made"] < at["Stopped"]
    assert words[-1] == "Stopped: not enough unseen looks left for another try (3 left; the setup and one try need 6)"
    check_feed_words(words)
    assert roundtrip(sim.runner).s["phase"] == "stopped"


def test_a_reuse_the_runner_cannot_use_with_room_for_one_try_only_stops_before_any_unseen_look():
    prior = _one_try_of_room()
    sim = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh_run(), tree_hash=tree(99)), prior_looks=prior)
    setup_to_holdout(sim)
    assert sim.s["stop_reason"] == "unseen_used_up" and not setup_unseen_children(sim)
    assert sim.runner.unseen_looks() == prior["holdout"]
    assert any(line.startswith("The stored unseen scores do not fit this run: scoring the start version afresh and "
                               "one try would need 6 looks") for line in sim.feed())


def test_a_dropped_reuse_with_room_for_the_setup_and_a_try_scores_afresh_and_goes_on():
    cap = Sim(LOOP8, repeats=3).runner.unseen_cap()
    sim = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh_run(), tree_hash=tree(99)),
              prior_looks={"train": 0, "dev": 0, "holdout": cap - 6})
    setup_to_holdout(sim)
    assert setup_unseen_children(sim) and sim.s["phase"] == "setup"
    assert "The stored unseen scores do not fit this run: the setup scores the start version on unseen days afresh" \
           in sim.feed()


def test_the_data_check_acts_only_in_the_setup():
    """Fix round 3 (E2): the reuse serves only the setup; a later eval reporting other data says nothing about it."""
    sim = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh_run()))
    setup_to_holdout(sim)
    assert sim.s["reused"] is True
    sim.s["reused"] = False  # (as if the setup had scored afresh with the reuse still in the spec)
    sim.s["phase"] = "iterating"
    before = len(sim.feed())
    sim.runner._reuse_data_check(_dev_with_dataset("export-9"))
    assert sim.s["run"]["reuse"] is not None and sim.feed()[before:] == [] and sim.s["phase"] == "iterating"


def test_stored_items_that_are_not_a_whole_scoring_force_fresh_scoring():
    fresh = fresh_run()
    short = reuse_of(fresh)
    dropped = sorted(short["items"])[0]
    short["items"].pop(dropped)
    short["passes"].pop(dropped)
    sim = Sim(LOOP8, repeats=3, reuse=short)
    setup_to_holdout(sim)
    assert setup_unseen_children(sim) and sim.s["reused"] is False
    other = reuse_of(fresh)
    other["passes"] = {sha("other"): True, **{k: v for k, v in list(other["passes"].items())[1:]}}
    sim2 = Sim(LOOP8, repeats=3, reuse=other)
    setup_to_holdout(sim2)
    assert setup_unseen_children(sim2) and sim2.s["reused"] is False


def test_a_restart_between_the_launch_and_the_setups_reuse_still_reuses():
    reused = Sim(LOOP8, repeats=3, reuse=reuse_of(fresh_run()))
    reused.tick()
    reused.end_eval(eval_file("train", 0.5, artifact="failures/train.json"))
    reused.runner = roundtrip(reused.runner)  # the collector restarts mid-setup: the run spec carries the reuse
    reused.out += reused.runner.restarted(set(), reused.now, reused.slots)
    reused.end_eval(eval_file("dev", 0.5, runs=lr.K_RERUNS))
    assert not setup_unseen_children(reused) and reused.s["reused"] is True and reused.runner.unseen_looks() == 0
    assert roundtrip(reused.runner).s["reused"] is True  # and the record keeps that it did


def test_old_state_without_the_fields_loads_unchanged_and_scores_its_setup():
    sim = Sim(LOOP8, repeats=3)
    sim.tick()
    old = json.loads(json.dumps(sim.runner.record()))
    del old["run"]["reuse"], old["reused"]  # a record saved before BR
    runner = lr.LoopRunner.load(old)
    assert runner.s["run"]["reuse"] is None and runner.s["reused"] is False
    again = Sim(LOOP8, runner=runner)
    again.out += runner.restarted(set(), again.now, again.slots)
    again.end_eval(eval_file("train", 0.5, artifact="failures/train.json"))
    again.end_eval(eval_file("dev", 0.5, runs=lr.K_RERUNS))
    assert setup_unseen_children(again)


def test_a_record_that_claims_a_reuse_it_was_never_given_does_not_load():
    sim = Sim(LOOP8, repeats=3)
    sim.tick()
    bad = sim.runner.record()
    bad["reused"] = True
    with pytest.raises(lr.RunnerError):
        lr.LoopRunner.load(bad)
    malformed = sim.runner.record()
    malformed["run"]["reuse"] = {"score": 0.5}
    with pytest.raises(lr.RunnerError):
        lr.LoopRunner.load(malformed)


def test_one_look_from_the_cap_a_reused_setup_leaves_the_look_for_a_try_that_makes_a_card():
    """The template's shape: 4 unseen days (cap 4), R = 1, 3 looks taken. Scoring afresh, the setup takes the last look
    and no try can follow; reusing, the try takes it and its card is made."""
    fresh = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 3})
    fresh.setup()
    fresh.tick()
    assert fresh.s["stop_reason"] == "unseen_used_up" and fresh.card() is None
    stored = Sim()
    stored.setup()
    reused = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 3}, reuse=reuse_of(stored))
    reused.tick()
    reused.end_eval(eval_file("train", 0.5, artifact="failures/train.json"))
    reused.end_eval(eval_file("dev", 0.5, runs=lr.K_RERUNS))
    reused.candidate(6, dev=0.7)
    reused.holdout(0.9)
    assert reused.card() is not None and reused.runner.unseen_looks() == 4 == reused.runner.unseen_cap()


def test_a_reused_setup_at_the_cap_still_starts_no_paid_try():
    stored = Sim()
    stored.setup()
    sim = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 4}, reuse=reuse_of(stored))
    sim.tick()
    sim.end_eval(eval_file("train", 0.5, artifact="failures/train.json"))
    sim.end_eval(eval_file("dev", 0.5, runs=lr.K_RERUNS))
    assert sim.s["reused"] is True and sim.s["stop_reason"] == "unseen_used_up"
    assert not [c for c in sim.of(lr.StartChild) if c.role == "propose"] and sim.runner.unseen_looks() == 4


# --- the room rule ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("looks, cap, r, reused, tries", [
    (0, 4, 3, False, 0), (0, 4, 3, True, 1), (1, 4, 3, True, 1), (2, 4, 3, True, 0), (0, 8, 3, False, 1),
    (0, 8, 3, True, 2), (2, 4, 1, True, 2), (2, 4, 1, False, 1), (4, 4, 1, True, 0)])
def test_a_reused_setup_leaves_every_look_for_tries(looks, cap, r, reused, tries):
    assert loop_gates.unseen_tries(looks, cap, r, reused) == tries


def test_a_launch_needs_one_tries_looks_when_its_setup_reuses():
    assert [loop_gates.launch_looks(r) for r in (1, 2, 3)] == [2, 4, 6]
    assert [loop_gates.launch_looks(r, True) for r in (1, 2, 3)] == [1, 2, 3]


def test_the_room_line_says_the_setup_takes_none_when_it_reuses():
    room = {"looks": 1, "cap": 4, "repeats": 3}
    assert W.unseen_room_lines(room) == ["Looks at the unseen items: 1 of 4 used under this grader; room for 0 tries "
                                         "at 3 runs per version."]  # (no reuse line: the setup scores afresh)
    assert W.unseen_room_lines({**room, "reused": True}) == [
        "Looks at the unseen items: 1 of 4 used under this grader; room for 1 try at 3 runs per version.", SETUP_REUSES]


def test_the_setup_cost_has_no_unseen_part_when_it_reuses():
    first = {"propose": 0.3, "eval:train": 0.01, "eval:dev": 0.02, "eval:holdout": 0.05}
    fresh = lr.cost_outline(first, best_of=1, repeats=3)
    reused = lr.cost_outline(first, best_of=1, repeats=3, reused=True)
    assert fresh["setup"] == pytest.approx(0.01 + 3 * 0.02 + 3 * 0.05)
    assert reused["setup"] == pytest.approx(0.01 + 3 * 0.02) and reused["per_try"] == fresh["per_try"]


# --- the store (tidy: entries made here, sealed with the harness's salt) ------------------------------------------------
TREE = tree(7)


def _lh(tmp_path):
    from loop_wiring_harness import LH
    return LH(tmp_path)


def _entry(h, *, repeats=1, dataset=None, tree_hash=TREE, pin=PIN, eval_model="haiku", grader="haiku", seal=True,
           repo=None, segment=None, items=None):
    """A stored entry; by default a whole scoring of the toy loop's unseen items (5.2 FB: their count from its loop.json,
    which 5.2 SX took from 4 to 12, not a fixed 4)."""
    items = _spec(h).splits["holdout"] if items is None else items
    keys = [sha(f"unseen-{i}") for i in range(items)]
    segment = segment if segment is not None or dataset is None else 1  # (the pin's first dataset segment)
    entry = {"key": W.unseen_key(repo or h.repo_id, pin, dataset, tree_hash, repeats, eval_model, grader, segment),
             "run_id": "earlier-run", "version": 3, "score": 0.5, "items": {k: 0.5 for k in keys},
             "passes": {k: True for k in keys}, "stats": None, "at": 1.0}
    if seal:
        entry["seal"] = h.wiring._seal(entry)
    return entry


def _put(h, entry) -> str:
    key_id = W.unseen_key_id(entry["key"])
    with h.wiring._mu:
        h.wiring.unseen_scores[key_id] = entry
    return key_id


def _spec(h):
    spec, _problem = h.wiring._spec_at(h.loop, "HEAD")
    assert spec.eval_model == "haiku"
    return spec


def test_an_exact_key_match_is_found(tmp_path):
    h = _lh(tmp_path)
    key_id = _put(h, _entry(h))
    found = h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku")
    assert found is not None and found[0] == key_id and found[1]["score"] == 0.5
    rec = h.wiring._reuse_record(h.repo_id, found[1])
    assert lr._conform(rec, lr.REUSE_SCHEMA, "reuse") is None and rec["run"] is None  # (no such run in the record)


@pytest.mark.parametrize("part, args", [
    ("pin", dict(pin="d" * 64)),
    ("tree", dict(tree_hash=tree(8))),
    ("repeats", dict(repeats=2)),
    ("eval model", dict(eval_model="sonnet")),
    ("launch's grader model", dict(grader="sonnet")),
    ("dataset", dict(dataset="e" * 64)),
    ("repo", dict(repo="h:00000000000000ff")),
])
def test_each_key_part_changed_alone_never_reuses(tmp_path, part, args):
    h = _lh(tmp_path)
    _put(h, _entry(h, **args))
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is None, part


def test_a_new_dataset_version_under_the_same_pin_never_reuses(tmp_path):
    h = _lh(tmp_path)
    _put(h, _entry(h))
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is not None
    h.wiring._dataset_seen(h.repo_id, PIN, loops.DatasetReport("export-2"), 0, None)  # an eval reported its data
    assert h.wiring._dataset_now(h.repo_id, PIN)[1] is not None
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is None
    from core.agents import lineage
    _put(h, _entry(h, dataset=lineage.dataset_hash(PIN, "export-2")))  # stored under that version: found again
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is not None


def test_an_unreadable_record_never_reuses(tmp_path, monkeypatch):
    h = _lh(tmp_path)
    _put(h, _entry(h))
    monkeypatch.setattr(h.wiring, "_lineage_store", lambda repo_id: None)
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is None


def test_a_record_that_missed_a_write_never_reuses(tmp_path):
    """Review 1: a dataset line that could not be written leaves the record's last line possibly old."""
    h = _lh(tmp_path)
    _put(h, _entry(h))
    with h.wiring._lineage_mu:
        h.wiring._lineage_incomplete.add(h.repo_id)
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is None


def test_an_entry_with_another_item_count_is_not_promised(tmp_path):
    """Review 5: the wiring promises only what the runner will take (a whole scoring of the loop's unseen items)."""
    h = _lh(tmp_path)
    entry = _entry(h)
    entry["items"].pop(sorted(entry["items"])[0])
    entry["passes"] = {k: True for k in entry["items"]}
    entry["seal"] = h.wiring._seal(entry)
    _put(h, entry)
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is None


def test_the_reuse_record_carries_the_dataset_version(tmp_path):
    h = _lh(tmp_path)
    _put(h, _entry(h))
    found = h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku")
    assert h.wiring._reuse_record(h.repo_id, found[1])["dataset"] is None
    from core.agents import lineage
    h.wiring._dataset_seen(h.repo_id, PIN, loops.DatasetReport("export-3"), 0, None)
    _put(h, _entry(h, dataset=lineage.dataset_hash(PIN, "export-3")))
    found = h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku")
    assert h.wiring._reuse_record(h.repo_id, found[1])["dataset"] == lineage.dataset_hash(PIN, "export-3")


def test_a_tampered_or_misfiled_entry_is_never_reused(tmp_path):
    h = _lh(tmp_path)
    entry = _entry(h)
    entry["score"] = 0.9  # changed after it was sealed
    _put(h, entry)
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is None
    other = _entry(h, tree_hash=tree(8))
    with h.wiring._mu:  # filed under the wanted key's id, but its own key is another version's
        h.wiring.unseen_scores[W.unseen_key_id(_entry(h)["key"])] = other
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is None


def test_the_load_keeps_sealed_entries_and_drops_tampered_foreign_and_malformed_ones(tmp_path):
    h = _lh(tmp_path)
    good = _entry(h)
    tampered = dict(_entry(h, tree_hash=tree(8)), score=0.75)
    unsealed = _entry(h, tree_hash=tree(9), seal=False)
    unsealed["seal"] = "h:" + "0" * 16
    foreign = _entry(h, tree_hash=tree(10))
    malformed = dict(_entry(h, tree_hash=tree(11)), extra=1)
    stored = {W.unseen_key_id(e["key"]): e for e in (good, tampered, unsealed, malformed)}
    stored["0" * 64] = foreign  # filed under a key id that is not its own
    with h.wiring._mu:
        h.wiring.unseen_scores = {}
    h.wiring.load({"format": W.STATE_FORMAT, "unseen_scores": stored, "runs": []})
    assert list(h.wiring.unseen_scores) == [W.unseen_key_id(good["key"])]
    assert h.wiring.counts["unseen_dropped"] == 4


def test_state_saved_before_br_loads_with_no_stored_scores(tmp_path):
    h = _lh(tmp_path)
    with h.wiring._mu:
        h.wiring.unseen_scores = {}
    h.wiring.load({"format": W.STATE_FORMAT, "runs": []})
    assert h.wiring.unseen_scores == {} and h.wiring.counts["unseen_dropped"] == 0
    assert "unseen_scores" in h.wiring.dump()


def test_the_store_keeps_the_newest_entries_up_to_its_limit(tmp_path, monkeypatch):
    h = _lh(tmp_path)
    monkeypatch.setattr(W, "MAX_UNSEEN_SCORES", 3)
    doc = {"format": W.STATE_FORMAT, "runs": [],
           "unseen_scores": {W.unseen_key_id(e["key"]): e for e in (_entry(h, tree_hash=tree(i)) for i in range(5))}}
    h.wiring.load(doc)
    assert list(h.wiring.unseen_scores) == [W.unseen_key_id(_entry(h, tree_hash=tree(i))["key"]) for i in (2, 3, 4)]


class _Run:
    """What _store_unseen reads of a LoopRun: its runner, its meta and its id (a Sim's runner: no process)."""

    def __init__(self, h, runner):
        self.runner, self.run_id = runner, "earlier-run"
        self.meta = {"repo_id": h.repo_id, "pin_hash": PIN, "models": {"proposer": "sonnet", "eval": "haiku"}}


def _scored(file: EvalFile) -> Sim:
    sim = Sim(LOOP8, repeats=3)
    setup_to_holdout(sim)
    sim.end_eval(file)
    return sim


def _with_dataset(file: EvalFile, version: str) -> EvalFile:
    return EvalFile(file.split, file.runs, file.cost_usd, file.model_calls, file.artifact,
                    dataset=loops.DatasetReport(version))


def test_the_store_keeps_a_kept_unseen_scoring_with_its_whole_key(tmp_path):
    from core.agents import lineage
    h = _lh(tmp_path)
    file = _with_dataset(unseen8(BASE_RUNS), "export-7")
    sim = _scored(file)
    child = {"split": "holdout", "version": 5, CEILING: None}
    h.wiring._dataset_seen(h.repo_id, PIN, file.dataset, 3, 5)  # (_deliver_now records the file's dataset line first)
    h.wiring._store_unseen(_Run(h, sim.runner), child, lr.EvalEnded("k", "ok", file))
    (entry,) = h.wiring.unseen_scores.values()
    assert entry["key"] == W.unseen_key(h.repo_id, PIN, lineage.dataset_hash(PIN, "export-7"), START["tree_hash"], 3,
                                        "haiku", "haiku", 1)
    v = sim.s["versions"]["5"]
    assert (entry["score"], entry["items"], entry["passes"], entry["stats"]) == (
        v["scores"]["holdout"], v["holdout_items"], v["holdout_passes"], v["stats"]["holdout"])
    assert entry["run_id"] == "earlier-run" and entry["version"] == 5 and h.wiring._unseen_ok(
        W.unseen_key_id(entry["key"]), entry)


@pytest.mark.parametrize("case", ["another file", "crashed", "free check", "check items"])
def test_the_store_keeps_nothing_the_runner_did_not_score_from_this_file(tmp_path, case):
    h = _lh(tmp_path)
    file = unseen8(BASE_RUNS)
    sim = _scored(file)
    child = {"split": "holdout", "version": 5, CEILING: None}
    event = lr.EvalEnded("k", "ok", file)
    if case == "another file":  # (a late or duplicate end: not the scores the runner kept)
        event = lr.EvalEnded("k", "ok", unseen8(BETTER_RUNS))
    elif case == "crashed":
        event = lr.EvalEnded("k", "error", None)
    elif case == "free check":
        child[CEILING] = "baseline_rule"
    else:
        child["split"] = "dev"
    h.wiring._store_unseen(_Run(h, sim.runner), child, event)
    assert h.wiring.unseen_scores == {}


def test_storing_past_the_limit_drops_the_oldest(tmp_path, monkeypatch):
    h = _lh(tmp_path)
    monkeypatch.setattr(W, "MAX_UNSEEN_SCORES", 2)
    for i in range(3):
        _put(h, _entry(h, tree_hash=tree(20 + i)))  # (older entries)
    file = unseen8(BASE_RUNS)
    sim = _scored(file)
    h.wiring._store_unseen(_Run(h, sim.runner), {"split": "holdout", "version": 5, CEILING: None},
                           lr.EvalEnded("k", "ok", file))
    assert len(h.wiring.unseen_scores) == 2
    assert [e["key"]["tree_hash"] for e in h.wiring.unseen_scores.values()] == [tree(22), START["tree_hash"]]


def _store_from(h, sim, file):
    h.wiring._store_unseen(_Run(h, sim.runner), {"split": "holdout", "version": 5, CEILING: None},
                           lr.EvalEnded("k", "ok", file))


def test_the_stored_numbers_come_from_the_eval_file_not_the_run_record(tmp_path):
    """Fix round 4 (S2): a run record whose score (or passes, or stats) differs from the file the runner just took is not
    what is stored: the entry is computed from the file."""
    h = _lh(tmp_path)
    file = unseen8(BASE_RUNS)
    sim = _scored(file)
    v = sim.s["versions"]["5"]
    true_score, true_passes, true_stats = v["scores"]["holdout"], dict(v["holdout_passes"]), v["stats"]["holdout"]
    v["scores"]["holdout"] = true_score - 0.2  # (a record changed after the runner took the file)
    v["holdout_passes"] = {k: True for k in v["holdout_passes"]}
    v["stats"]["holdout"] = {**v["stats"]["holdout"], "run_cost": 9.0}
    _store_from(h, sim, file)
    (entry,) = h.wiring.unseen_scores.values()
    assert entry["score"] == pytest.approx(true_score) and entry["passes"] == true_passes
    assert entry["stats"] == true_stats and entry["items"] == file.item_averages()


def test_a_file_whose_data_version_the_record_does_not_hold_is_not_stored(tmp_path):
    h = _lh(tmp_path)
    file = _with_dataset(unseen8(BASE_RUNS), "export-7")
    _store_from(h, _scored(file), file)  # (no dataset line recorded for it)
    assert h.wiring.unseen_scores == {}


def test_data_that_goes_back_to_an_earlier_version_is_a_new_segment_and_never_reuses(tmp_path):
    """Fix round 5 (S3): V1 -> V2 -> V1 makes segment 3; the scores stored in segment 1 are not reused there."""
    from core.agents import lineage
    h = _lh(tmp_path)
    v1 = lineage.dataset_hash(PIN, "export-1")
    h.wiring._dataset_seen(h.repo_id, PIN, loops.DatasetReport("export-1"), 0, None)
    _put(h, _entry(h, dataset=v1, segment=1))
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is not None
    h.wiring._dataset_seen(h.repo_id, PIN, loops.DatasetReport("export-2"), 0, None)
    h.wiring._dataset_seen(h.repo_id, PIN, loops.DatasetReport("export-1"), 0, None)
    assert h.wiring._dataset_now(h.repo_id, PIN) == (True, v1, 3)
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is None
    _put(h, _entry(h, dataset=v1, segment=3))
    assert h.wiring._reusable(h.repo_id, PIN, TREE, 1, _spec(h), "haiku") is not None


@pytest.mark.parametrize("dataset, segment", [(None, 1), ("a" * 64, None), ("a" * 64, 0), ("a" * 64, True)])
def test_an_entry_whose_segment_does_not_fit_its_dataset_is_malformed(tmp_path, dataset, segment):
    h = _lh(tmp_path)
    entry = _entry(h, seal=False)
    entry["key"] = {**entry["key"], "dataset": dataset, "segment": segment}
    entry["seal"] = h.wiring._seal(entry)
    assert not h.wiring._unseen_ok(W.unseen_key_id(entry["key"]), entry)


def test_a_replayed_delivery_keeps_the_entry_and_its_seal(tmp_path):
    """Fix round 6 (E6): the same scoring delivered again (a crash between the end and the save) keeps the stored entry,
    so a summary already shown with its seal stays valid; a different scoring under the key replaces it."""
    h = _lh(tmp_path)
    file = unseen8(BASE_RUNS)
    sim = _scored(file)
    _store_from(h, sim, file)
    (key_id, first), = h.wiring.unseen_scores.items()
    h.clock.advance(30)
    _store_from(h, sim, file)
    assert h.wiring.unseen_scores[key_id] == first and h.wiring.counts["unseen_stored"] == 1
    other = unseen8(BETTER_RUNS)
    _store_from(h, _scored(other), other)
    assert h.wiring.unseen_scores[key_id]["seal"] != first["seal"] and h.wiring.counts["unseen_stored"] == 2


def test_the_options_hint_counts_only_an_entry_a_default_launch_could_reuse(tmp_path):
    """Fix round 7 (E5): a start the launch can choose, the loop's own model as the grader model, a whole scoring."""
    h = _lh(tmp_path)
    spec = _spec(h)
    n = spec.splits["holdout"]
    cases = {"fits": ({}, True), "not a start": ({"tree_hash": tree(55)}, False),
             "other grader model": ({"grader": "sonnet"}, False), "part scoring": ({"items": n - 1}, False),
             "other repeats": ({"repeats": 2}, False), "other repo": ({"repo": "h:" + "0" * 16}, False)}
    for name, (over, want) in cases.items():
        with h.wiring._mu:
            h.wiring.unseen_scores = {}
        _put(h, _entry(h, **{"items": n, **over}))
        assert h.wiring._may_reuse(h.repo_id, PIN, spec, {TREE}) is want, name
    assert h.wiring._may_reuse(h.repo_id, PIN, spec, set()) is False


def _big_entry(h, i: int, repo=None, pin=PIN) -> dict:
    """An entry with many unseen items (realistic for a large loop): about 0.3 MiB of JSON."""
    keys = [sha(f"big-{i}-{k}") for k in range(3000)]
    entry = {"key": W.unseen_key(repo or h.repo_id, pin, None, tree(100 + i), 1, "haiku", "haiku"),
             "run_id": "earlier-run", "version": 3, "score": 0.5, "items": {k: 0.123456789 for k in keys},
             "passes": {k: True for k in keys}, "stats": None, "at": float(i)}
    entry["seal"] = h.wiring._seal(entry)
    return entry


def test_the_store_stays_within_its_size_budget_at_load_and_the_state_file_stays_loadable(tmp_path):
    """Fix round 1 (E1): 200 entries of large loops would pass the launcher's 4 MiB state limit and lose every run's
    state at the next start; the store keeps the newest within its byte budget."""
    h = _lh(tmp_path)
    entries = [_big_entry(h, i) for i in range(12)]
    doc = {"format": W.STATE_FORMAT, "runs": [], "unseen_scores": {W.unseen_key_id(e["key"]): e for e in entries}}
    h.wiring.load(doc)
    kept = h.wiring.unseen_scores
    assert 0 < len(kept) < 12 and W._unseen_bytes(kept) <= W.UNSEEN_STORE_BYTES
    assert list(kept) == [W.unseen_key_id(e["key"]) for e in entries[-len(kept):]]  # the newest
    assert h.wiring.counts["unseen_dropped"] == 12 - len(kept)
    assert len(json.dumps(h.wiring.dump()).encode("utf-8")) < W.STATE_MAX_BYTES


def test_store_growth_across_several_repos_and_pins_drops_the_oldest_first(tmp_path, monkeypatch):
    h = _lh(tmp_path)
    repos = [h.repo_id, "h:" + "1" * 16, "h:" + "2" * 16]
    pins = [PIN, "d" * 64, "e" * 64]
    order = []
    for i in range(9):
        e = _big_entry(h, i, repo=repos[i % 3], pin=pins[(i // 3) % 3])
        _put(h, e)
        order.append(W.unseen_key_id(e["key"]))
    monkeypatch.setattr(W, "UNSEEN_STORE_BYTES", W._unseen_bytes({k: h.wiring.unseen_scores[k] for k in order[-4:]}))
    file = unseen8(BASE_RUNS)
    _store_from(h, _scored(file), file)  # a small new scoring: the oldest big ones go until it fits
    kept = list(h.wiring.unseen_scores)
    assert kept[-1] not in order and kept[:-1] == order[-len(kept) + 1:]
    assert W._unseen_bytes(h.wiring.unseen_scores) <= W.UNSEEN_STORE_BYTES


CEILING = W.CEILING_KEY


# --- the wiring, realistic (the D5 fixture loop cut to 4 unseen days, so the cap is 4) ----------------------------------
def _first_run(tmp_path, **over):
    from d5_fixture import d5_harness
    from loop_wiring_harness import small_unseen_harness
    h = small_unseen_harness(d5_harness, tmp_path)  # 5.2 FB: the template now has 12; these cases are about a cap of 4
    run = h.start_loop(iterations=1, **over)
    h.drive(run)
    if h.run(run).runner.pending_card() is not None:
        h.decide(run)
    h.settle(run)
    return h, run


def _commit(h, prepared):
    return h.wiring.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                            "signature": h.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"])})


def _setup_unseen(h, run_id) -> list:
    return [c for c in h.run(run_id).children.values() if c["split"] == "holdout" and ".setup." in f".{c['key']}"]


def _set_looks(h, run_id, holdout: int) -> str:
    key = f"{h.repo_id}:{h.run(run_id).meta['pin_hash']}"
    with h.wiring._mu:
        h.wiring.looks[key]["holdout"] = holdout
    return key


def test_two_runs_back_to_back_on_one_pin_the_second_reuses_and_has_room_for_one_more_try(tmp_path):
    h, first = _first_run(tmp_path)
    r1 = h.run(first)
    assert _setup_unseen(h, first) and r1.runner.s["reused"] is False
    stored = list(h.wiring.unseen_scores.values())
    # the start version (its setup) and the pick (scored on the unseen days) are both stored, from this run
    assert sorted(e["version"] for e in stored) == sorted({int(r1.runner.s["run"]["start"]["number"]),
                                                           *[c["number"] for c in r1.runner.s["candidates"]
                                                             if c["status"] == "carded"]})
    assert all(e["run_id"] == first and e["key"]["repeats"] == 1 and e["key"]["dataset"] is None for e in stored)
    looks = h.wiring._holdout_looks(h.repo_id, r1.meta["pin_hash"])
    assert looks == 2  # its setup's look and its try's
    lines = h.wiring.prepare(h.body(iterations=1))["summary"].split("\n")
    assert W.REUSE_WORDS in lines and SETUP_REUSES in lines
    assert ("Looks at the unseen questions: 2 of 4 used under this grader; room for 2 tries at 1 run per version.") in lines  # one more try than a setup that scores afresh (1)
    assert any(x.startswith("Setup, first: score version") and x.endswith("is reused from run 1") for x in lines)
    second = h.start_loop(iterations=2)
    h.drive(second)
    r2 = h.run(second)
    assert not _setup_unseen(h, second) and r2.runner.s["reused"] is True
    assert r2.runner.s["run"]["reuse"]["run_id"] == first
    feed = [f for f in r2.runner.s["feed"] if f["details"].get("baseline")]
    assert feed and feed[0]["details"]["baseline"] == "reused from run 1"
    # every unseen look the second run took was a try's (none for its setup), and the pin stays within its cap
    h.settle(second)
    tries = len([c for c in r2.children.values() if c["split"] == "holdout"])
    assert r2.runner.unseen_looks() == 2 + tries <= 4


def test_a_restart_between_storing_and_the_reuse_keeps_the_stored_scores(tmp_path):
    from loop_wiring_harness import LH
    h, first = _first_run(tmp_path)
    before = dict(h.wiring.unseen_scores)
    assert before
    h.wiring._save(None)
    h.launcher.close()
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    assert h2.wiring.unseen_scores == before and h2.wiring.counts["unseen_dropped"] == 0
    assert W.REUSE_WORDS in h2.wiring.prepare(h2.body(iterations=1))["summary"].split("\n")


def test_a_tampered_state_file_falls_back_to_scoring(tmp_path):
    from loop_wiring_harness import LH, state_doc
    h, first = _first_run(tmp_path)
    h.wiring._save(None)
    h.launcher.close()
    doc = state_doc(h)
    for entry in doc["loops"]["unseen_scores"].values():
        entry["score"] = entry["score"] - 0.25  # someone lowered the stored baselines (easier to beat)
    path = h.store_dir / launcher.LAUNCH_DIR / launcher.STATE_FILE
    path.write_text(json.dumps(doc), encoding="utf-8")
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    assert h2.wiring.unseen_scores == {} and h2.wiring.counts["unseen_dropped"] == len(doc["loops"]["unseen_scores"])
    lines = h2.wiring.prepare(h2.body(iterations=1))["summary"].split("\n")
    assert W.REUSE_WORDS not in lines and not [x for x in lines if "is reused from" in x]
    assert SETUP_REUSES not in lines and any(x.startswith("Looks at the unseen questions: ") for x in lines)


def test_a_dataset_change_under_the_pin_scores_the_setup_afresh(tmp_path):
    h, first = _first_run(tmp_path)
    pin_hash = h.run(first).meta["pin_hash"]
    h.wiring._dataset_seen(h.repo_id, pin_hash, loops.DatasetReport("export-2"), 0, None)
    second = h.start_loop(iterations=1)
    h.drive(second)
    assert _setup_unseen(h, second) and h.run(second).runner.s["reused"] is False


def test_other_repeats_score_the_setup_afresh(tmp_path, monkeypatch):
    h, first = _first_run(tmp_path)
    # (room for a setup and a try at R = 2: shape only. 5.2 DF-A: the lineage record floors the count, so lowering the
    # state's count no longer makes room; the cap is raised instead)
    monkeypatch.setattr(loop_gates, "unseen_cap", lambda n, override=None: 100)
    lines = h.wiring.prepare(h.body(iterations=1, repeats=2))["summary"].split("\n")
    assert W.REUSE_WORDS not in lines and SETUP_REUSES not in lines  # stored at R = 1 only


def test_a_promised_entry_gone_by_the_commit_refuses_it_and_the_next_summary_scores_afresh(tmp_path):
    h, first = _first_run(tmp_path)
    prepared = h.wiring.prepare(h.body(iterations=1))
    assert W.REUSE_WORDS in prepared["summary"].split("\n")
    with h.wiring._mu:
        h.wiring.unseen_scores.clear()
    with pytest.raises(launcher.LaunchError) as caught:
        _commit(h, prepared)
    assert caught.value.status == 409 and caught.value.message == W.REUSE_GONE and len(h.wiring.runs) == 1
    again = h.wiring.prepare(h.body(iterations=1))["summary"].split("\n")
    assert W.REUSE_WORDS not in again and SETUP_REUSES not in again


def test_an_entry_stored_again_after_the_summary_refuses_the_commit(tmp_path):
    """The commit reuses only the very entry the signed summary named (its seal), never a newer one under the key."""
    h, first = _first_run(tmp_path)
    prepared = h.wiring.prepare(h.body(iterations=1))
    assert W.REUSE_WORDS in prepared["summary"].split("\n")
    key_id = prepared and h.wiring._pending[prepared["launch_id"]].values["reuse_key"]
    with h.wiring._mu:
        entry = dict(h.wiring.unseen_scores[key_id], at=12345.0, score=0.99)
        entry["seal"] = h.wiring._seal(entry)  # (re-stored by the collector itself: a valid seal, another entry)
        h.wiring.unseen_scores[key_id] = entry
    with pytest.raises(launcher.LaunchError) as caught:
        _commit(h, prepared)
    assert caught.value.message == W.REUSE_GONE and len(h.wiring.runs) == 1


def test_a_summary_without_reuse_never_reuses_at_its_commit(tmp_path):
    h, first = _first_run(tmp_path)
    saved = dict(h.wiring.unseen_scores)
    with h.wiring._mu:
        h.wiring.unseen_scores.clear()
    prepared = h.wiring.prepare(h.body(iterations=1))
    with h.wiring._mu:
        h.wiring.unseen_scores.update(saved)  # stored again before the commit
    done = _commit(h, prepared)
    assert h.run(done["run_id"]).runner.s["run"]["reuse"] is None  # the signed summary said the setup scores


def test_the_options_hint_counts_a_reusable_start(tmp_path):
    h, first = _first_run(tmp_path)
    _set_looks(h, first, 3)  # one look left: enough for a try, not for a setup and a try
    (row,) = [r for r in h.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h.repo_id]
    assert row["problem"] is None
    with h.wiring._mu:
        h.wiring.unseen_scores.clear()
    (row,) = [r for r in h.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h.repo_id]
    assert row["problem"] == ("Not enough unseen looks left for another try (1 left; a launch (its setup and one try) "
                              "needs 2). Nothing was started.")


def test_the_four_question_template_with_three_repeats_launches_when_its_start_is_stored(tmp_path, monkeypatch):
    """FX1 'For the planner' 2: on the template's 4 unseen questions R = 3 could never launch (it needs 6). With the
    start version stored at R = 3 it needs 3: it launches, and its one try takes the pin to exactly the cap.
    Review 2 (a limit of the brief's premise): under the cap no R = 3 run on 4 items can store such an entry in the first
    place, so this state is built with the cap lifted; reuse helps in real use only where 2R already fits the cap.
    5.2 FB: the template has 12 unseen questions since 5.2 SX; this case runs on the fixture cut to the 4 it was written
    for (_first_run), so "the four-question template" is that shape, not today's template."""
    with monkeypatch.context() as lifted:  # the stored scores come from an earlier R = 3 run (cap lifted, shape only)
        lifted.setattr(loop_gates, "unseen_cap", lambda n, override=None: 100)
        h, first = _first_run(tmp_path, repeats=3)
    assert any(e["key"]["repeats"] == 3 for e in h.wiring.unseen_scores.values())
    _set_looks(h, first, 1)
    # (shape only: 5.2 DF-A's record proves the lifted run's looks, so its floor is set aside for this count)
    monkeypatch.setattr(h.wiring, "_record_looks", lambda repo_id, pin_hash: 0)
    saved = dict(h.wiring.unseen_scores)
    with h.wiring._mu:
        h.wiring.unseen_scores.clear()
    with pytest.raises(launcher.LaunchError) as caught:  # control: scoring afresh it can't
        h.wiring.prepare(h.body(iterations=1, repeats=3))
    assert caught.value.message.endswith("needs 6). Nothing was started.")
    with h.wiring._mu:
        h.wiring.unseen_scores.update(saved)
    prepared = h.wiring.prepare(h.body(iterations=1, repeats=3))
    lines = prepared["summary"].split("\n")
    assert W.REUSE_WORDS in lines and SETUP_REUSES in lines and ("Looks at the unseen questions: 1 of 4 used under this grader; room for 1 try at 3 "
                                       "runs per version.") in lines
    second = _commit(h, prepared)["run_id"]
    h.drive(second)
    r2 = h.run(second)
    assert not _setup_unseen(h, second) and r2.runner.s["reused"] is True
    assert r2.runner.unseen_looks() == 4 == r2.runner.unseen_cap()  # the try's 3 runs: exactly the cap


# --- fix round 9: the realistic shapes the first round lacked (a grader that reports its data version, several runs with
# a decision between tries, a restart mid-setup, a data change, R = 2) -------------------------------------------------
def _d6(tmp_path, monkeypatch, version):
    from d6_fixture import d6_harness, set_dataset
    monkeypatch.setattr(loop_gates, "unseen_cap", lambda n, override=None: 100)  # (looks across 4 runs; cap: FX1's tests)
    h = d6_harness(tmp_path)
    set_dataset(h, version)
    return h


def _restart(h):
    from loop_wiring_harness import LH
    env = dict(h.wiring.child_env_extra)
    h.wiring._save(None)
    h.launcher.close()
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    h2.wiring.child_env_extra = env
    return h2


def test_a_grader_that_reports_its_data_reuses_across_runs_until_the_data_changes(tmp_path, monkeypatch):
    """End to end on a grader that reports a dataset version, at R = 2: run 1 (two tries, a decision between them) stores
    its start version under V1 (segment 1); a restart; run 2's summary and setup reuse it; the data changes to V2; run 3
    was prepared on what the record knew (V1), so it promises a reuse, but its practice eval reports V2: the setup scores
    afresh, and that scoring is stored under V2 (segment 2)."""
    from core.agents import lineage
    from d6_fixture import CANARY_V1, CANARY_V2, set_dataset
    h = _d6(tmp_path, monkeypatch, CANARY_V1)
    first = h.start_loop(iterations=2, repeats=2)
    h.drive(first)
    if h.run(first).runner.pending_card() is not None:
        h.decide(first)  # (a decision between the tries)
    h.drive(first)
    h.settle(first)
    pin = h.run(first).meta["pin_hash"]
    start_no = int(h.run(first).runner.s["run"]["start"]["number"])
    v1 = lineage.dataset_hash(pin, CANARY_V1)
    stored = [e for e in h.wiring.unseen_scores.values() if e["version"] == start_no]
    assert stored and all(e["key"]["dataset"] == v1 and e["key"]["segment"] == 1 and e["key"]["repeats"] == 2
                          for e in stored)
    h = _restart(h)
    lines = h.wiring.prepare(h.body(iterations=1, repeats=2))["summary"].split("\n")
    assert W.REUSE_WORDS in lines
    runs_line = [x for x in lines if x.startswith("Runs per version: 2")]
    assert runs_line and "(the starting version's are reused)" in runs_line[0]  # fix round 8: agrees with the reuse line
    assert not [x for x in lines if "(the starting version too)" in x]
    second = h.start_loop(iterations=1, repeats=2)
    h.drive(second)
    r2 = h.run(second)
    assert not _setup_unseen(h, second) and r2.runner.s["reused"] is True
    h.settle(second)
    set_dataset(h, CANARY_V2)  # the data changes with no re-pin: only an eval sees it
    start3 = r2.runner.s["active"]
    third = h.start_loop(iterations=1, repeats=2)
    r3 = h.run(third)
    promised = r3.runner.s["run"]["reuse"] is not None
    h.drive(third)
    r3 = h.run(third)
    if promised:  # (the start it chose was stored under V1: the setup's own eval reports V2 and drops the reuse)
        assert any(f["text"].startswith("The data changed since the stored unseen scores were made")
                   for f in r3.runner.s["feed"])
    assert _setup_unseen(h, third) and r3.runner.s["reused"] is False
    v2 = lineage.dataset_hash(pin, CANARY_V2)
    assert any(e["key"]["dataset"] == v2 and e["key"]["segment"] == 2 and e["run_id"] == third
               for e in h.wiring.unseen_scores.values())
    assert start3 is not None


def test_a_restart_mid_setup_with_a_reuse_planned_still_reuses_and_takes_no_look(tmp_path, monkeypatch):
    from d6_fixture import CANARY_V1
    h = _d6(tmp_path, monkeypatch, CANARY_V1)
    first = h.start_loop(iterations=1)
    h.drive(first)
    h.settle(first)
    looks_before = h.wiring._holdout_looks(h.repo_id, h.run(first).meta["pin_hash"])
    second = h.start_loop(iterations=1)
    assert h.run(second).runner.s["run"]["reuse"] is not None
    h.drive(second, until=lambda: bool(h.run(second).children))  # the setup's first eval has started
    assert not h.run(second).runner.s["reused"]
    h = _restart(h)  # the collector stops mid-setup
    h.drive(second)
    r2 = h.run(second)
    assert r2.runner.s["reused"] is True and not _setup_unseen(h, second)
    tries = len([c for c in r2.children.values() if c["split"] == "holdout"])
    assert h.wiring._holdout_looks(h.repo_id, r2.meta["pin_hash"]) == looks_before + tries  # none for the setup
