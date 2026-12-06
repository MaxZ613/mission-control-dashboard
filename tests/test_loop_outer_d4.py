"""5.2 D4: the outer loop's pure rules and the runner's part (docs/briefs/s5-2-d4-outer-loop.md; plan §7).

Free ceiling checks (loop.json's `ceiling_checks`) run before any paid step and never stop a run; the fixed advice
(little room, plateaued, above / below the band) reuses D2's check-side noise rule, D2's check labels over the run's
plateau N and RG's headroom; the suggested moves come from one fixed list; the early noise band starts at version 0,
labelled "rough, from K re-runs", and gives way to the full bar at the first unseen judgement.
"""
from __future__ import annotations

import json
import math
import statistics

import pytest

from core.agents import loop_gates as G
from core.agents import loop_runner as lr
from core.agents import loops
from core.agents.loops import EvalFile, LoopError
from loop_runner_fakes import START, Sim, eval_file, loop_json, roundtrip, run_spec

CHECKS = ["copy_last_week", "rule_only"]


def free_file(score: float, *, calls: int = 0, cost: float = 0.0) -> EvalFile:
    """A free check's eval file: one run on the check items, no model call and no cost (unless told otherwise)."""
    made = eval_file("dev", score, cost=cost)
    return EvalFile("dev", made.runs, cost, calls, None)


def started(sim: Sim) -> list[lr.StartChild]:
    return sim.of(lr.StartChild)


# --- the spec ---------------------------------------------------------------------------------------------------------
def test_loop_json_may_list_one_to_four_free_checks_and_a_loop_without_them_has_none():
    assert loops.parse_loop_spec(loop_json(ceiling_checks=CHECKS).encode()).ceiling_checks == tuple(CHECKS)
    assert loops.parse_loop_spec(loop_json().encode()).ceiling_checks == ()
    assert "ceiling_checks" in loops.SPEC_OPTIONAL and loops.CEILING_MAX == 4


@pytest.mark.parametrize("bad", [[], ["a", "b", "c", "d", "e"], ["copy", "copy"], ["Copy last"], ["a/b"], [3], "copy",
                                 {"copy": 1}, ["x" * 41], ["_x"]])
def test_a_free_check_list_that_is_not_short_distinct_snake_case_names_is_refused(bad):
    with pytest.raises(LoopError, match="ceiling_checks"):
        loops.parse_loop_spec(loop_json(ceiling_checks=bad).encode())


# --- the free checks run first and never cost or stop anything ---------------------------------------------------------
def test_the_free_checks_run_first_free_and_with_no_look_before_any_paid_step():
    sim = Sim(loop_json(ceiling_checks=CHECKS))
    sim.tick()
    first = started(sim)[-1]
    assert (first.ceiling, first.split, first.repeat, first.version, first.commit) == \
        ("copy_last_week", "dev", 1, START["number"], START["commit"])
    assert sim.work["estimate"] == 0.0
    sim.end_eval(free_file(0.4))
    assert started(sim)[-1].ceiling == "rule_only"
    sim.end_eval(free_file(0.6))
    paid = started(sim)[-1]
    assert paid.ceiling is None and paid.split == "train"  # the first paid step comes only now
    assert [c.ceiling for c in started(sim)] == ["copy_last_week", "rule_only", None]
    assert sim.s["spent"] == 0.0 and sim.s["looks"][sim.s["run"]["pin_hash"]]["dev"] == 0  # free, and no look
    assert sim.s["ceilings"] == [{"check": 1, "status": "ok", "score": 0.4, "item_mean": pytest.approx(0.4)},
                                 {"check": 2, "status": "ok", "score": 0.6, "item_mean": pytest.approx(0.6)}]
    assert all(c["sample"] is False for c in sim.s["costs"])  # a free check never feeds a paid step's estimate


def test_a_loop_without_free_checks_starts_its_setup_as_before():
    sim = Sim()
    sim.tick()
    assert started(sim)[-1].ceiling is None and started(sim)[-1].split == "train"
    assert sim.work["key"].endswith(".setup.practice") and sim.work["ceiling"] is None
    sim.setup()
    view = lr.view_model(sim.runner)
    assert sim.s["ceilings"] == [] and view["chart"]["ceilings"] == []
    assert not any(a["sentence"] == "little_room" for a in view["story"]["advice"])


