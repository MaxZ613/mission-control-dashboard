"""Stage 5.2 D5 (docs/briefs/s5-2-d5-gates-ab.md): the richer gates as pure rules and inside the runner. Declared slices
(loop.json's `slices`, the eval reader dropping and counting the rest), the slice guard (max(set amount, 2 sigma per
slice), too small to judge, not measured), weakness groups, the cost and quality rule (a share and a larger bar), the one
better / worse / within-noise rule A/B shares with the unseen judgement, and the gate order (after the noise floor,
before the card). The A/B wiring, Hello and privacy are in test_loop_d5_wiring.py."""

from __future__ import annotations

import dataclasses
import json
import math
import random
import statistics

import pytest

from core.agents import loop_gates
from core.agents import loop_runner as lr
from core.agents import loops
from core.agents.loops import LoopError
from tests.loop_runner_fakes import Sim, eval_file, loop_json, roundtrip

NAMES = ("alpha", "beta", "gamma")


# --- the one label rule ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("improvement, want", [(0.0301, "better"), (0.03, "within_noise"), (0.0, "within_noise"),
                                               (-0.03, "within_noise"), (-0.0301, "worse")])
def test_noise_label_is_better_past_the_bar_worse_past_minus_the_bar_and_noise_between(improvement, want):
    assert loop_gates.noise_label(improvement, 0.03) == want


def _items(values):
    return {f"i{n}": float(v) for n, v in enumerate(values)}


@pytest.mark.parametrize("direction", ["max", "min"])
@pytest.mark.parametrize("a, b, sigma_run, dev_items", [
    ([0.5, 0.6, 0.4, 0.5], [0.7, 0.9, 0.6, 0.6], 0.03, 6),   # unseen: 4 items, the run spread moved from 6
    ([0.5, 0.5, 0.5, 0.5, 0.5, 0.5], [0.52, 0.49, 0.5, 0.51, 0.5, 0.48], 0.01, 6),  # check: n = n_dev, not moved
    ([1, 0, 1, 0], [1, 1, 0, 0], 0.0, 4),  # no run spread: the item term alone
])
def test_ab_judgement_is_the_noise_floor_itself_and_labels_with_the_one_rule(direction, a, b, sigma_run, dev_items):
    got = loop_gates.ab_judgement(_items(a), _items(b), sigma_run=sigma_run, dev_items=dev_items, margin=0.02,
                                  direction=direction)
    # the gates' own noise floor with re-runs whose sample sd is sigma_run
    reruns = [0.4, 0.4 + sigma_run * math.sqrt(2)]
    assert statistics.stdev(reruns) == pytest.approx(sigma_run)
    nf = loop_gates.noise_floor(_items(a), _items(b), reruns, dev_items=dev_items, margin=0.02, direction=direction)
    assert got["items"] == len(a)
    assert got["improvement"] == pytest.approx(nf.improvement) and got["bar"] == pytest.approx(nf.bar)
    assert got["sigma"] == pytest.approx(nf.sigma) and got["se_items"] == pytest.approx(nf.se_items)
    assert got["label"] == loop_gates.noise_label(got["improvement"], got["bar"])


def test_ab_judgement_pairs_by_item_and_refuses_unpaired_or_unknown_noise():
    a, b = _items([0.5, 0.6, 0.7]), _items([0.6, 0.7, 0.8])
    swapped = dict(reversed(list(b.items())))  # the same items in another order: paired by id, not position
    assert loop_gates.ab_judgement(a, swapped, sigma_run=0.0, dev_items=3, margin=0.01, direction="max")[
        "improvement"] == pytest.approx(0.1)
    with pytest.raises(LoopError, match="same items"):
        loop_gates.ab_judgement(a, {**b, "extra": 1.0}, sigma_run=0.0, dev_items=3, margin=0.01, direction="max")
    with pytest.raises(LoopError, match="noise"):
        loop_gates.ab_judgement(a, b, sigma_run=float("nan"), dev_items=3, margin=0.01, direction="max")
    lower = loop_gates.ab_judgement(a, b, sigma_run=0.0, dev_items=3, margin=0.01, direction="min")
    assert lower["improvement"] == pytest.approx(-0.1) and lower["label"] == "worse"  # min: a higher score is worse


