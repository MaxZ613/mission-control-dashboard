"""Stage 5.1 RG: readable gains (docs/briefs/s5-rg-readable-gains.md).

The headroom band of loop.json and its check, the smallest visible gain (the noise floor's bar in plain numbers), repeats
per candidate R (x R in the eval, the cost estimate and cap and the look counter; R-averaged item scores in the noise
floor) and the paired gate with its exact sign test. Pure functions first, then the runner (C5a's fakes), then the
wiring (C5b's harness: real temp git repos and the loop template's fake model; no real model call anywhere).
"""

from __future__ import annotations

import json
import math
import statistics

import pytest

from core.agents import launcher, loop_runner as lr, loop_wiring, loops, schema
from core.agents import loop_gates
from core.agents.loops import EvalFile, EvalRun, ItemResult, LoopError
from loop_runner_fakes import PIN, START, T0, Sim, commit, eval_file, loop_json, roundtrip, run_spec, sha, tree

# --- loop.json: the headroom band ---------------------------------------------------------------------------------------------
BASE = {"name": "cal", "goal": "Plan my week like I would", "item_noun": "day", "primary": "accuracy",
        "direction": "max", "baseline": "initial", "splits": {"train": 3, "dev": 6, "holdout": 4}, "rung": "5B",
        "budgets": {}, "models": {"proposer": "sonnet", "eval": "haiku"}, "runs_candidate_code": False}


def spec_with(**over) -> loops.LoopSpec:
    return loops.parse_loop_spec(json.dumps({**BASE, **over}).encode())


def test_headroom_absent_is_the_default_band_and_existing_loops_parse_unchanged():
    assert spec_with().headroom == (0.3, 0.7) == loops.HEADROOM_DEFAULT
    template = (loops.Path(__file__).resolve().parent.parent / "loop-template" / "loop.json").read_bytes()
    assert loops.parse_loop_spec(template).headroom == (0.3, 0.7)


@pytest.mark.parametrize("band, want", [([0.2, 0.9], (0.2, 0.9)), ([0, 1], (0.0, 1.0)), ([0.0, 0.01], (0.0, 0.01))])
def test_headroom_good_values(band, want):
    got = spec_with(headroom=band).headroom
    assert got == want and all(type(v) is float for v in got)


@pytest.mark.parametrize("band", [[0.3], [0.3, 0.5, 0.7], ["0.3", "0.7"], [-0.1, 0.5], [0.3, 1.2], [0.7, 0.3],
                                  [0.5, 0.5], [True, 0.7], [False, 0.7], [0.3, True], [0.3, None], {"low": 0.3, "high": 0.7}, "0.3-0.7", [], 0.5])
def test_headroom_bad_shapes_are_refused_in_one_plain_sentence(band):
    with pytest.raises(LoopError) as refused:
        spec_with(headroom=band)
    assert str(refused.value) == "The loop's headroom is not two numbers from 0 to 1, the lower one first."


HEADROOM_REFUSED = "The loop's headroom is not two numbers from 0 to 1, the lower one first."


@pytest.mark.parametrize("text, message", [("[NaN, 0.7]", "loop.json is not valid JSON."),
                                           ("[0.3, Infinity]", "loop.json is not valid JSON."),
                                           ("[0.3, 1e999]", HEADROOM_REFUSED),
                                           ("[0, " + "1" + "0" * 400 + "]", HEADROOM_REFUSED)])  # review 2 L4
def test_headroom_nan_infinity_and_huge_numbers_are_refused(text, message):
    raw = json.dumps({**BASE, "headroom": "X"}).replace('"X"', text).encode()
    with pytest.raises(LoopError) as refused:
        loops.parse_loop_spec(raw)
    assert str(refused.value) == message


def test_a_huge_integer_budget_is_refused_in_a_plain_sentence():
    """RG review 2 L4: math.isfinite(10 ** 400) raised OverflowError out of parse_loop_spec."""
    with pytest.raises(LoopError) as refused:
        spec_with(budgets={"fixed_margin": 10 ** 400})
    assert str(refused.value).startswith("The loop's budget fixed_margin is not a number from ")
    assert loops._is_num(10 ** 400, 0, 1) is False and loops._is_num(-(10 ** 400), -1, 1) is False


# --- the headroom check -------------------------------------------------------------------------------------------------------
BAND = (0.25, 0.75)  # exact in binary, so the edges are exact


@pytest.mark.parametrize("means, state", [([0.1] * 3, "too_hard"), ([0.5] * 3, "inside"), ([0.9] * 3, "little_room"),
                                          ([0.25] * 3, "inside"), ([0.75] * 3, "inside"),
                                          ([0.2499] * 3, "too_hard"), ([0.7501] * 3, "little_room"),
                                          ([1.0] * 3, "little_room"), ([0.0] * 3, "too_hard")])
def test_headroom_under_inside_and_over_the_band_with_its_edges_inside(means, state):
    found = loop_gates.headroom(means, BAND, "max")
    assert found.state == state and found.share == statistics.fmean(means) and (found.low, found.high) == BAND


