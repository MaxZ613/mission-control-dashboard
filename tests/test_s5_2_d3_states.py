"""5.2 D3 (docs/briefs/s5-2-d3-states.md): the pure parts of promotion states, shadow and revert.

The shadow test's sizing and its non-inferiority verdict (at the margin's edges), the promotion line's shape in the
lineage record (each move under its own purpose; a shadow's numbers only on a shadow line) and its fold, the loop spec's
optional `shadow`, and the fixed first summary lines. The wiring (Hello, locks, the live path) is in
tests/test_s5_2_d3_wiring.py.
"""
from __future__ import annotations

import json
import math

import pytest

from core.agents import lineage as lg
from core.agents import loop_gates as G
from core.agents import loop_wiring as W
from core.agents import loops
from core.agents.loops import LoopError

C1, C2, C3 = "1" * 40, "2" * 40, "3" * 40
T1, T2, T3 = "a" * 64, "b" * 64, "c" * 64
V1, V2, V3 = f"{C1}:{T1}", f"{C2}:{T2}", f"{C3}:{T3}"
NOW = 1_800_000_000.0
NOISE = G.ShadowNoise(sigma_item=0.1, sigma_run=0.0, dev_items=30)


# --- sizing and the verdict --------------------------------------------------------------------------------------------
def test_items_needed_follow_the_formula_and_never_go_below_the_floor():
    # n = ((z_a + z_b) * sigma / margin)^2: sigma 0.1, margin 0.03 -> (2.4865 * 3.333)^2 = 68.7 -> 69
    assert G.shadow_items_needed(NOISE, 0.03) == 69
    assert G.shadow_items_needed(G.ShadowNoise(0.0, 0.0, 30), 0.03) == G.SHADOW_MIN_ITEMS == 5
    # the run-to-run spread counts twice, moved to the check items' count
    with_run = G.ShadowNoise(0.1, 0.01, 30)
    total = math.sqrt(0.1 ** 2 + 2 * 0.01 ** 2 * 30)
    assert G.shadow_items_needed(with_run, 0.03) == math.ceil(((G.SHADOW_Z_ALPHA + G.SHADOW_Z_BETA) * total / 0.03) ** 2)
    assert G.shadow_items_needed(NOISE, 0.06) < G.shadow_items_needed(NOISE, 0.03)  # a wider margin needs fewer
    for bad in (0, -0.03, float("nan"), "0.03", None):
        with pytest.raises(LoopError):
            G.shadow_items_needed(NOISE, bad)


def test_the_defaults_are_the_users():
    assert (G.SHADOW_MARGIN, G.SHADOW_COST_CAP_USD) == (0.03, 2.0)
    assert G.SHADOW_Z_ALPHA == pytest.approx(1.6448536) and G.SHADOW_Z_BETA == pytest.approx(0.8416212)


def test_shadow_noise_reads_the_newest_noise_floor_gate_only():
    gates = [{"gate": "noise_floor", "numbers": {"se_items": 0.01, "items": 100, "sigma_run": 0.002}},
             {"gate": "hard_checks", "numbers": {"failed": 0}}]
    noise = G.shadow_noise(gates, 30)
    assert noise == G.ShadowNoise(pytest.approx(0.1), 0.002, 30)
    newer = gates + [{"gate": "noise_floor", "numbers": {"se_items": 0.02, "items": 25, "sigma_run": 0.0}}]
    assert G.shadow_noise(newer, 30).sigma_item == pytest.approx(0.1)
    assert G.shadow_noise([{"gate": "hard_checks", "numbers": {}}], 30) is None
    assert G.shadow_noise([{"gate": "noise_floor", "numbers": {"se_items": float("nan"), "items": 4,
                                                              "sigma_run": 0}}], 30) is None
    assert G.shadow_noise(gates, 0) is None and G.shadow_noise("x", 30) is None


def scores(values) -> dict:
    return {f"{i:064x}": float(v) for i, v in enumerate(values)}


def paired(diff_mean: float, n: int = 100, spread: float = 0.0):
    active = scores([0.5] * n)
    cand = scores([0.5 + diff_mean + (spread if i % 2 else -spread) for i in range(n)])
    return cand, active