# --- per-slice sigma ------------------------------------------------------------------------------------------------------
def test_slice_sigmas_are_each_slices_sample_sd_over_the_check_reruns():
    runs = [{"alpha": 0.5, "beta": 0.5}, {"alpha": 0.52, "beta": 0.5}, {"alpha": 0.48}]
    got = loop_gates.slice_sigmas(runs, NAMES)
    assert got["alpha"] == pytest.approx(statistics.stdev([0.5, 0.52, 0.48]))
    assert got["beta"] == 0.0  # two runs report it: their spread, 0
    assert got["gamma"] is None  # no run reports it
    assert loop_gates.slice_sigmas([{"alpha": 0.5}], NAMES)["alpha"] is None  # one run: no spread


# --- the slice guard ------------------------------------------------------------------------------------------------------
BIG = {n: 10 ** 6 for n in NAMES}  # counts so large they never limit (and p = 1 below has no item-sampling spread)
Z3 = loop_gates.slice_z(3)


def guard(drop, *, sigma=0.0, margin=0.05, direction="max", items=BIG, names=NAMES, scale=1.0):
    # every parent slice scores 1.0: sqrt(p(1-p)/n) is 0, so the check re-runs' sigma alone is judged
    parent = {n: 1.0 for n in names}
    cand = dict(parent, beta=1.0 - drop if direction == "max" else 1.0 + drop)
    return loop_gates.gate_slice_guard(cand, parent, {n: sigma for n in names}, names=names, margin=margin,
                                       direction=direction, items=items, scale=scale)


@pytest.mark.parametrize("direction", ["max", "min"])
def test_the_guard_with_the_set_amount_as_the_larger_term(direction):
    # sigma 0.01: z_3 x 0.01 = 0.024 < the set amount 0.125, so 0.125 is the allowance (binary fractions: exact)
    assert guard(0.125, sigma=0.01, margin=0.125, direction=direction).passed  # exactly the allowance is allowed
    worse = guard(0.1251, sigma=0.01, margin=0.125, direction=direction)
    assert not worse.passed and worse.reason == "Made slice 2 of 3 worse by 0.125 (allowed 0.125)"
    assert worse.numbers["slice"] == 2 and worse.numbers["allowed"] == 0.125
    assert worse.numbers["z"] == pytest.approx(Z3)


@pytest.mark.parametrize("direction", ["max", "min"])
def test_the_guard_with_the_familys_z_sigma_as_the_larger_term(direction):
    allowed = Z3 * 0.0625  # 0.152 > the set amount 0.0625
    assert guard(allowed - 1e-9, sigma=0.0625, margin=0.0625, direction=direction).passed
    worse = guard(allowed + 1e-9, sigma=0.0625, margin=0.0625, direction=direction)
    assert not worse.passed and worse.numbers["allowed"] == pytest.approx(allowed)
    assert worse.reason == f"Made slice 2 of 3 worse by {allowed:.3f} (allowed {allowed:.3f})"


def test_the_familys_z_keeps_a_no_change_trip_rate_near_one_slices_at_1_3_and_24_slices():
    assert loop_gates.slice_z(1) == 2.0
    assert loop_gates.slice_z(3) == pytest.approx(2.4284, abs=1e-3)
    assert loop_gates.slice_z(24) == pytest.approx(3.1061, abs=1e-3)
    assert loop_gates.SLICE_ONE_RATE == pytest.approx(0.02275, abs=1e-5)
    for bad in (0, -1, 2.5, True, "3"):
        with pytest.raises(LoopError):
            loop_gates.slice_z(bad)
    rng = random.Random(5)
    sigma, trials = 0.1, 6000
    for m in (1, 3, 24):
        names = tuple(f"s{i}" for i in range(m))
        parent = {n: 1.0 for n in names}  # no item-sampling spread: sigma alone
        items = {n: 10 ** 6 for n in names}
        trips = 0
        for _ in range(trials):  # a candidate that changed nothing: each slice moves by noise alone
            cand = {n: 1.0 + rng.gauss(0.0, sigma) for n in names}
            trips += not loop_gates.gate_slice_guard(cand, parent, {n: sigma for n in names}, names=names,
                                                     margin=1e-9, direction="max", items=items).passed
        assert 0.015 <= trips / trials <= 0.031, (m, trips / trials)  # about 2.3 % at every family size
    # what the old rule (2 sigma on each of 24 slices) would let through by luck: 1 - (1 - 0.0228)^24, about 42 %
    assert 1 - (1 - loop_gates.SLICE_ONE_RATE) ** 24 > 0.4