def test_headroom_is_the_mean_over_the_reruns_and_swaps_sides_on_a_min_loop():
    assert loop_gates.headroom([0.7, 0.8, 0.9], BAND, "max").share == pytest.approx(0.8)
    assert loop_gates.headroom([0.7, 0.8, 0.9], BAND, "max").state == "little_room"
    assert loop_gates.headroom([0.9] * 3, BAND, "min").state == "too_hard"  # lower is better: 90% is far from the best
    assert loop_gates.headroom([0.1] * 3, BAND, "min").state == "little_room"
    assert loop_gates.headroom([0.5] * 3, BAND, "min").state == "inside"


def test_headroom_says_nothing_for_a_score_that_is_not_a_share_and_refuses_bad_input():
    assert loop_gates.headroom([], BAND, "max") is None
    assert loop_gates.headroom([1.5, 1.5], BAND, "max") is None and loop_gates.headroom([-0.2], BAND, "max") is None
    for bad in (dict(band=(0.7, 0.3)), dict(band=(0.3,)), dict(direction="up")):
        with pytest.raises(LoopError):
            loop_gates.headroom([0.5], bad.get("band", BAND), bad.get("direction", "max"))
    with pytest.raises(LoopError):
        loop_gates.headroom([float("nan")], BAND, "max")


# --- the sign test and the paired gate -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("positives, n, p", [(5, 5, 0.03125), (4, 4, 0.0625), (6, 9, 130 / 512), (8, 10, 56 / 1024),
                                             (0, 7, 1.0), (0, 0, 1.0), (1, 1, 0.5), (6, 6, 1 / 64),
                                             (6, 10, 386 / 1024), (7, 8, 9 / 256)])
def test_sign_test_p_against_hand_computed_values(positives, n, p):
    assert loop_gates.sign_test_p(positives, n) == pytest.approx(p, abs=1e-15)


def test_sign_test_p_is_exact_for_large_n_and_refuses_bad_counts():
    assert loop_gates.sign_test_p(3000, 5000) == pytest.approx(
        sum(math.comb(5000, k) for k in range(3000, 5001)) / 2 ** 5000, rel=1e-12)
    assert 0 < loop_gates.sign_test_p(3000, 5000) < 1e-40
    for positives, n in ((6, 5), (-1, 5), (True, 5), (2, 5001), (1.0, 3)):
        with pytest.raises(LoopError):
            loop_gates.sign_test_p(positives, n)


KEYS = [sha(f"unseen{i}") for i in range(12)]


def scores(*values) -> dict[str, float]:
    return dict(zip(KEYS, values))


def paired(parent, candidate, noise=True, direction="max"):
    return loop_gates.gate_paired(parent, candidate, noise_floor_passed=noise, direction=direction, noun="day",
                             noun_plural="days")


def test_paired_passes_on_a_consistent_gain_with_its_numbers():
    got = paired(scores(*[0.5] * 6), scores(*[0.6] * 6))
    assert got.passed and got.gate == "paired"
    assert got.reason == "Better on 6 of 6 changed days (chance alone would do this 1.6% of the time; 5% or less needed)"
    assert got.numbers == {"mean_diff": pytest.approx(0.1), "better": 6, "worse": 0, "ties": 0, "changed": 6,
                           "items": 6, "p": 1 / 64}


def test_paired_exactly_five_changed_is_enough():
    got = paired(scores(*[0.5] * 5), scores(*[0.6] * 5))
    assert got.passed and got.numbers["p"] == 0.03125


def test_paired_mean_not_above_zero_fails_even_when_the_sign_test_would_pass():
    # 7 tiny gains and one big loss: the sign test says 7 of 8 (p 0.035), the mean says worse
    got = paired(scores(*[0.5] * 8), scores(*[0.51] * 7, 0.0))
    assert not got.passed and got.reason == "Not better on average (-0.054 per day)"
    zero = paired(scores(*[0.5] * 6), scores(0.6, 0.4, 0.6, 0.4, 0.6, 0.4))
    assert not zero.passed and zero.reason.startswith("Not better on average")


def test_paired_needs_the_noise_floor_to_have_passed():
    got = paired(scores(*[0.5] * 6), scores(*[0.6] * 6), noise=False)
    assert not got.passed and got.reason == "Better on average (+0.100 per day), but within the noise"
    assert not paired(scores(*[0.5] * 6), scores(*[0.6] * 6), noise=None).passed  # only a real True passes


def test_paired_sign_test_failed():
    # 6 better by 0.2, 3 worse by 0.05: better on average, but 6 of 9 is what chance does a quarter of the time
    got = paired(scores(*[0.5] * 9), scores(*[0.7] * 6, *[0.45] * 3))
    assert not got.passed and got.numbers["p"] == pytest.approx(130 / 512)
    assert got.reason == ("Not better on enough days: 6 of 9 changed ones (chance alone would do this 25.4% of the time; "
                          "5% or less needed)")


def test_paired_all_ties_fail():
    got = paired(scores(*[0.5] * 8), scores(*[0.5] * 8))
    assert not got.passed and got.reason == "All ties: no day scored differently" and got.numbers["changed"] == 0