@pytest.mark.parametrize("direction", ["max", "min"])
def test_the_verdict_at_the_margins_edges(direction):
    """lower = mean - t(n - 1) * se; no worse when lower >= -margin. se here: sigma_item 0.1 over 100 items = 0.01."""
    se, t = 0.01, G.shadow_t(99)
    edge = -0.03 + t * se  # the mean difference whose lower bound is exactly -margin
    sign = 1 if direction == "max" else -1
    for mean, expected in ((edge + 1e-6, True), (edge - 1e-6, False), (0.0, True), (-0.05, False), (0.2, True)):
        cand, active = paired(sign * mean)
        r = G.non_inferiority(cand, active, margin=0.03, direction=direction, noise=NOISE)
        assert r.items == 100 and r.se == pytest.approx(se)
        assert r.mean_diff == pytest.approx(mean) and r.lower == pytest.approx(mean - t * se)
        assert r.no_worse is expected, (mean, direction)


def test_a_small_batch_uses_the_student_t_value_not_z():
    """Self-review 3: on 5 items (4 degrees of freedom) the one-sided 95 % value is 2.132, not 1.645; it falls to z as
    the batch grows, and is never below it."""
    table = {1: 6.314, 2: 2.920, 4: 2.132, 9: 1.833, 29: 1.699, 99: 1.660}
    for df, value in table.items():
        assert G.shadow_t(df) == pytest.approx(value, abs=0.003) and G.shadow_t(df) >= G.SHADOW_Z_ALPHA, df
    assert G.shadow_t(10 ** 7) == pytest.approx(G.SHADOW_Z_ALPHA, abs=1e-6)
    assert all(G.shadow_t(d) > G.shadow_t(d + 1) for d in range(1, 200))
    for bad in (0, -1, 2.5, None):
        with pytest.raises(LoopError):
            G.shadow_t(bad)
    # a mean difference that z would pass on 5 items, t refuses
    se = 0.1 / math.sqrt(5)
    mean = -0.03 + 1.9 * se
    cand, active = paired(mean, n=5)
    r = G.non_inferiority(cand, active, margin=0.03, direction="max", noise=NOISE)
    assert mean - G.SHADOW_Z_ALPHA * se >= -0.03 and r.no_worse is False


def test_a_batch_that_happens_to_agree_never_shrinks_the_bound_below_the_known_noise():
    cand, active = paired(-0.01)  # every item exactly 0.01 worse: seen spread 0
    r = G.non_inferiority(cand, active, margin=0.03, direction="max", noise=NOISE)
    assert r.se == pytest.approx(0.01)  # the prior sigma_item, not 0
    noisy = G.non_inferiority(*paired(-0.01, spread=0.3), margin=0.03, direction="max", noise=NOISE)
    assert noisy.se > r.se and noisy.no_worse is False  # a noisier batch widens it


def test_the_two_scorings_must_be_of_the_same_items_and_the_test_declared():
    cand, active = paired(0.0)
    with pytest.raises(LoopError):
        G.non_inferiority(cand, dict(list(active.items())[:-1]), margin=0.03, direction="max", noise=NOISE)
    with pytest.raises(LoopError):
        G.non_inferiority(scores([1]), scores([1]), margin=0.03, direction="max", noise=NOISE)
    with pytest.raises(LoopError):
        G.non_inferiority(cand, active, margin=0.03, direction="sideways", noise=NOISE)
    with pytest.raises(LoopError):
        G.non_inferiority(cand, active, margin=0, direction="max", noise=NOISE)
    with pytest.raises(LoopError):
        G.non_inferiority({**cand, next(iter(cand)): float("inf")}, active, margin=0.03, direction="max", noise=NOISE)