def test_the_item_sampling_se_floors_a_slice_whose_reruns_agreed_by_luck():
    assert loop_gates.slice_item_se(0.5, 20) == pytest.approx(math.sqrt(0.25 / 20))
    assert loop_gates.slice_item_se(1.0, 20) == 0.0 and loop_gates.slice_item_se(1.5, 20) == 0.0  # not a share
    one = ("beta",)
    parent, sigmas = {"beta": 0.5}, {"beta": 0.0}  # the re-runs agreed exactly
    allowed = 2.0 * math.sqrt(0.25 / 20)  # one slice: z = 2; the SE 0.112, not the set amount 0.05
    ok = loop_gates.gate_slice_guard({"beta": 0.5 - (allowed - 1e-9)}, parent, sigmas, names=one, margin=0.05,
                                     direction="max", items={"beta": 20})
    bad = loop_gates.gate_slice_guard({"beta": 0.5 - (allowed + 1e-9)}, parent, sigmas, names=one, margin=0.05,
                                      direction="max", items={"beta": 20})
    assert ok.passed and not bad.passed and bad.numbers["allowed"] == pytest.approx(allowed)
    # the larger of the two is used: a re-run sigma above the SE wins
    wide = loop_gates.gate_slice_guard({"beta": 0.0}, parent, {"beta": 0.3}, names=one, margin=0.05, direction="max",
                                       items={"beta": 20})
    assert wide.passed  # 2 x 0.3 = 0.6 covers the drop of 0.5


def test_a_better_slice_never_trips_the_guard_and_sigma_is_per_slice():
    assert guard(-0.5, sigma=0.0).passed  # beta got much better
    parent = {"alpha": 1.0, "beta": 1.0, "gamma": 1.0}
    cand = {"alpha": 0.9, "beta": 0.9, "gamma": 1.0}  # both alpha and beta dropped 0.1
    sigmas = {"alpha": 0.06, "beta": 0.01, "gamma": 0.0}  # alpha's own noise covers it (0.146), beta's does not (0.05)
    got = loop_gates.gate_slice_guard(cand, parent, sigmas, names=NAMES, margin=0.05, direction="max", items=BIG)
    assert not got.passed and got.numbers["slice"] == 2 and got.numbers["worse"] == 1


def test_the_reason_names_the_slice_furthest_past_its_allowance():
    parent = {"alpha": 1.0, "beta": 1.0, "gamma": 1.0}
    cand = {"alpha": 0.8, "beta": 1.0, "gamma": 0.7}
    got = loop_gates.gate_slice_guard(cand, parent, {n: 0.0 for n in NAMES}, names=NAMES, margin=0.05,
                                      direction="max", items=BIG)
    assert got.numbers["slice"] == 3 and got.numbers["worse"] == 2 and got.reason.startswith("Made slice 3 of 3")


def test_a_slice_too_small_to_judge_never_blocks_and_five_items_is_judged():
    small = guard(0.4, items={"alpha": 9, "beta": 4, "gamma": 9})
    assert small.passed and small.numbers["too_small"] == 1 and small.numbers["judged"] == 2
    assert small.reason == "No declared slice got worse past its allowance (2 of 3 judged, 1 too small to judge " \
                           "(under 5 items))"
    assert not guard(0.4, items={"alpha": 9, "beta": loop_gates.SLICE_MIN_ITEMS, "gamma": 9}).passed


def test_a_declared_slice_without_an_item_count_is_not_judged_and_never_blocks():
    none = guard(0.9, items=None)
    assert none.passed and none.numbers["no_count"] == 3 and none.numbers["judged"] == 0
    assert none.reason == "No declared slice got worse past its allowance (0 of 3 judged, 3 not judged (no item count))"
    partial = guard(0.9, items={"alpha": 9, "gamma": 9})  # beta, the one that dropped, has no count
    assert partial.passed and partial.numbers["no_count"] == 1 and partial.numbers["judged"] == 2
    assert not guard(0.9, items={"alpha": 9, "beta": 9, "gamma": 9}).passed  # with its count it is judged


def test_a_slice_not_measured_never_blocks():
    parent = {"alpha": 0.6, "beta": 0.6}  # gamma missing on the parent's side
    cand = {"alpha": 0.6, "gamma": 0.0}  # beta missing on the candidate's side
    got = loop_gates.gate_slice_guard(cand, parent, {"alpha": 0.0, "beta": 0.0, "gamma": 0.0}, names=NAMES,
                                      margin=0.05, direction="max", items=BIG)
    assert got.passed and got.numbers["not_measured"] == 2 and got.numbers["judged"] == 1
    no_sigma = loop_gates.gate_slice_guard({"alpha": 0.0}, {"alpha": 0.9}, {"alpha": None}, names=("alpha",),
                                           margin=0.05, direction="max", items=BIG)
    assert no_sigma.passed and no_sigma.numbers["not_measured"] == 1