@pytest.mark.parametrize("ending,status", [
    (dict(file=free_file(0.5, calls=4, cost=0.0)), "not_free"),
    (dict(file=free_file(0.5, calls=0, cost=0.02)), "not_free"),
    (dict(file=None, outcome="error"), "failed"),
    (dict(file=None, outcome="no_file"), "failed"),
    (dict(file=None, outcome="grader_refused", message="Grader files changed."), "failed"),
    (dict(file=eval_file("dev", 0.5, runs=2), cost_usd=None), "failed"),  # a file of the wrong shape
])
def test_a_free_check_that_is_not_free_or_gives_no_result_is_recorded_and_the_setup_goes_on(ending, status):
    sim = Sim(loop_json(ceiling_checks=["copy_last_week"]))
    sim.tick()
    file = ending.pop("file")
    if file is not None and len(file.runs) != 1:  # the eval's run count is the work's, so give it whole
        sim.launch()
        sim.send(lr.EvalEnded(sim.work["key"], "ok", file))
    else:
        sim.end_eval(file, **ending)
    assert sim.s["ceilings"] == [{"check": 1, "status": status, "score": None, "item_mean": None}]
    assert sim.s["crashes"] == 0 and sim.s["phase"] == "setup" and started(sim)[-1].split == "train"
    assert not any(c["sample"] for c in sim.s["costs"])  # a free check that cost something never feeds an estimate
    sim.setup()
    assert sim.s["phase"] == "iterating"


def test_a_free_check_lost_twice_in_restarts_is_failed_not_a_crash():
    sim = Sim(loop_json(ceiling_checks=["copy_last_week"]))
    sim.tick()
    sim.launch()
    for _ in range(2):
        runner = roundtrip(sim.runner)  # the saved record, read back strictly (the free check's work with it)
        sim.runner = runner
        sim.out += runner.restarted([], sim.now, sim.slots)
        if sim.work is not None and sim.work["ceiling"] is not None:
            assert sim.work["started"] and sim.work["lost"] == 1
            sim.launch()
    assert sim.s["ceilings"] == [{"check": 1, "status": "failed", "score": None, "item_mean": None}]
    assert sim.s["crashes"] == 0 and sim.work["split"] == "train"


def test_the_saved_record_refuses_a_free_check_the_loop_does_not_name():
    sim = Sim(loop_json(ceiling_checks=CHECKS))
    sim.tick()
    record = sim.runner.record()
    for change in (lambda r: r["work"].update(ceiling="other_check"),
                   lambda r: r.update(ceilings=[{"check": 3, "status": "ok", "score": 1.0, "item_mean": 1.0}]),
                   lambda r: r.update(ceilings=[{"check": 1, "status": "ok", "score": None, "item_mean": None}]),
                   lambda r: r.update(ceilings=[{"check": 1, "status": "failed", "score": 1.0, "item_mean": 1.0}]),
                   lambda r: r.update(ceilings=[{"check": 1, "status": "failed", "score": None, "item_mean": None}] * 2)):
        bad = json.loads(json.dumps(record))
        change(bad)
        with pytest.raises(lr.RunnerError):
            lr.LoopRunner.load(bad)


def test_a_record_saved_before_d4_loads_with_no_free_checks():
    sim = Sim()
    sim.tick()
    record = sim.runner.record()
    del record["ceilings"], record["work"]["ceiling"]
    loaded = lr.LoopRunner.load(record)
    assert loaded.s["ceilings"] == [] and loaded.s["work"]["ceiling"] is None


# --- the advice rules (pure) -----------------------------------------------------------------------------------------
RERUNS = [0.50, 0.52, 0.54]  # sd 0.02, so the check-side bar is max(0.02, 2 * 0.02 * sqrt(1 + 1/3)) = 0.0462
BAR = max(0.02, 2 * statistics.stdev(RERUNS) * math.sqrt(1 + 1 / 3))


@pytest.mark.parametrize("best,room", [(0.52, True), (0.52 + BAR * 0.999, True), (0.52 + BAR * 1.001, False),
                                       (0.52 - BAR * 0.999, True), (0.52 - BAR * 1.001, False), (None, False)])
def test_little_room_holds_within_the_check_side_noise_of_the_best_free_check_and_not_beyond(best, room):
    assert G.little_room(0.52, best, RERUNS, reruns=3, margin=0.02, direction="max") is room
    if best is not None:  # one rule: exactly D2's check label between the two
        assert room == (G.check_label(best, 0.52, 3, RERUNS, margin=0.02, direction="max") == "within_noise")


def test_little_room_needs_both_numbers_and_judgeable_noise():
    assert G.little_room(None, 0.5, RERUNS, reruns=3, margin=0.02, direction="max") is False
    assert G.little_room(0.5, 0.5, [0.5], reruns=1, margin=0.02, direction="max") is False  # one re-run: no noise


def test_the_best_free_check_is_the_best_in_the_loop_direction():
    assert G.best_free_check([0.2, None, 0.6], "max") == 0.6
    assert G.best_free_check([0.2, None, 0.6], "min") == 0.2
    assert G.best_free_check([None], "max") is None and G.best_free_check([], "min") is None


