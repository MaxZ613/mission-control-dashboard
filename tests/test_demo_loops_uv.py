"""Stage 5.2 UV: the demo server's trust state (docs/briefs/s5-2-uv-loop-trust-phone.md). POST /api/demo/loops/trust
puts the realistic loop (the approved calendar run) into a busy, untidy shape for the loop page's trust parts: its
approved version in a running shadow test (which blocks the rest), two A/B answers, twelve declared slices with the weak
count moving between versions, versions that cost differently per run and one with no check score, and the looks past
the warning point. Everything stays in the collector's shapes and passes the server's re-check; a reset puts it back.
Synthetic demo state only.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import api, loop_gates  # noqa: E402
from tools import demo_loops as dl  # noqa: E402

NOW = 2_000_000_000.0


def demo() -> dl.DemoLoops:
    return dl.DemoLoops(clock=lambda: NOW)


def approved_run(d: dl.DemoLoops) -> str:
    return next(rid for rid, e in d.loops.items() if e.get("key") == "approved")


def test_before_the_trust_route_nothing_changes_no_shadow_and_nothing_blocked():
    d = demo()
    detail = d.detail(approved_run(d))
    assert detail["promotion"]["shadow"] is None and detail["promotion"]["blocked"] is None
    assert [c["state"] for c in detail["promotion"]["candidates"]] == ["approved"]
    assert detail["slices"] is None and detail["hygiene"]["state"] == "ok"
    assert detail["ab"]["results"] == []


def test_the_trust_state_runs_a_shadow_that_blocks_and_has_no_waiting_candidate():
    d = demo()
    assert d.show_trust() is True
    p = d.detail(approved_run(d))["promotion"]
    assert p["blocked"] == "shadow_running"
    assert p["shadow"]["number"] == 2 and p["shadow"]["step"] == "active"
    assert p["shadow"]["spent_usd"] < p["shadow"]["cost_cap_usd"]
    assert p["candidates"] == []  # version 2 is in its shadow test, not waiting
    assert p["active"]["number"] == 1
    # a go-live or a revert is refused while it runs, as the collector refuses it
    status, body = d.prepare_promotion({"repo": dl.REPO_CAL, "action": "go_live", "target": p["shadow"]["target"]})
    assert status == 409 and body["detail"]["error"] == "shadow running"


def test_ending_the_shadow_early_puts_the_version_back_to_waiting():
    d = demo()
    d.show_trust()
    status, _ = d.stop_shadow({"repo": dl.REPO_CAL})
    assert status == 200
    p = d.detail(approved_run(d))["promotion"]
    assert p["shadow"] is None and p["blocked"] is None
    assert [(c["number"], c["state"]) for c in p["candidates"]] == [(2, "approved")]


def test_the_slices_follow_the_collectors_own_weakness_rule_and_the_weak_count_moves():
    d = demo()
    d.show_trust()
    detail = d.detail(approved_run(d))
    assert detail["slices"]["count"] == len(detail["slices"]["names"]) == 12
    assert [(w["version"], w["weak"]) for w in detail["weakness"]] == [(1, 0), (2, 1), (4, 2)]
    margin = detail["slices"]["margin"]
    for w in detail["weakness"]:
        scores = {detail["slices"]["names"][r["slice"] - 1]: r["score"] for r in w["rows"]}
        again = loop_gates.weakness(scores, names=detail["slices"]["names"], margin=margin, direction="max")
        assert again == {k: w[k] for k in again}
        assert w["weak"] == sum(1 for r in w["rows"] if r["gap"] > margin)
    assert detail["slices_ignored"] == 2


def test_the_trade_off_costs_differ_and_an_unscored_version_has_no_check_score():
    d = demo()
    d.show_trust()
    points = d.detail(approved_run(d))["tradeoff"]["points"]
    assert len({p["cost_per_run"] for p in points}) == len(points)
    assert [p["version"] for p in points if p["check"] is None] == [3]


def test_the_looks_are_past_the_warning_point_in_the_collectors_words():
    d = demo()
    d.show_trust()
    h = d.detail(approved_run(d))["hygiene"]
    assert h["state"] == loop_gates.look_state(h["looks"], h["warn_at"], h["fresh_at"]) == "warn"
    assert h["line"] == f"{h['looks']} looks at {h['unseen']} unseen days: results are starting to fit these days"


def test_two_ab_answers_newest_first_and_the_detail_passes_the_servers_recheck():
    d = demo()
    d.show_trust()
    detail = d.detail(approved_run(d))
    assert [r["verdict"] for r in detail["ab"]["results"]] == ["within_noise", "better"]
    api._loop_json(detail)  # raises on anything the server would refuse to serve


def test_a_reset_puts_the_realistic_loop_back():
    d = demo()
    d.show_trust()
    d.reset()
    detail = d.detail(approved_run(d))
    assert detail["promotion"]["shadow"] is None and detail["slices"] is None
    assert detail["hygiene"]["state"] == "ok" and detail["ab"]["results"] == []


def test_after_the_approved_version_went_live_the_trust_route_does_nothing_and_never_fails():
    d = demo()
    state = d.promotions[approved_run(d)]
    for v in state["versions"]:
        if v["state"] == "approved":
            v["state"] = "active"
    assert d.show_trust() is False
    assert state["shadow"] is None


def test_the_route_is_served_and_says_whether_it_did_anything():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    d = dl.add_loop_routes(app, demo())
    client = TestClient(app)
    assert client.post("/api/demo/loops/trust").json() == {"ok": True}
    assert d.promotions[approved_run(d)]["shadow"] is not None
    d.promotions.clear()
    assert client.post("/api/demo/loops/trust").json() == {"ok": False}