def test_slice_scale_is_root_two_times_the_split_size_and_repeat_factors():
    assert loop_gates.slice_scale(6, 4, 1) == pytest.approx(math.sqrt(2) * math.sqrt(6 / 4))
    assert loop_gates.slice_scale(8, 8, 2) == pytest.approx(1.0)  # sqrt(2) for two scorings, 1/sqrt(2) for R = 2
    assert loop_gates.slice_scale(20, 12, 3) == pytest.approx(
        math.sqrt(2) * loop_gates.scaled_run_sigma(1.0, 20, 12, 3))


def test_the_scale_multiplies_only_the_sigma_term():
    # one slice (z = 2), sigma 1/32, scale 2: 2 x 2 x 1/32 = 0.125 beats the set amount 0.0625
    def at(drop, scale):
        return guard(drop, sigma=0.03125, margin=0.0625, names=("beta",), scale=scale)
    assert at(0.125, 2.0).passed and not at(0.1251, 2.0).passed
    assert at(0.1251, 2.0).numbers["allowed"] == 0.125
    assert not at(0.1, 1.0).passed  # unscaled: the allowance is 0.0625
    assert at(0.0625, 0.5).passed and not at(0.0626, 0.5).passed  # 2 x 0.5 x 1/32 < the set amount, which rules


def test_a_bad_direction_or_margin_is_a_could_not_judge_refusal():
    for bad in (0.0, -1.0, float("nan"), "2"):
        got = loop_gates.gate_slice_guard({}, {}, {}, names=NAMES, margin=0.05, direction="max", scale=bad)
        assert not got.passed and got.reason.startswith("Could not judge")
    got = guard(0.0, direction="sideways")
    assert not got.passed and got.reason.startswith("Could not judge")
    assert lr.reason_code(got) == "could_not_judge"
    assert lr.reason_code(guard(0.5)) == "slice_worse"


# --- weakness groups ------------------------------------------------------------------------------------------------------
def test_weakness_counts_the_slices_worse_than_the_versions_own_average_by_more_than_the_set_amount():
    names = ("a", "b", "c", "d")
    got = loop_gates.weakness({"a": 0.9, "b": 0.5, "c": 0.8, "d": 0.4}, names=names, margin=0.05, direction="max")
    # mean 0.65: b (0.15 under) and d (0.25 under) are weak; c is 0.15 over
    assert got["weak"] == 2 and got["of"] == 4 and got["scored"] == 4 and got["mean"] == pytest.approx(0.65)
    assert [r["slice"] for r in got["rows"]] == [4, 2, 3, 1]  # weakest first, by index
    edge = loop_gates.weakness({"a": 0.75, "b": 0.5}, names=("a", "b"), margin=0.125, direction="max")
    assert edge["weak"] == 0  # exactly the set amount under the mean is not weak
    lower = loop_gates.weakness({"a": 0.9, "b": 0.5, "c": 0.8, "d": 0.4}, names=names, margin=0.05, direction="min")
    assert lower["weak"] == 2 and lower["rows"][0]["slice"] == 1  # min: the highest scores are the weakest
    assert loop_gates.weakness({"zzz": 0.5}, names=names, margin=0.05, direction="max") is None
    assert loop_gates.weakness({"a": 0.5}, names=names, margin=0.05, direction="max")["of"] == 4  # of every declared


# --- the cost and quality rule --------------------------------------------------------------------------------------------
def cost(candidate, parent=0.10, *, improvement=0.0, sigma=0.01, margin=0.02, share=0.2):
    return loop_gates.gate_cost_quality(candidate, parent, improvement=improvement, sigma=sigma, margin=margin,
                                        share=share)


def test_the_cost_rule_at_and_either_side_of_its_share():
    assert cost(0.119).passed and cost(0.12).passed  # 20% more: within the share
    assert cost(0.12).reason == "Cost per run within 20% of its parent's"
    over = cost(0.1201, improvement=0.01)
    assert not over.passed and lr.reason_code(over) == "cost_bar"
    assert over.reason == "Costs 20% more per run than its parent (allowed 20%): needs a gain over 0.030, got 0.010"
    assert cost(0.13, share=0.5).passed  # the loop's own share