def test_paired_ties_are_dropped_from_the_sign_test():
    # 6 better and 4 ties: n = 6 (p 1/64, a pass); counting the ties would make it 6 of 10 (p 0.38, a fail)
    got = paired(scores(*[0.5] * 10), scores(*[0.6] * 6, *[0.5] * 4))
    assert got.passed and got.numbers["ties"] == 4 and got.numbers["changed"] == 6 and got.numbers["p"] == 1 / 64


def test_paired_float_pseudo_ties_are_ties():
    """RG review 2 L1: R = 3 runs in 0.1 steps: (0, 0, 0.3) and (0, 0.1, 0.2) both average 0.1, but in floats the
    difference is 2.8e-17, which an exact d > 0 counted as better."""
    parent_item = statistics.fmean([0.0, 0.0, 0.3])
    cand_item = statistics.fmean([0.0, 0.1, 0.2])
    assert cand_item - parent_item != 0 and abs(cand_item - parent_item) < 1e-15  # the float error is real
    # 4 real gains and the pseudo-tie: counted as a fifth gain it would pass (5 of 5, p 3.1%); as a tie, too few
    got = paired(scores(*[0.5] * 4, parent_item), scores(*[0.7] * 4, cand_item))
    assert not got.passed and got.reason == "Only 4 days changed between versions; at least 5 must change to tell it from luck"
    assert (got.numbers["better"], got.numbers["ties"], got.numbers["changed"]) == (4, 1, 4)
    # only pseudo-ties: all ties, not a gain
    only = paired(scores(*[parent_item] * 6), scores(*[cand_item] * 6))
    assert only.reason == "All ties: no day scored differently" and only.numbers["mean_diff"] == 0
    # a real difference just over the tolerance still counts
    tiny = paired(scores(*[0.5] * 5), scores(*[0.5 + 1e-6] * 5))
    assert tiny.numbers["better"] == 5


def test_paired_a_mean_that_is_only_float_error_is_not_better():
    # +0.1 and -0.1 on 0.1-step scores: the mean is ~1e-17, not a gain
    got = paired(scores(0.0, 0.3, *[0.5] * 4), scores(0.1, 0.2, *[0.5] * 4))
    assert abs(statistics.fmean([0.1 - 0.0, 0.2 - 0.3])) > 0  # the float error the tolerance absorbs
    assert not got.passed and got.reason.startswith("Not better on average")


def test_paired_fewer_than_five_changed_can_never_pass():
    got = paired(scores(*[0.5] * 10), scores(*[0.9] * 4, *[0.5] * 6))
    assert not got.passed and got.reason == "Only 4 days changed between versions; at least 5 must change to tell it from luck" and "p" not in got.numbers


def test_paired_follows_the_direction_and_refuses_other_items():
    assert paired(scores(*[0.6] * 6), scores(*[0.5] * 6), direction="min").passed
    assert not paired(scores(*[0.5] * 6), scores(*[0.6] * 6), direction="min").passed
    odd = paired(scores(0.5, 0.5), {KEYS[0]: 0.6, KEYS[5]: 0.6})
    assert not odd.passed and odd.reason == "Could not judge: the two versions were scored on different items"
    assert paired({}, {}).reason.startswith("Could not judge")
    bad = paired(scores(0.5, 0.5), scores(0.5, float("nan")))
    assert not bad.passed and bad.reason.startswith("Could not judge")


def test_paired_sits_right_after_the_noise_floor_and_its_codes_are_in_the_schema():
    order = loop_gates.GATE_ORDER
    assert order.index("paired") == order.index("noise_floor") + 1 and order[-3] == "item_check"  # (5.2 D5: then the
    # cost and quality rule and the slice guard)
    assert "paired" in lr.GATE_NAMES and lr.GATE_NAMES <= schema.LOOP_GATES | {"user"}
    assert lr.REASON_LABELS <= schema.LOOP_REASONS  # every label the runner emits passes the event schema
    for result, code in ((paired(scores(*[0.5] * 6), scores(*[0.6] * 6), noise=False), "within_noise"),
                         (paired(scores(*[0.5] * 8), scores(*[0.5] * 8)), "all_ties"),
                         (paired(scores(*[0.5] * 10), scores(*[0.9] * 4, *[0.5] * 6)), "too_few_changed"),
                         (paired(scores(*[0.5] * 9), scores(*[0.7] * 6, *[0.45] * 3)), "not_on_enough_items"),
                         (paired(scores(*[0.5] * 8), scores(*[0.51] * 7, 0.0)), "not_better"),
                         (paired({}, {}), "could_not_judge")):
        assert lr.reason_code(result) == code, result.reason