@pytest.mark.parametrize("labels,n,fires", [
    (["within_noise"] * 3, 3, True),
    (["within_noise"] * 2, 3, False),  # fewer than N judged
    (["better", "within_noise", "within_noise", "within_noise"], 3, True),  # only the last N count
    (["within_noise", "better", "within_noise", "within_noise"], 3, False),
    (["within_noise", None, "within_noise", None, "within_noise"], 3, True),  # unjudged versions are skipped
    (["within_noise", "worse", "within_noise"], 3, False),
    (["within_noise"] * 4, 4, True), (["within_noise"] * 4, 5, False),
])
def test_plateaued_holds_for_the_last_n_judged_tries_within_noise_only(labels, n, fires):
    assert G.plateaued(labels, n) is fires


@pytest.mark.parametrize("share", [0.1, 0.29, 0.3, 0.5, 0.7, 0.71, 0.95])
@pytest.mark.parametrize("direction", ["max", "min"])
def test_above_and_below_the_band_are_rg_headroom_with_one_rule(share, direction):
    found = G.headroom([share] * 3, (0.3, 0.7), direction)
    side = G.band_side(found)
    assert side == (None if 0.3 <= share <= 0.7 else "above_band" if share > 0.7 else "below_band")
    if side is not None:  # the moves follow RG's state: on a min loop "above" is too hard
        assert G.advice_moves(side, found.state) == G.BAND_MOVES[found.state]
        assert found.state == ("little_room" if (share > 0.7) == (direction == "max") else "too_hard")


def test_every_suggested_move_is_from_the_fixed_list():
    assert G.MOVES == ("new_input", "more_data", "relabel_data", "harder_task", "stop")
    assert G.NEXT_ACTIONS == ("changed_input", "changed_data", "changed_task", "ran_again", "stopped", "nothing")
    for sentence in ("little_room", "plateaued"):
        assert set(G.advice_moves(sentence)) <= set(G.MOVES)
    for side in ("above_band", "below_band"):
        for state in ("little_room", "too_hard"):
            assert set(G.advice_moves(side, state)) <= set(G.MOVES)
    assert set(G.ADVICE) == {"little_room", "plateaued", "above_band", "below_band", "unseen_worn"}  # D6: worn
    # near the top: make the task harder or stop; too hard to show a gain: better input or data, never a harder task
    assert "harder_task" in G.BAND_MOVES["little_room"] and "harder_task" not in G.BAND_MOVES["too_hard"]
    assert set(G.BAND_MOVES["too_hard"]) == {"new_input", "relabel_data", "more_data"}


# --- the advice on a run ---------------------------------------------------------------------------------------------
def advice(sim: Sim) -> dict:
    return {a["sentence"]: a for a in lr.view_model(sim.runner)["story"]["advice"]}


def test_no_advice_before_the_noise_is_measured_or_when_no_rule_fires():
    sim = Sim(loop_json(ceiling_checks=["copy_last_week"]))
    sim.tick()
    assert advice(sim) == {}
    sim.end_eval(free_file(0.1))  # far below the start version: room enough
    sim.setup(dev=[[0.50] * 6, [0.52] * 6, [0.54] * 6])
    assert advice(sim) == {}


def test_little_room_shows_on_a_run_whose_free_check_is_as_good_as_its_start():
    sim = Sim(loop_json(ceiling_checks=CHECKS))
    sim.tick()
    sim.end_eval(free_file(0.1))
    sim.end_eval(free_file(0.53))
    sim.setup(dev=[[0.50] * 6, [0.52] * 6, [0.54] * 6])
    got = advice(sim)
    assert set(got) == {"little_room"}
    a = got["little_room"]
    assert a["text"] == "Little room: the starting version is within the noise of the best free check"
    assert a["numbers"] == {"start": 0.52, "best_free": 0.53} and a["moves"] == ["harder_task", "new_input", "stop"]
    assert a["id"] == lr.advice_id("run1", "little_room", a["numbers"]) and lr.ADVICE_ID_RX.fullmatch(a["id"])


def test_plateau_advice_names_the_runs_own_plateau_and_agrees_with_its_stop():
    sim = Sim(plateau=2)
    sim.setup(dev=0.5)
    for i in (1, 2):  # each scores exactly its parent's on the check items: within the noise, and turned down
        sim.tick()
        sim.candidate(i, dev=0.5)
    labels = [v["sim"]["check_label"] for k, v in sorted(sim.s["versions"].items(), key=lambda kv: int(kv[0]))
              if v["parent"] is not None]
    assert labels == ["within_noise", "within_noise"]  # D2's own labels
    got = advice(sim)
    assert got["plateaued"]["numbers"] == {"n": 2, "through_version": max(int(k) for k in sim.s["versions"])}
    assert got["plateaued"]["text"] == "Plateaued: the last 2 tries were all within noise on the check days"
    assert sim.s["stop_reason"] == "plateau"  # the same N stopped the run