# --- the loop spec's shadow --------------------------------------------------------------------------------------------
def test_the_spec_takes_an_optional_shadow_within_its_bounds(tmp_path):
    from loop_wiring_harness import from_template
    from tools import new_loop
    loop = tmp_path / "loop"
    from_template(loop, "loop", lambda target, _env: new_loop.new_loop(target))
    doc = json.loads((loop / "loop.json").read_text(encoding="utf-8"))  # the toy loop (a test copy), as made
    assert loops.parse_loop_spec(json.dumps(doc).encode()).shadow is None
    for good in ({"items": 2, "batches": 1}, {"items": 5000, "batches": 100_000}, {"items": 40, "batches": 3}):
        spec = loops.parse_loop_spec(json.dumps({**doc, "shadow": good}).encode())
        assert spec.shadow == (good["items"], good["batches"])
    for bad in ({"items": 1, "batches": 1}, {"items": 5001, "batches": 1}, {"items": 4, "batches": 0},
                {"items": 4}, {"items": 4, "batches": 1, "seed": 3}, {"items": 4.0, "batches": 1},
                {"items": True, "batches": 1}, [4, 1], "4x1"):
        with pytest.raises(LoopError):
            loops.parse_loop_spec(json.dumps({**doc, "shadow": bad}).encode())


def test_the_shadow_split_is_read_like_any_other_but_only_when_asked_for():
    items = {f"{i:064x}": {"score": 0.5, "pass": True} for i in range(3)}
    doc = {"format": 1, "split": "shadow", "cost_usd": 0.01, "model_calls": 3,
           "runs": [{"metrics": {"score": 0.5}, "items": items, "checks": {}, "slices": {}}]}
    file = loops.read_eval_file(json.dumps(doc).encode(), split="shadow", primary="score", runs=1, items=3)
    assert len(file.item_scores(0)) == 3
    with pytest.raises(LoopError):  # a shadow file never stands in for an unseen one
        loops.read_eval_file(json.dumps(doc).encode(), split="holdout", primary="score", runs=1)
    with pytest.raises(LoopError):
        loops.read_eval_file(json.dumps({**doc, "split": "holdout"}).encode(), split="shadow", primary="score")
    with pytest.raises(LoopError):
        loops.read_eval_file(json.dumps(doc).encode(), split="shadow", primary="score", runs=1, items=4)


# --- the lineage record: promotion lines -------------------------------------------------------------------------------
def created(vid: str, state: str = "approved") -> tuple:
    c, t = vid.split(":")
    return ("entry.created", NOW, {"id": vid, "commit": c, "tree_hash": t, "rules_id": t, "made_from": None,
                                   "parent_id": None, "source": "run", "state": state, "decision": "user",
                                   "was_active": False, "edit": None, "first_seen": NOW})


def numbers(verdict: str = "running", **over) -> dict:
    n = {"pin_hash": "d" * 64, "batch": 1, "items": 40, "needed": 12, "margin": 0.03, "cost_cap_usd": 2.0,
         "spent_usd": 0.0, "verdict": verdict, "mean_diff": None, "lower": None}
    n.update(over)
    return n


def promo(action: str, vid: str, active: str | None, *, purpose="default", shadow=None) -> tuple:
    if purpose == "default":
        purpose = lg.SIGNED_UNDER.get(action)
    return ("promotion", NOW, {"action": action, "id": vid, "active": active, "purpose": purpose, "shadow": shadow})


def fold(events) -> lg.Store:
    return lg.fold(lg.encode_events(events)[0])


def test_go_live_and_revert_move_the_record_and_keep_the_old_one_restorable():
    base = [created(V1), created(V2), created(V3)]
    store = fold(base + [promo("go_live", V1, None)])
    assert store.active == V1 and store.entries[V1]["state"] == "active" and store.entries[V1]["was_active"] is True
    store = fold(base + [promo("go_live", V1, None), promo("go_live", V2, V1)])
    assert store.active == V2
    assert (store.entries[V1]["state"], store.entries[V1]["was_active"]) == ("retired", True)
    assert store.entries[V3]["state"] == "approved" and store.entries[V3]["was_active"] is False
    store = fold(base + [promo("go_live", V1, None), promo("go_live", V2, V1), promo("revert", V1, V2)])
    assert store.active == V1 and store.entries[V2]["state"] == "retired" and store.entries[V2]["was_active"] is True
    assert [p[1] for p in store.promotions] == ["go_live", "go_live", "revert"]