# --- R in the noise floor and the smallest visible gain ----------------------------------------------------------------------
def test_the_noise_floor_uses_the_sigma_of_r_averaged_items():
    parent = scores(*[0.5, 0.6, 0.4, 0.5, 0.55, 0.45])
    cand = scores(*[0.6, 0.62, 0.5, 0.58, 0.6, 0.5])
    reruns = [0.5, 0.56, 0.44]
    one = loop_gates.noise_floor(parent, cand, reruns, dev_items=10, margin=0.02, direction="max")
    three = loop_gates.noise_floor(parent, cand, reruns, dev_items=10, margin=0.02, direction="max", repeats=3)
    assert three.se_items == one.se_items and three.sigma_run == one.sigma_run and three.repeats == 3
    assert three.sigma_scaled == pytest.approx(one.sigma_scaled / math.sqrt(3))
    assert three.sigma_scaled == pytest.approx(statistics.stdev(reruns) * math.sqrt(10 / 6) / math.sqrt(3))
    assert three.sigma == pytest.approx(math.sqrt(one.se_items ** 2 + 2 * three.sigma_scaled ** 2))
    assert three.bar < one.bar
    gate = loop_gates.gate_noise_floor(parent, cand, reruns, dev_items=10, margin=0.02, direction="max", repeats=2)
    assert gate.numbers["repeats"] == 2
    for bad in (0, 4, True, 1.5):
        with pytest.raises(LoopError):
            loop_gates.noise_floor(parent, cand, reruns, dev_items=10, margin=0.02, direction="max", repeats=bad)


def test_smallest_visible_gain_margin_bound_and_sigma_bound():
    assert loop_gates.smallest_visible_gain([0.5, 0.5, 0.5], dev_items=20, unseen_items=12, margin=0.02) == 0.02
    spread = [0.5, 0.6, 0.7]  # sd 0.1
    want = 2 * math.sqrt(2) * 0.1 * math.sqrt(20 / 12)
    assert loop_gates.smallest_visible_gain(spread, dev_items=20, unseen_items=12, margin=0.02) == pytest.approx(want)
    assert loop_gates.smallest_visible_gain(spread, dev_items=20, unseen_items=12, margin=0.02, repeats=3) \
        == pytest.approx(want / math.sqrt(3))
    for bad in (dict(dev_reruns=[0.5]), dict(margin=0), dict(unseen_items=0), dict(repeats=4)):
        args = dict(dev_reruns=spread, dev_items=20, unseen_items=12, margin=0.02, repeats=1)
        args.update(bad)
        with pytest.raises(LoopError):
            loop_gates.smallest_visible_gain(args.pop("dev_reruns"), **args)


def test_smallest_visible_gain_is_the_gates_own_bar_when_the_items_move_together():
    # a candidate that moves every unseen item by the same amount has SE_items = 0: the bar is exactly the estimate
    parent = scores(*[0.4, 0.5, 0.6, 0.5, 0.45, 0.55])
    cand = {k: v + 0.1 for k, v in parent.items()}
    reruns = [0.5, 0.58, 0.42]
    for repeats in (1, 2, 3):
        bar = loop_gates.noise_floor(parent, cand, reruns, dev_items=9, margin=0.02, direction="max", repeats=repeats).bar
        assert loop_gates.smallest_visible_gain(reruns, dev_items=9, unseen_items=6, margin=0.02, repeats=repeats) \
            == pytest.approx(bar)
    # and never above it otherwise (SE_items only adds)
    noisy = dict(zip(KEYS, [0.55, 0.62, 0.61, 0.52, 0.47, 0.70]))
    bar = loop_gates.noise_floor(parent, noisy, reruns, dev_items=9, margin=0.02, direction="max").bar
    assert loop_gates.smallest_visible_gain(reruns, dev_items=9, unseen_items=6, margin=0.02) < bar


# --- the runner: repeats ---------------------------------------------------------------------------------------------------------
N8 = {"train": 3, "dev": 6, "holdout": 8}
ITEMS8 = {s: [sha(f"rg{s}{i}") for i in range(n)] for s, n in N8.items()}
EST = {"propose": 0.30, "eval:train": 0.01, "eval:dev": 0.01, "eval:holdout": 0.01}


def rfile(split: str, rows, *, cost: float = 0.01, checks=None) -> EvalFile:
    """`rows`: one list of item scores per run (or one number for every item, one run)."""
    keys = ITEMS8[split]
    if not isinstance(rows, list):
        rows = [[rows] * len(keys)]
    runs = []
    for row in rows:
        items = {k: ItemResult(float(v), v >= 0.5) for k, v in zip(keys, row)}
        runs.append(EvalRun({"accuracy": statistics.fmean(row)}, items, dict(checks or {}), {}))
    return EvalFile(split, tuple(runs), cost, 1, None)


class RSim(Sim):
    def __init__(self, repeats=1, rung="5A", headroom=None, look_limits=None, **over):
        extra = {} if headroom is None else {"headroom": headroom}
        if look_limits is not None:  # 5.2 FX1: the unseen-look cap is D6's fresh-set number (8 here, by default)
            extra["look_limits"] = look_limits
        super().__init__(loop_json(splits=dict(N8), rung=rung, **extra), repeats=repeats,
                         first_estimates=dict(over.pop("first_estimates", EST)), **over)

    def setup8(self, dev=None, unseen=None, cost=0.01):
        r = self.s["run"]["repeats"]
        if self.s["phase"] == "new":
            self.tick()
        self.end_eval(rfile("train", 0.5))
        self.end_eval(rfile("dev", dev or [[0.5] * 6, [0.52] * 6, [0.48] * 6]))
        self.end_eval(rfile("holdout", unseen or [[0.5] * 8] * r, cost=cost))

    def try8(self, i: int, unseen_rows, cost=0.01):
        self.end_proposer(i)
        self.gates(tree(i))
        self.end_eval(rfile("train", 0.6))
        self.end_eval(rfile("dev", 0.6))
        assert self.cand_status() == "holdout", self.cand_status()
        return self.end_eval(rfile("holdout", unseen_rows, cost=cost))