def test_the_larger_bar_is_max_of_one_and_a_half_margins_and_three_sigma():
    # 3 sigma (0.06) over 1.5 margins (0.03): at the bar fails, past it passes
    assert not cost(0.2, improvement=0.06, sigma=0.02).passed and cost(0.2, improvement=0.0601, sigma=0.02).passed
    # the margin binding: 1.5 x 0.05 = 0.075 over 3 sigma (0.03); the noise floor's own bar here is the margin, 0.05
    assert not cost(0.2, improvement=0.075, margin=0.05).passed and cost(0.2, improvement=0.0751, margin=0.05).passed
    assert cost(0.2, improvement=0.05, margin=0.05).numbers["cost_bar"] == pytest.approx(0.075)
    # always past the noise floor's max(margin, 2 sigma), whichever term binds
    for margin, sigma in ((0.05, 0.01), (0.01, 0.05), (0.02, 0.01), (0.03, 0.0)):
        bar = cost(0.2, margin=margin, sigma=sigma).numbers["cost_bar"]
        assert bar > max(margin, 2 * sigma), (margin, sigma)
    passed = cost(0.2, improvement=0.04)
    assert passed.reason == "Costs 100% more per run than its parent (allowed 20%), and better by 0.040, past the " \
                            "larger bar (0.030)"
    assert passed.numbers["cost_bar"] == pytest.approx(0.03) and loop_gates.COST_SIGMAS == 3.0


def test_an_unknown_cost_is_not_compared_and_a_free_parent_still_counts():
    assert cost(None).passed and cost(0.5, None).passed
    assert cost(None).reason == "Cost per run not known for both versions: not compared"
    free = cost(0.01, 0.0, improvement=0.0)
    assert not free.passed and "its parent $0" in free.reason
    assert cost(0.0, 0.0).passed


def test_the_share_edge_with_exact_binary_numbers():
    assert cost(0.375, 0.25, share=0.5).passed  # exactly 50% more: within the share
    assert not cost(0.3751, 0.25, share=0.5, improvement=0.0).passed


# --- the server's A/B shapes (api.py) -------------------------------------------------------------------------------------
REPO = "h:c0ffee00c0ffee01"
VA, VB = f"{'1' * 40}:none", f"{'2' * 40}:{'a' * 64}"
PID = "9f2a0b1c-0000-4000-8000-0000000000d5"


def test_the_server_forwards_only_the_ab_shapes():
    from core.agents import api
    good = {"repo": REPO, "a": VA, "b": VB, "split": "dev", "privacy": "semi"}
    assert api.loop_request("ab_prepare", good) == good
    assert api.loop_request("ab_prepare", {**good, "split": "holdout"})["split"] == "holdout"
    for bad in ({**good, "split": "train"}, {**good, "split": "shadow"}, {**good, "b": VA}, {**good, "a": "main"},
                {**good, "purpose": "mc-ab-v1"}, {"repo": REPO, "a": VA, "b": VB}, {**good, "repo": "../x"},
                {**good, "slices": ["x"]}):
        assert api.loop_request("ab_prepare", bad) is None, bad
    commit = {"prepare_id": PID, "nonce": "0" * 32, "signature": "AA=="}
    assert api.loop_request("ab_commit", commit) == commit
    assert api.loop_request("ab_commit", {**commit, "purpose": "mc-ab-v1"}) is None
    assert api.loop_request("ab_stop", {"repo": REPO}) == {"repo": REPO}
    assert api.loop_request("ab_stop", {"repo": REPO, "now": True}) is None


def test_an_ab_prepare_answer_must_name_its_own_purpose_and_the_commit_answer_is_rechecked():
    from core.agents import api
    body = {"ok": True, "prepare_id": PID, "nonce": "ab" * 16, "summary": "Target: x\nA/B", "expires_in_s": 300,
            "presence": True}
    status, out = api.loop_reply(api.CollectorAnswer("ok", {**body, "purpose": "mc-ab-v1"}, 200), "ab_prepare")
    assert status == 200 and out["purpose"] == "mc-ab-v1"
    for wrong in ("mc-golive-v1", "mc-shadow-v1", "mc-card-v1", "mc-launch-v1", None):
        status, _ = api.loop_reply(api.CollectorAnswer("ok", {**body, "purpose": wrong}, 200), "ab_prepare")
        assert status != 200, wrong
    status, out = api.loop_reply(api.CollectorAnswer("ok", {"ok": True, "repo": REPO, "ab_id": "0123456789abcdef",
                                                            "status": "running"}, 200), "ab_commit")
    assert status == 200 and out == {"ok": True, "repo": REPO, "status": "running", "ab_id": "0123456789abcdef"}
    _s, out = api.loop_reply(api.CollectorAnswer("ok", {"ok": True, "repo": "x", "ab_id": "nope"}, 200), "ab_commit")
    assert out["repo"] is None and out["ab_id"] is None
    _s, out = api.loop_reply(api.CollectorAnswer("ok", {"ok": True, "repo": REPO}, 200), "ab_stop")
    assert out == {"ok": True, "repo": REPO, "status": "ended_early"}