def test_plateau_advice_does_not_fire_one_try_short_of_n():
    sim = Sim(plateau=3)
    sim.setup(dev=0.5)
    for i in (1, 2):
        sim.tick()
        sim.candidate(i, dev=0.5)
    assert "plateaued" not in advice(sim)


@pytest.mark.parametrize("dev,side", [(0.9, "above_band"), (0.1, "below_band"), (0.5, None), (0.7, None)])
def test_the_band_advice_and_the_headroom_line_agree(dev, side):
    sim = Sim()
    sim.setup(dev=dev)
    view = lr.view_model(sim.runner)
    bands = [a for a in view["story"]["advice"] if a["sentence"] in ("above_band", "below_band")]
    assert [a["sentence"] for a in bands] == ([side] if side else [])
    assert (view["headroom"]["state"] == "inside") == (side is None)  # RG's own line, the same rule
    if side:
        assert bands[0]["moves"] == list(G.BAND_MOVES[view["headroom"]["state"]])


def test_advice_ids_change_with_their_numbers_only():
    one = lr.advice_id("r", "plateaued", {"n": 2, "through_version": 7})
    assert one == lr.advice_id("r", "plateaued", {"through_version": 7, "n": 2})
    assert one != lr.advice_id("r", "plateaued", {"n": 2, "through_version": 8})
    assert one != lr.advice_id("r2", "plateaued", {"n": 2, "through_version": 7})
    assert one != lr.advice_id("r", "little_room", {"n": 2, "through_version": 7})


def test_advice_never_changes_the_run():
    sim = Sim(loop_json(ceiling_checks=CHECKS))
    sim.tick()
    sim.end_eval(free_file(0.52))
    sim.end_eval(free_file(0.1))
    sim.setup(dev=[[0.50] * 6, [0.52] * 6, [0.54] * 6])
    before = json.dumps(sim.runner.record(), sort_keys=True)
    for _ in range(3):
        lr.view_model(sim.runner)
        lr.advice_of(sim.runner)
    assert json.dumps(sim.runner.record(), sort_keys=True) == before


# --- the early noise band ----------------------------------------------------------------------------------------------
def test_the_rough_band_starts_at_version_zero_labelled_with_k_and_gives_way_to_the_full_bar():
    sim = Sim()
    assert lr.view_model(sim.runner)["chart"]["band"] is None  # nothing measured yet
    sim.setup(dev=[[0.50] * 6, [0.52] * 6, [0.54] * 6], holdout=0.5)
    view = lr.view_model(sim.runner)
    rough, gain = view["chart"]["rough_band"], view["gain"]
    assert view["chart"]["band"] == "rough" and view["chart"]["noise_band"] is None
    assert rough["label"] == "rough, from 3 re-runs" and rough["reruns"] == lr.K_RERUNS
    assert rough["version"] == START["number"] and rough["center"] == 0.5
    assert rough["half_width"] == gain["bar"] == G.smallest_visible_gain(
        [0.50, 0.52, 0.54], dev_items=6, unseen_items=4, margin=0.02)
    assert gain["rough"] is True and gain["caveat"] == "rough, from 3 re-runs"
    sim.tick()
    sim.candidate(1, dev=0.7)
    sim.holdout(0.75)  # the first unseen judgement: the gate's full bar
    view = lr.view_model(sim.runner)
    assert view["chart"]["band"] == "full" and view["chart"]["rough_band"] is None
    assert view["gain"]["rough"] is False and view["gain"]["caveat"] is None
    assert view["chart"]["noise_band"]["half_width"] >= rough["half_width"]  # the full bar adds the item spread


def test_the_rough_bands_k_comes_from_the_setup(monkeypatch):
    monkeypatch.setattr(lr, "K_RERUNS", 4)
    sim = Sim()
    sim.setup(dev=[[0.50] * 6, [0.52] * 6, [0.54] * 6, [0.51] * 6])
    view = lr.view_model(sim.runner)
    assert view["chart"]["rough_band"]["label"] == "rough, from 4 re-runs" == view["gain"]["caveat"]


def test_the_feed_names_free_checks_by_number_only():
    sim = Sim(loop_json(ceiling_checks=CHECKS))
    sim.tick()
    sim.end_eval(free_file(0.4))
    sim.end_eval(free_file(0.6, calls=2))
    texts = sim.feed()
    assert "Free check 1 of 2 scored 0.400 on check days (no AI, no cost)" in texts
    assert any(t.startswith("Free check 2 of 2 was not used") for t in texts)
    assert not any(name in t for t in texts for name in CHECKS)


def test_the_run_spec_still_refuses_bad_specs():
    with pytest.raises(lr.RunnerError):
        run_spec(loop_json(ceiling_checks=["Bad Name"]))