def starts(sim: Sim, split: str) -> list[lr.StartChild]:
    return [c for c in sim.of(lr.StartChild) if c.split == split]


def test_repeats_one_to_three_are_accepted_and_others_refused():
    for r in (1, 2, 3):
        assert run_spec(repeats=r)["repeats"] == r
    assert run_spec()["repeats"] == 1
    for bad in (0, 4, -1, True, 1.0, "2", None):
        with pytest.raises(lr.RunnerError):
            run_spec(repeats=bad)


def test_a_record_saved_before_repeats_loads_as_one_run_and_r_survives_a_roundtrip():
    sim = RSim(repeats=3)
    sim.setup8()
    old = sim.runner.record()
    assert old["run"]["repeats"] == 3 and roundtrip(sim.runner).s["run"]["repeats"] == 3
    del old["run"]["repeats"]
    assert lr.LoopRunner.load(old).s["run"]["repeats"] == 1
    old["run"]["repeats"] = 4
    with pytest.raises(lr.RunnerError):
        lr.LoopRunner.load(old)


def test_the_start_version_and_every_candidate_are_scored_r_times_on_unseen_items_only():
    sim = RSim(repeats=3)
    sim.setup8()
    assert [c.repeat for c in starts(sim, "holdout")] == [3]
    assert [c.repeat for c in starts(sim, "dev")] == [lr.K_RERUNS] and [c.repeat for c in starts(sim, "train")] == [1]
    sim.try8(1, [[0.6] * 8] * 3)
    assert [c.repeat for c in starts(sim, "holdout")] == [3, 3]
    assert [c.repeat for c in starts(sim, "train")] == [1, 1] and [c.repeat for c in starts(sim, "dev")] == [3, 1]


def test_each_unseen_item_is_its_mean_over_the_r_runs():
    sim = RSim(repeats=3)
    rows = [[0.2, 0.5, 0.8, 0.5, 0.5, 0.5, 0.5, 0.5], [0.4, 0.5, 0.6, 0.5, 0.5, 0.5, 0.5, 0.5],
            [0.3, 0.5, 0.7, 0.5, 0.5, 0.5, 0.5, 0.5]]
    sim.setup8(unseen=rows)
    start = sim.s["versions"][str(START["number"])]
    assert start["holdout_items"][ITEMS8["holdout"][0]] == pytest.approx(0.3)
    assert start["holdout_items"][ITEMS8["holdout"][2]] == pytest.approx(0.7)
    assert start["scores"]["holdout"] == pytest.approx(statistics.fmean(statistics.fmean(r) for r in rows))
    sim.try8(1, [[0.9] * 8, [0.6] * 8, [0.6] * 8])  # first run 0.9, mean 0.7 (a first-run bug shows)
    cand = sim.s["versions"][str(START["number"] + 1)]
    assert cand["scores"]["holdout"] == pytest.approx(0.7)
    assert all(v == pytest.approx(0.7) for v in cand["holdout_items"].values())
    assert any("(average of 3 runs)" in text for text in sim.feed())


def test_the_look_counter_counts_r_looks_per_candidate():
    sim = RSim(repeats=3)
    sim.setup8()
    looks = sim.s["looks"][PIN]
    assert looks == {"train": 1, "dev": 1, "holdout": 3}  # the K check re-runs stay one look, as before
    sim.try8(1, [[0.6] * 8] * 3)
    assert sim.s["looks"][PIN]["holdout"] == 6
    view = lr.view_model(sim.runner)
    assert view["looks"]["unseen"] == 6 and view["card"]["unseen_looks"] == 6
    one = RSim(repeats=1)
    one.setup8()
    one.try8(1, [[0.6] * 8])
    assert one.s["looks"][PIN]["holdout"] == 2


def test_the_cost_estimate_and_the_cap_count_r():
    # the unseen items cost $1 a run: with R = 3 the setup's unseen step alone ($3) passes a $2.50 cap; with R = 1 not
    est = {**EST, "eval:holdout": 1.0}
    three = RSim(repeats=3, first_estimates=est, cost_cap_usd=2.5)
    three.tick()
    three.end_eval(rfile("train", 0.5))
    three.end_eval(rfile("dev", [[0.5] * 6] * 3))
    assert three.s["phase"] == "stopped" and three.s["stop_reason"] == "cost_cap"
    assert not starts(three, "holdout")
    one = RSim(repeats=1, first_estimates=est, cost_cap_usd=2.5)
    one.tick()
    one.end_eval(rfile("train", 0.5))
    one.end_eval(rfile("dev", [[0.5] * 6] * 3))
    assert one.s["phase"] == "setup" and one.work["split"] == "holdout" and one.work["estimate"] == 1.0