# --- loop.json and the eval reader ----------------------------------------------------------------------------------------
def spec(**over):
    return loops.parse_loop_spec(loop_json(**over).encode())


def test_declared_slices_parse_with_their_cap_and_defaults():
    plain = spec()
    assert plain.slices is None and plain.slice_margin == loops.SLICE_MARGIN_DEFAULT
    assert plain.cost_share == loops.COST_SHARE_DEFAULT == 0.2
    got = spec(slices=["beta", "alpha"], slice_margin=0.1, cost_share=0.5)
    assert got.slices == ("beta", "alpha") and got.slice_margin == 0.1 and got.cost_share == 0.5
    assert len(spec(slices=[f"s{i}" for i in range(loops.SLICES_MAX)]).slices) == loops.SLICES_MAX == 24


@pytest.mark.parametrize("over, words", [
    ({"slices": [f"s{i}" for i in range(25)]}, "slices"), ({"slices": []}, "slices"), ({"slices": ["a", "a"]}, "slices"),
    ({"slices": ["Bad Name"]}, "slices"), ({"slices": "alpha"}, "slices"), ({"slice_margin": 0}, "slice_margin"),
    ({"slice_margin": 0.51}, "slice_margin"), ({"cost_share": -0.1}, "cost_share"), ({"cost_share": 10.5}, "cost_share"),
    ({"cost_share": True}, "cost_share"),
])
def test_declared_slices_refusals(over, words):
    with pytest.raises(LoopError, match=words):
        spec(**over)


I1, I2 = "1" * 64, "2" * 64


def eval_raw(runs):
    return json.dumps({"format": 1, "split": "dev", "cost_usd": 0.02, "model_calls": 2, "runs": [
        {"metrics": {"accuracy": 0.5}, "items": {I1: {"score": 1.0, "pass": True}, I2: {"score": 0, "pass": False}},
         "checks": {}, **r} for r in runs]}).encode()


def test_the_reader_drops_undeclared_slices_and_counts_the_distinct_names():
    raw = eval_raw([{"slices": {"alpha": 0.5, "x1": 0.1, "x2": 0.2}, "slice_items": {"alpha": 7, "x3": 2}},
                    {"slices": {"alpha": 0.6, "x1": 0.3}}])
    got = loops.read_eval_file(raw, split="dev", primary="accuracy", runs=2, declared=("alpha", "beta"))
    assert got.undeclared == 3  # x1, x2 and x3 (an item count alone counts too), each once
    assert [dict(r.slices) for r in got.runs] == [{"alpha": 0.5}, {"alpha": 0.6}]
    assert got.runs[0].slice_items == {"alpha": 7} and got.runs[1].slice_items is None
    kept = loops.read_eval_file(raw, split="dev", primary="accuracy", runs=2)  # no list: every slice kept, as before
    assert kept.undeclared == 0 and set(kept.runs[0].slices) == {"alpha", "x1", "x2"}


@pytest.mark.parametrize("bad", [{"alpha": -1}, {"alpha": 1.5}, {"Bad Name": 3}, ["alpha"], {"alpha": True}])
def test_the_reader_refuses_a_bad_slice_item_count(bad):
    with pytest.raises(LoopError, match="slice item counts"):
        loops.read_eval_file(eval_raw([{"slices": {}, "slice_items": bad}]), split="dev", primary="accuracy")


# --- inside the runner ----------------------------------------------------------------------------------------------------
MANY = {n: 400 for n in NAMES}  # the grader's item counts per slice (required with declared slices)


def sliced(file, slices, *, items=MANY, undeclared=0, cost=None):
    rows = slices if isinstance(slices, list) else [slices] * len(file.runs)
    runs = tuple(dataclasses.replace(r, slices=dict(s), slice_items=items) for r, s in zip(file.runs, rows))
    return dataclasses.replace(file, runs=runs, undeclared=undeclared,
                               cost_usd=file.cost_usd if cost is None else cost)


DEV_SLICES = [{"alpha": 0.5, "beta": 0.5, "gamma": 0.6}, {"alpha": 0.52, "beta": 0.5, "gamma": 0.6},
              {"alpha": 0.48, "beta": 0.5, "gamma": 0.6}]