def test_the_highest_used_batch_per_pin_survives_archiving():
    """Fix round 7: the shadow lines of an archived entry go with it; the archive header keeps the highest batch used
    per pin, so the next shadow never gets a used batch again."""
    pin = "d" * 64
    events = [created(V1), created(V2), created(V3), promo("go_live", V1, None),
              promo("shadow_started", V2, V1, shadow=numbers(batch=1)),
              promo("shadow_ended", V2, V1, shadow=numbers("failed", batch=1)),
              promo("shadow_started", V2, V1, shadow=numbers(batch=2)),
              promo("shadow_ended", V2, V1, shadow=numbers("failed", batch=2))]
    store = fold(events)
    assert lg.shadow_batches(store, pin) == {1, 2}
    _archive, live = lg.compact(store, [V2], "0123456789abcdef.archive-1.jsonl", NOW)
    again = lg.fold(live)
    assert V2 not in again.entries and lg.shadow_batches(again, pin) == {2}  # the highest kept: the next is 3
    assert again.archived_batches == {pin: 2} and lg.shadow_batches(again, "e" * 64) == set()
    # archived again: the header carries what it had
    _a, live2 = lg.compact(again, [V3], "0123456789abcdef.archive-2.jsonl", NOW)
    assert lg.fold(live2).archived_batches == {pin: 2}
    # a header with a malformed batch map refuses the file
    for bad in ({pin: 0}, {"x": 1}, {pin: "2"}, [pin]):
        doc = json.loads(live.split(b"\n")[0])
        doc["data"]["shadow_batches"] = bad
        with pytest.raises(lg.LineageError):
            lg.fold(lg.encode_events([("archived", NOW, doc["data"])])[0])


def test_a_shadow_puts_its_version_in_shadow_and_its_end_back_to_approved_with_the_result():
    base = [created(V1), created(V2), promo("go_live", V1, None)]
    running = fold(base + [promo("shadow_started", V2, V1, shadow=numbers())])
    assert running.shadow == V2 and running.entries[V2]["state"] == "shadow" and running.active == V1
    assert running.shadow_results[V2]["verdict"] == "running"
    ended = fold(base + [promo("shadow_started", V2, V1, shadow=numbers()),
                         promo("shadow_ended", V2, V1, shadow=numbers("no_worse", mean_diff=0.01, lower=-0.01,
                                                                       spent_usd=0.4))])
    assert ended.shadow is None and ended.entries[V2]["state"] == "approved" and ended.active == V1
    assert ended.shadow_results[V2]["verdict"] == "no_worse" and ended.shadow_results[V2]["lower"] == -0.01
    assert lg.shadow_batches(ended, "d" * 64) == {1} and not lg.shadow_batches(ended, "e" * 64)
    live = fold(base + [promo("shadow_started", V2, V1, shadow=numbers()),
                        promo("shadow_ended", V2, V1, shadow=numbers("no_worse")), promo("go_live", V2, V1)])
    assert live.active == V2 and live.entries[V1]["state"] == "retired"


@pytest.mark.parametrize("action,purpose", [
    ("go_live", "mc-revert-v1"), ("go_live", "mc-card-v1"), ("go_live", "mc-launch-v1"), ("go_live", None),
    ("revert", "mc-golive-v1"), ("shadow_started", "mc-golive-v1"), ("shadow_started", None),
    ("shadow_ended", "mc-shadow-v1"), ("go_live", "mc-ab-v1"),
])
def test_each_move_is_recorded_only_under_its_own_purpose(action, purpose):
    shadow = numbers("running" if action == "shadow_started" else "worse") if action.startswith("shadow") else None
    with pytest.raises(lg.LineageError):
        fold([created(V1), promo(action, V1, None, purpose=purpose, shadow=shadow)])