def test_a_candidates_unseen_estimate_is_r_times_the_per_run_median():
    sim = RSim(repeats=3)
    sim.setup8(cost=0.3)  # $0.30 for 3 runs: $0.10 a run
    sim.end_proposer(1)
    sim.gates(tree(1))
    sim.end_eval(rfile("train", 0.6))
    sim.end_eval(rfile("dev", 0.6))
    assert sim.work["split"] == "holdout" and sim.work["units"] == 3
    assert sim.work["estimate"] == pytest.approx(0.3) == sim.runner.estimate("eval:holdout", 3)


def test_the_paired_gate_never_runs_with_one_run():
    # 4 changed items out of 8: the paired gate would refuse this, but with R = 1 nothing changes
    sim = RSim(repeats=1)
    sim.setup8(dev=[[0.5] * 6] * 3)
    sim.try8(1, [[0.9] * 4 + [0.5] * 4])
    card = sim.card()
    assert card is not None and [g["gate"] for g in card["gates"]][-3:] == ["hard_checks", "noise_floor", "cost_quality"]
    assert not any(g["gate"] == "paired" for g in card["gates"])


def test_with_repeats_the_paired_gate_runs_after_the_noise_floor_and_can_turn_down():
    sim = RSim(repeats=3, look_limits={"warn": 10, "fresh_set": 20})  # (3 x 3 looks pass the 8 days' cap: FX1)
    sim.setup8(dev=[[0.5] * 6] * 3)
    sim.try8(1, [[0.9] * 4 + [0.5] * 4] * 3)  # beats the noise floor on 4 changed items: too few to tell
    version = sim.s["versions"][str(START["number"] + 1)]
    assert version["status"] == "turned_down" and version["gate"]["gate"] == "paired"
    assert version["gate"]["code"] == "too_few_changed" and sim.card() is None
    assert [g["gate"] for g in version["lines"]][-2:] == ["noise_floor", "paired"]
    rejected = [e for e in sim.events("harness.rejected") if e.fields["gate"] == "paired"]
    assert rejected and rejected[-1].fields["reason"] == "too_few_changed"
    assert (f"Version {START['number'] + 1} rejected by the rules: only 4 days changed between versions; at least 5 "
            "must change to tell it from luck") in sim.feed()
    sim.try8(2, [[0.7] * 8] * 3)  # better on every unseen item: a card, with the paired line before the end
    card = sim.card()
    assert card is not None
    gates = [g["gate"] for g in card["gates"]]
    assert gates.index("paired") == gates.index("noise_floor") + 1


def test_the_runner_judges_with_the_noise_floor_for_r_averaged_items():
    sim = RSim(repeats=3)
    sim.setup8(dev=[[0.5] * 6, [0.6] * 6, [0.4] * 6])
    sim.try8(1, [[0.75] * 8] * 3)
    judged = sim.s["versions"][str(START["number"] + 1)]["judgement"]
    parent = sim.s["versions"][str(START["number"])]["holdout_items"]
    cand = sim.s["versions"][str(START["number"] + 1)]["holdout_items"]
    want = loop_gates.noise_floor(parent, cand, [0.5, 0.6, 0.4], dev_items=6, margin=0.02, direction="max", repeats=3)
    assert judged["bar"] == pytest.approx(want.bar) and want.bar < loop_gates.noise_floor(
        parent, cand, [0.5, 0.6, 0.4], dev_items=6, margin=0.02, direction="max").bar


# --- the view: headroom, smallest visible gain, repeats ---------------------------------------------------------------------
def test_the_views_headroom_comes_from_the_check_reruns_with_partial_credit():
    sim = RSim(repeats=1)
    assert lr.view_model(sim.runner)["headroom"] is None  # not known before the check re-runs
    sim.tick()
    sim.end_eval(rfile("train", 0.5))
    # partial credit: every item 0.4 of a point (and "passed" by the grader's own rule), so the share is 40%, not 100%
    passes = rfile("dev", [[0.4] * 6] * 3)
    passed = EvalFile("dev", tuple(EvalRun(r.metrics, {k: ItemResult(0.4, True) for k in r.items}, {}, {})
                                   for r in passes.runs), 0.01, 1, None)
    sim.end_eval(passed)
    h = lr.view_model(sim.runner)["headroom"]
    assert h == {"share": pytest.approx(0.4), "low": 0.3, "high": 0.7, "state": "inside", "version": START["number"],
                 "baseline": True, "direction": "max"}


@pytest.mark.parametrize("dev, state", [(0.1, "too_hard"), (0.95, "little_room"), (0.5, "inside")])
def test_the_views_headroom_states_and_the_unseen_items_do_not_move_it(dev, state):
    views = []
    for unseen in (0.0, 1.0):  # a change on the unseen items only: the headroom stays put
        sim = RSim(repeats=1)
        sim.setup8(dev=[[dev] * 6] * 3, unseen=[[unseen] * 8])
        views.append(lr.view_model(sim.runner)["headroom"])
    assert views[0] == views[1] and views[0]["state"] == state and views[0]["share"] == pytest.approx(dev)