PARENT_UNSEEN = {"alpha": 0.5, "beta": 0.5, "gamma": 0.6}


def sliced_sim(*, declared=True, undeclared=0, dev=0.5, **loop_over):
    sim = Sim(loop_json(**({"slices": list(NAMES)} if declared else {}), **loop_over))
    sim.tick()
    sim.end_eval(eval_file("train", 0.5, artifact="failures/train.json"))
    sim.end_eval(sliced(eval_file("dev", dev, runs=lr.K_RERUNS), DEV_SLICES, undeclared=undeclared))
    sim.end_eval(sliced(eval_file("holdout", 0.5), PARENT_UNSEEN))
    sim.candidate(1)
    assert sim.cand_status() == "holdout"
    return sim


def test_a_planted_candidate_that_hurts_one_slice_is_turned_down_by_the_slice_guard_with_its_reason():
    sim = sliced_sim()
    sim.end_eval(sliced(eval_file("holdout", 0.9), dict(PARENT_UNSEEN, beta=0.2)))  # better overall, beta -0.3
    assert sim.card() is None and sim.s["versions"]["6"]["status"] == "turned_down"
    version = sim.s["versions"]["6"]
    assert version["gate"]["gate"] == "slice_guard" and version["gate"]["code"] == "slice_worse"
    # beta's re-runs agreed (sigma 0), so its sigma is the item SE sqrt(0.25 / 400) = 0.025: allowed z_3 x 0.025
    words = f"Version 6 rejected by the rules: made slice 2 of 3 worse by 0.300 (allowed {Z3 * 0.025:.3f})"
    assert words in sim.feed()
    row = [c for c in sim.out if isinstance(c, lr.Feed) and c.text == words][0]
    assert row.details["slice"] == 2 and row.details["gate"] == "slice_guard"
    assert sim.events("harness.rejected")[-1].fields == {"run_id": "run1", "by": "gate", "gate": "slice_guard",
                                                          "reason": "slice_worse", "version": 6}


def test_the_runner_scales_each_slices_check_sigma_to_two_unseen_scorings():
    # alpha's check re-runs 0.50 / 0.52 / 0.48: sigma 0.02. Unseen 4 items vs check 6, R = 1, two scorings:
    # scale sqrt(2) x sqrt(6/4) = sqrt(3): 0.035, over its item SE (0.025), so alpha may drop z_3 x 0.035 = 0.084
    allowed = Z3 * math.sqrt(3) * 0.02
    sim = sliced_sim()
    sim.end_eval(sliced(eval_file("holdout", 0.9), dict(PARENT_UNSEEN, alpha=0.5 - 0.06)))
    assert sim.card() is not None  # 0.06 is inside the scaled allowance
    hurt = sliced_sim()
    hurt.end_eval(sliced(eval_file("holdout", 0.9), dict(PARENT_UNSEEN, alpha=0.2)))
    gate = hurt.s["versions"]["6"]["gate"]
    assert gate["gate"] == "slice_guard"
    assert f"Version 6 rejected by the rules: made slice 1 of 3 worse by 0.300 (allowed {allowed:.3f})" in hurt.feed()


def test_the_same_candidate_on_a_loop_without_declared_slices_reaches_its_card():
    sim = sliced_sim(declared=False)
    sim.end_eval(sliced(eval_file("holdout", 0.9), dict(PARENT_UNSEEN, beta=0.2)))
    card = sim.card()
    assert card is not None and [g["gate"] for g in card["gates"]][-2:] == ["item_check", "cost_quality"]
    view = lr.view_model(sim.runner)
    assert view["slices"] is None and view["weakness"] == []


def test_the_gates_run_after_the_noise_floor_and_before_the_card_in_their_order():
    sim = sliced_sim()
    sim.end_eval(sliced(eval_file("holdout", 0.9), dict(PARENT_UNSEEN, beta=0.47)))  # within beta's allowance
    card = sim.card()
    gates = [g["gate"] for g in card["gates"]]
    assert gates[-5:] == ["hard_checks", "noise_floor", "item_check", "cost_quality", "slice_guard"]
    assert card["gates"][-1]["reason"] == "No declared slice got worse past its allowance (3 of 3 judged)"
    # a candidate inside the noise is turned down there: neither new gate runs
    low = sliced_sim()
    low.end_eval(sliced(eval_file("holdout", 0.51), dict(PARENT_UNSEEN, beta=0.0), cost=0.5))
    assert low.s["versions"]["6"]["gate"]["gate"] == "noise_floor"
    assert not any(line["gate"] in ("cost_quality", "slice_guard") for line in low.s["versions"]["6"]["lines"])