@pytest.mark.parametrize("line", [
    promo("go_live", V1, None, shadow=numbers()),  # a go-live carries no shadow numbers
    promo("shadow_started", V1, None, shadow=None),
    promo("shadow_started", V1, None, shadow=numbers("no_worse")),  # a start with a result
    promo("shadow_ended", V1, None, shadow=numbers("running")),  # an end without one
    promo("shadow_ended", V1, None, shadow=numbers("great")),
    promo("shadow_started", V1, None, shadow={**numbers(), "extra": 1}),
    promo("shadow_started", V1, None, shadow=numbers(batch=0)),
    promo("shadow_started", V1, None, shadow=numbers(margin=float("nan"))),
    ("promotion", NOW, {"action": "go_live", "id": V1, "active": None, "purpose": "mc-golive-v1"}),
    ("promotion", NOW, {"action": "delete", "id": V1, "active": None, "purpose": None, "shadow": None}),
    ("promotion", NOW, {"action": "go_live", "id": "x", "active": None, "purpose": "mc-golive-v1", "shadow": None}),
])
def test_a_malformed_promotion_line_refuses_the_whole_file(line):
    with pytest.raises(lg.LineageError):
        fold([created(V1), line])


def test_a_refold_of_the_written_lines_gives_the_same_record():
    events = [created(V1), created(V2), promo("go_live", V1, None),
              promo("shadow_started", V2, V1, shadow=numbers()),
              promo("shadow_ended", V2, V1, shadow=numbers("worse", mean_diff=-0.08, lower=-0.1)),
              promo("go_live", V2, V1), promo("revert", V1, V2)]
    one = fold(events)
    two = lg.fold(lg.encode_events(one.events)[0])
    assert (one.entries, one.active, one.shadow, one.shadow_results) == \
        (two.entries, two.active, two.shadow, two.shadow_results)
    assert one.active == V1 and one.shadow_results[V2]["verdict"] == "worse"


def test_the_signed_under_map_is_the_three_promotion_purposes():
    assert lg.SIGNED_UNDER == {"shadow_started": "mc-shadow-v1", "go_live": "mc-golive-v1", "revert": "mc-revert-v1"}
    assert set(W.PROMOTE_PURPOSE.values()) == set(lg.SIGNED_UNDER.values())
    assert W.CARD_PURPOSE == "mc-card-v1" and W.CARD_PURPOSE not in lg.SIGNED_UNDER.values()


# --- the fixed first lines -----------------------------------------------------------------------------------------------
def test_summary_bound_needs_both_fixed_lines_first_and_exact():
    good = "\n".join([*W.fixed_lines(V2, C1), "Make version 2 live"])
    assert W.summary_bound(good, V2, C1)
    assert W.summary_bound("\n".join([*W.fixed_lines(V2, "none"), "x"]), V2, "none")
    assert not W.summary_bound(good, V3, C1)  # another target
    assert not W.summary_bound(good, V2, C2)  # another active commit
    assert not W.summary_bound("Make version 2 live\n" + good, V2, C1)  # not first
    assert not W.summary_bound("\n".join(W.fixed_lines(V2, C1)), V2, C1)  # nothing after them
    assert not W.summary_bound(good.replace("Target: ", "Target:  "), V2, C1)
    assert not W.summary_bound("\n".join([*W.fixed_lines(V2, "main"), "x"]), V2, "main")  # not a commit
    assert not W.summary_bound("\n".join([*W.fixed_lines("x", C1), "x"]), "x", C1)  # not a version id
    assert not W.summary_bound(None, V2, C1)


@pytest.mark.parametrize("result,plan,sentence,expect", [
    ({"verdict": "no_worse", "items": 40, "lower": -0.01, "margin": 0.03}, None, None, "go_live"),
    ({"verdict": "worse", "items": 40, "lower": -0.08, "margin": 0.03}, None, None, "keep_active"),
    (None, {"items": 40, "noun": "days", "margin": 0.03}, None, "shadow"),  # (5.2 D3q: a plan names its margin)
    (None, None, W.NO_FRESH, "go_live"),
])
def test_the_go_live_question_and_its_recommendation(result, plan, sentence, expect):
    text, recommend = W.golive_words(7, 5, result, plan, sentence, "days")
    assert recommend == expect
    assert "7" in text and len(text) <= 400
    if result is not None:
        assert f"{result['lower']:+.2f}" in text and "-0.03" in text and "40 new days" in text
    if sentence is not None:
        assert sentence in text


# --- server.py's side: the request shapes and the answers it serves ---------------------------------------------------
REPO = "h:c0ffee00c0ffee01"
PID = "8e1f9a0b-0000-4000-8000-0000000000d3"