def test_the_views_headroom_uses_the_loops_own_band():
    sim = RSim(repeats=1, headroom=[0.1, 0.2])
    sim.setup8(dev=[[0.5] * 6] * 3)
    h = lr.view_model(sim.runner)["headroom"]
    assert (h["low"], h["high"], h["state"]) == (0.1, 0.2, "little_room")


def test_the_views_smallest_visible_gain_before_and_after_a_judgement():
    sim = RSim(repeats=3)
    gain = lr.view_model(sim.runner)["gain"]
    assert gain["bar"] is None and gain["source"] is None and gain["margin"] == 0.02 and gain["reruns"] == 3
    assert (gain["check_items"], gain["unseen_items"], gain["repeats"]) == (6, 8, 3)
    sim.setup8(dev=[[0.5] * 6, [0.6] * 6, [0.4] * 6])
    gain = lr.view_model(sim.runner)["gain"]
    want = loop_gates.smallest_visible_gain([0.5, 0.6, 0.4], dev_items=6, unseen_items=8, margin=0.02, repeats=3)
    assert gain["source"] == "first_estimate" and gain["bar"] == pytest.approx(want) and gain["points"] is True
    sim.try8(1, [[0.8] * 8] * 3)
    gain = lr.view_model(sim.runner)["gain"]
    assert gain["source"] == "judged" and gain["bar"] == sim.s["last_bar"] == sim.card()["bar"]


def test_the_gain_is_not_in_points_for_scores_outside_0_to_1():
    sim = RSim(repeats=1)
    sim.setup8(dev=[[2.0] * 6, [2.5] * 6, [3.0] * 6])
    view = lr.view_model(sim.runner)
    assert view["gain"]["points"] is False and view["headroom"] is None


def test_the_views_repeats_and_what_they_cost():
    sim = RSim(repeats=3)
    sim.setup8(cost=0.3)
    sim.try8(1, [[0.8] * 8] * 3, cost=0.3)
    rep = lr.view_model(sim.runner)["repeats"]
    assert rep == {"runs": 3, "unseen_cost_usd": pytest.approx(0.6), "extra_usd": pytest.approx(0.4)}
    one = RSim(repeats=1)
    one.setup8()
    assert lr.view_model(one.runner)["repeats"] == {"runs": 1, "unseen_cost_usd": pytest.approx(0.01), "extra_usd": 0.0}


def test_the_cost_outline_shows_r_on_the_unseen_part():
    est = {"propose": 0.3, "eval:train": 0.2, "eval:dev": 0.1, "eval:holdout": 0.05}
    one = lr.cost_outline(est, best_of=2, repeats=1)
    three = lr.cost_outline(est, best_of=2, repeats=3)
    assert three["unseen"] == pytest.approx(0.15) and one["unseen"] == pytest.approx(0.05)
    assert three["setup"] == pytest.approx(0.2 + 3 * 0.1 + 3 * 0.05)
    assert three["per_try"] == pytest.approx(2 * (0.3 + 0.2 + 0.1) + 3 * 0.05)
    assert three["per_try"] - one["per_try"] == pytest.approx(2 * 0.05)


# --- the wiring: prepare, the summary, the pin --------------------------------------------------------------------------------
from loop_wiring_harness import LH  # noqa: E402  (after the pure tests: it imports the launcher's test keys)
from test_agents_b7 import CLI  # noqa: E402


@pytest.fixture
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


@pytest.mark.timeout(240)
def test_prepare_takes_repeats_one_to_three_and_says_x_r_before_hello(tmp_path, _temp_home, monkeypatch):
    h = LH(tmp_path)
    # 5.2 SX: the template has 12 unseen questions, so the pin's cap is 12 looks: R = 3 needs 6 (the setup's and one
    # try's) and is offered, with room for 3 tries; R = 2 has room for 5 (5.2 FX1's refusal at a tight cap is in
    # test_loop_unseen_cap_fx1.py, on its own fixtures)
    for bad in (0, 4, True, "2", 2.0, None):
        with pytest.raises(launcher.LaunchError) as refused:
            h.wiring.prepare(h.body(repeats=bad))
        assert refused.value.error == "out of bounds", bad
    plain = h.wiring.prepare(h.body())["summary"].split("\n")
    assert "Runs per version: 1 on the unseen questions" in plain
    # C9: the setup Hello approves, with its K check re-runs and the R runs on the unseen items
    assert ("Setup, first: score version 1 once on the practice questions, 3 times on the check questions (to measure "
            "the noise) and once on the unseen questions") in plain
    # the template's eval model is haiku: $0.004 an item, 12 unseen questions = $0.048 a run
    cost = [line for line in plain if line.startswith("Cost estimate")]
    assert cost == ["Cost estimate (list prices): setup about $0.12; each try at most about $0.39, of which $0.05 is "
                    "the unseen questions (1 x $0.05)"]
    three = h.wiring.prepare(h.body(repeats=3))["summary"].split("\n")
    assert ("Runs per version: 3 on the unseen questions (the starting version too); each question's score is its "
            "average, and the question-by-question check is added") in three
    assert not [line for line in three if line.startswith("Warning: only")]  # 12 unseen questions: the check can pass
    assert ("Setup, first: score version 1 once on the practice questions, 3 times on the check questions (to measure "
            "the noise) and 3 times on the unseen questions") in three
    cost3 = [line for line in three if line.startswith("Cost estimate")]
    assert cost3 == ["Cost estimate (list prices): setup about $0.22; each try at most about $0.48, of which $0.14 is "
                     "the unseen questions (3 x $0.05)"]
    assert ("Looks at the unseen questions: 0 of 12 used under this grader; room for 3 tries at 3 runs per version.") in three
    two = h.wiring.prepare(h.body(repeats=2))["summary"].split("\n")  # 5.2 SX: the user's choice, R = 2
    assert ("Looks at the unseen questions: 0 of 12 used under this grader; room for 5 tries at 2 runs per version.") in two