def test_the_cost_rule_turns_down_a_costlier_candidate_first_and_the_guard_then_does_not_run():
    # check re-runs 0.50 / 0.52 / 0.48: sigma about 0.035, so the noise bar is about 0.069 and the larger bar 0.104
    spread = [[0.5] * 6, [0.52] * 6, [0.48] * 6]
    sim = sliced_sim(dev=spread)  # the parent's unseen scoring cost $0.01 for one run
    sim.end_eval(sliced(eval_file("holdout", 0.59), dict(PARENT_UNSEEN, beta=0.0), cost=0.02))  # +0.09: past 0.069
    version = sim.s["versions"]["6"]
    assert version["gate"]["gate"] == "cost_quality" and version["gate"]["code"] == "cost_bar"
    assert [line["gate"] for line in version["lines"]][-3:] == ["noise_floor", "item_check", "cost_quality"]
    assert "Version 6 rejected by the rules: costs 100% more per run than its parent (allowed 20%): needs a gain over " \
           "0.104, got 0.090" in sim.feed()
    # the same gain at the parent's cost per run (within the share) reaches the guard, and beta's drop turns it down
    same = sliced_sim(dev=spread)
    same.end_eval(sliced(eval_file("holdout", 0.59), dict(PARENT_UNSEEN, beta=0.0), cost=0.012))
    assert same.s["versions"]["6"]["gate"]["gate"] == "slice_guard"


def test_a_slice_too_small_to_judge_in_the_runner_never_blocks():
    sim = sliced_sim()
    sim.end_eval(sliced(eval_file("holdout", 0.9), dict(PARENT_UNSEEN, beta=0.0),
                        items={"alpha": 8, "beta": 3, "gamma": 8}))
    card = sim.card()
    assert card is not None
    assert card["gates"][-1]["reason"] == "No declared slice got worse past its allowance (2 of 3 judged, 1 too small " \
                                          "to judge (under 5 items))"


def test_undeclared_slices_are_counted_in_the_feed_and_the_view():
    sim = sliced_sim(undeclared=2)
    assert "2 undeclared slices ignored when version 5 was scored on check days" in sim.feed()
    row = [c for c in sim.out if isinstance(c, lr.Feed) and "undeclared" in c.text][0]
    assert row.details["ignored"] == 2
    assert lr.view_model(sim.runner)["slices_ignored"] == 2
    assert sim.s["slices_ignored"] == 2
    # the same count again is not said again; a new high is
    sim.end_eval(sliced(eval_file("holdout", 0.51), PARENT_UNSEEN, undeclared=2))
    assert sum("undeclared" in t for t in sim.feed()) == 1
    later = sliced_sim(undeclared=2)
    later.end_eval(sliced(eval_file("holdout", 0.51), PARENT_UNSEEN, undeclared=3))
    assert sum("undeclared" in t for t in later.feed()) == 2 and later.s["slices_ignored"] == 3


def test_the_view_carries_weakness_counts_and_the_tradeoff_points():
    sim = sliced_sim()
    view = lr.view_model(sim.runner)
    assert view["slices"] == {"names": list(NAMES), "count": 3, "margin": loops.SLICE_MARGIN_DEFAULT,
                              "min_items": loop_gates.SLICE_MIN_ITEMS}
    weak = {w["version"]: w for w in view["weakness"]}
    # version 5 on the check items: alpha 0.5, beta 0.5, gamma 0.6 (mean 0.533): none is 0.05 under
    assert weak[5]["weak"] == 0 and weak[5]["of"] == 3
    points = {p["version"]: p for p in view["tradeoff"]["points"]}
    assert points[5]["cost_per_run"] == pytest.approx(0.01 / lr.K_RERUNS) and points[5]["check"] == pytest.approx(0.5)
    assert view["tradeoff"]["share"] == 0.2 and view["tradeoff"]["sigmas"] == 3.0
    json.dumps(view)  # plain data


def test_a_record_saved_before_d5_loads_with_the_new_keys_defaulted():
    sim = sliced_sim()
    record = json.loads(json.dumps(sim.runner.record()))
    del record["slices_ignored"]
    for v in record["versions"].values():
        del v["stats"]
    del record["noise"]["dev_slices"]
    back = lr.LoopRunner.load(record)
    assert back.s["slices_ignored"] == 0 and all(v["stats"] is None for v in back.s["versions"].values())
    assert back.s["noise"]["dev_slices"] == []
    assert roundtrip(sim.runner).s == sim.runner.s