def test_the_server_forwards_only_the_promotion_shapes():
    from core.agents import api
    good = {"repo": REPO, "action": "go_live", "target": V2, "privacy": "semi"}
    assert api.loop_request("promote_prepare", good) == good
    for bad in ({**good, "action": "ab"}, {**good, "target": "main"}, {**good, "purpose": "mc-golive-v1"},
                {"repo": REPO, "action": "go_live"}, {**good, "repo": "../x"}, {**good, "privacy": "loud"}):
        assert api.loop_request("promote_prepare", bad) is None, bad
    commit = {"prepare_id": PID, "nonce": "0" * 32, "signature": "AA=="}
    assert api.loop_request("promote_commit", commit) == commit
    assert api.loop_request("promote_commit", {**commit, "purpose": "mc-golive-v1"}) is None
    assert api.loop_request("shadow_stop", {"repo": REPO}) == {"repo": REPO}
    assert api.loop_request("shadow_stop", {"repo": REPO, "now": True}) is None


def summary_body(**over) -> dict:
    body = {"ok": True, "prepare_id": PID, "nonce": "ab" * 16, "summary": "\n".join([*W.fixed_lines(V2, C1), "x"]),
            "expires_in_s": 300, "presence": True}
    body.update(over)
    return body


@pytest.mark.parametrize("action,purpose", [("go_live", "mc-golive-v1"), ("revert", "mc-revert-v1"),
                                            ("shadow", "mc-shadow-v1")])
def test_a_promotion_answer_carries_its_own_purpose_or_is_refused(action, purpose):
    from core.agents import api
    status, out = api.loop_reply(api.CollectorAnswer("ok", summary_body(action=action, purpose=purpose), 200),
                                 "promote_prepare")
    assert status == 200 and (out["purpose"], out["action"]) == (purpose, action)
    for wrong in ("mc-card-v1", "mc-launch-v1", "mc-ab-v1", None,
                  *(p for p in ("mc-golive-v1", "mc-revert-v1", "mc-shadow-v1") if p != purpose)):
        status, _ = api.loop_reply(api.CollectorAnswer("ok", summary_body(action=action, purpose=wrong), 200),
                                   "promote_prepare")
        assert status != 200, wrong


def test_a_card_answer_passes_on_the_card_purpose_only():
    from core.agents import api
    status, out = api.loop_reply(api.CollectorAnswer("ok", summary_body(purpose="mc-card-v1"), 200), "card_prepare")
    assert status == 200 and out["purpose"] == "mc-card-v1" and "action" not in out
    # 5.2 FX2 (D9 S-L1): an answer without the card purpose (a steered one naming a real launch's id, nonce and summary,
    # or a missing purpose, the old 5.1 fallback) is refused, so the app never signs it under the launch purpose
    for wrong in ("mc-golive-v1", "mc-launch-v1", "mc-ab-v1", "x", "", None, ["mc-card-v1"]):
        status, out = api.loop_reply(api.CollectorAnswer("ok", summary_body(purpose=wrong), 200), "card_prepare")
        assert status == 502 and out["detail"]["error"] == "collector unverified" and "purpose" not in out, wrong
    absent = summary_body()
    status, out = api.loop_reply(api.CollectorAnswer("ok", absent, 200), "card_prepare")
    assert status == 502 and "purpose" not in out
    launch = {**summary_body(purpose="mc-golive-v1"), "launch_id": PID}
    _s, out = api.loop_reply(api.CollectorAnswer("ok", launch, 200), "prepare")
    assert "purpose" not in out


def test_the_promotion_commit_answer_is_rechecked():
    from core.agents import api
    status, out = api.loop_reply(api.CollectorAnswer("ok", {"ok": True, "action": "revert", "target": V1,
                                                            "active": V1, "ref": "differs"}, 200), "promote_commit")
    assert status == 200 and out == {"ok": True, "action": "revert", "target": V1, "active": V1, "ref": "differs"}
    _s, out = api.loop_reply(api.CollectorAnswer("ok", {"ok": True, "action": "x", "target": "x", "active": "x",
                                                        "ref": "y"}, 200), "promote_commit")
    assert out["action"] == "go_live" and out["target"] is None and out["active"] is None and out["ref"] == "unknown"