@pytest.mark.timeout(240)
def test_a_started_loop_records_r_and_scores_the_unseen_items_r_times(tmp_path, _temp_home):
    h = LH(tmp_path)
    run_id = h.start_loop(repeats=2)
    run = h.run(run_id)
    assert run.runner.s["run"]["repeats"] == 2
    h.drive(run_id, until=lambda: run.runner.s["phase"] in ("iterating", "stopped"))
    evals = [s for s in h.jobs.spawned if s["argv"][0] != str(CLI[0])]
    unseen = [s["argv"] for s in evals if s["argv"][s["argv"].index("--split") + 1] == "holdout"]
    assert unseen and all(a[a.index("--repeat") + 1] == "2" for a in unseen)
    check = [s["argv"] for s in evals if s["argv"][s["argv"].index("--split") + 1] == "dev"]
    assert check and check[0][check[0].index("--repeat") + 1] == str(lr.K_RERUNS)
    assert run.runner.s["phase"] == "iterating", run.runner.s["feed"][-3:]
    detail = h.wiring.detail({"run_id": run_id})
    assert detail["repeats"]["runs"] == 2 and detail["looks"]["unseen"] == 2
    assert detail["gain"]["source"] in ("first_estimate", "judged") and detail["headroom"] is not None
    h.wiring.stop({"run_id": run_id})


@pytest.mark.timeout(240)
def test_the_pin_carries_the_splits_the_estimates_and_the_known_headroom(tmp_path, _temp_home):
    h = LH(tmp_path)
    options = h.wiring.options({"privacy": "off"})
    assert options["bounds"]["repeats"] == [1, 3]
    pin = h.wiring.pin({"repo": h.repo_id})
    assert pin["loop"]["splits"] == {"practice": 6, "check": 4, "unseen": 12} and pin["loop"]["direction"] == "max"
    assert pin["estimates"] == {"propose": 0.30, "practice": pytest.approx(0.024), "check": pytest.approx(0.016),
                                "unseen": pytest.approx(0.048)}
    assert pin["headroom"] == {"low": 0.3, "high": 0.7, "share": None, "state": None}  # no run measured it yet
    assert pin["reruns"] == lr.K_RERUNS == 3  # RG follow-up (L7): the UI reads K from the pin
    run_id = h.start_loop()
    run = h.run(run_id)
    h.drive(run_id, until=lambda: run.runner.s["noise"] is not None)
    known = h.wiring.pin({"repo": h.repo_id})["headroom"]
    share = statistics.fmean(run.runner.s["noise"]["dev_means"])
    assert known["share"] == pytest.approx(share) and known["state"] == loop_gates.headroom([share], (0.3, 0.7), "max").state


@pytest.mark.parametrize("p, text", [(0.0625, "6.3%"), (0.05, "5%"), (0.03125, "3.1%"), (0.0004, "under 0.1%"),
                                     (130 / 512, "25.4%")])
def test_percent_rounds_half_up_in_plain_words(p, text):
    """RG review L8: Python's round-half-even said "6.2%" for the four-changed case; a reader expects 6.3%."""
    assert loop_gates._percent(p) == text


@pytest.mark.parametrize("repeats", [1, 2, 3])
def test_the_k_setup_reruns_touch_the_check_items_only_and_each_unseen_run_is_a_look(repeats):
    """C9 (planner): the K re-runs count as one look only because they run on the check items; the start version's
    unseen step runs R times (never K), and each of those R runs is a look."""
    sim = RSim(repeats=repeats)
    sim.setup8()
    assert [c.repeat for c in starts(sim, "dev")] == [lr.K_RERUNS]
    assert [c.repeat for c in starts(sim, "holdout")] == [repeats]  # the unseen step runs R times, never K
    assert sim.s["looks"][PIN] == {"train": 1, "dev": 1, "holdout": repeats}
    assert sim.s["noise"] is not None and len(sim.s["noise"]["dev_means"]) == lr.K_RERUNS
