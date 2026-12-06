"""Stage 5.2 LXd: the demo server's A/B view sends what the collector's ab_options adds since LX (the run, its start,
the best check score and the fixed outcome word), so a browser check covers the grouped A/B pickers
(docs/briefs/s5-2-lx2-activity-fold.md). Synthetic demo state only; nothing is launched or read from disk but the
committed fixtures.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import loop_wiring  # noqa: E402
from tools import demo_loops as dl  # noqa: E402

NOW = 2_000_000_000.0


class Clock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


def approved_run(demo: dl.DemoLoops) -> str:
    return next(rid for rid, e in demo.loops.items() if e.get("key") == "approved")


def options(demo: dl.DemoLoops) -> list[dict]:
    return demo.detail(approved_run(demo))["ab"]["options"]


def test_options_carry_the_collector_fields_and_nothing_else():
    """The same keys as loop_wiring.ab_options makes (no run id, path or free text), with the fixed outcome words."""
    demo = dl.DemoLoops(clock=Clock(NOW))
    entry = {"id": "x", "state": "active", "appearances": [{"run_id": "r1", "number": 1, "scores": {"dev": 0.5},
                                                             "at": 1.0}]}
    collector = loop_wiring.ab_options([entry], {"x": 1})
    for o in options(demo):
        assert set(o) == set(collector[0]), o
        assert o["outcome"] in loop_wiring.AB_OUTCOMES
        assert o["run"] in (1, 2)
        assert o["check"] is None or isinstance(o["check"], float)


def test_two_runs_whose_numbers_overlap_newest_run_first():
    demo = dl.DemoLoops(clock=Clock(NOW))
    got = [(o["run"], o["number"], o["outcome"], o["check"]) for o in options(demo)]
    assert got == [(2, 2, "approved", 0.65), (2, 1, "live", 0.6),
                   (1, 4, "rejected", 0.66), (1, 3, "crashed", None), (1, 2, "scored", 0.63)]
    ids = [o["id"] for o in options(demo)]
    assert len(set(ids)) == len(ids)  # version 2 of each run is its own version


def test_the_fixture_runs_check_scores_come_from_its_chart():
    demo = dl.DemoLoops(clock=Clock(NOW))
    points = {p["version"]: p["check"] for p in demo.loops[approved_run(demo)]["detail"]["chart"]["points"]}
    for o in options(demo):
        if o["run"] == 2:
            assert o["check"] == round(points[o["number"]], 6)


def test_run_starts_move_with_the_clock_and_the_earlier_run_started_before():
    clock = Clock(NOW)
    demo = dl.DemoLoops(clock=clock)
    first = {o["run"]: o["run_started"] for o in options(demo)}
    assert first[1] == first[2] - dl.EARLIER_RUN_AGE_S
    clock.now += 3600
    later = {o["run"]: o["run_started"] for o in options(demo)}
    assert later[2] == first[2] + 3600 and later[1] == first[1] + 3600


def test_no_run_start_when_the_fixture_has_none():
    demo = dl.DemoLoops(clock=Clock(NOW))
    state = demo.promotions[approved_run(demo)]
    assert {o["run_started"] for o in dl.ab_view(state)["options"]} == {None}


def test_going_live_moves_the_outcome_words_like_the_collector():
    demo = dl.DemoLoops(clock=Clock(NOW))
    state = demo.promotions[approved_run(demo)]
    target = next(v for v in state["versions"] if v["state"] == "approved")
    status, prepared = demo.prepare_promotion({"repo": state["repo"], "action": "go_live", "target": target["id"]})
    assert status == 200
    status, _ = demo.commit_promotion({"prepare_id": prepared["prepare_id"], "nonce": prepared["nonce"],
                                       "signature": "s"})
    assert status == 200
    words = {(o["run"], o["number"]): o["outcome"] for o in options(demo)}
    assert words[(2, 2)] == "live" and words[(2, 1)] == "approved"  # the old live one was active: approved
    assert words[(1, 4)] == "rejected" and words[(1, 3)] == "crashed"


def test_going_live_and_putting_back_never_offer_the_earlier_runs_versions():
    demo = dl.DemoLoops(clock=Clock(NOW))
    view = demo.detail(approved_run(demo))["promotion"]
    earlier = {o["id"] for o in options(demo) if o["run"] == 1}
    assert not earlier & {c["id"] for c in view["candidates"]}
    assert not earlier & {r["id"] for r in view["reverts"]}
    assert view["active"]["number"] == 1


def test_an_ab_across_runs_can_be_prepared():
    demo = dl.DemoLoops(clock=Clock(NOW))
    state = demo.promotions[approved_run(demo)]
    opts = options(demo)
    a = next(o for o in opts if o["run"] == 1 and o["number"] == 2)
    b = next(o for o in opts if o["run"] == 2 and o["number"] == 2)
    status, body = demo.prepare_ab({"repo": state["repo"], "a": a["id"], "b": b["id"], "split": "dev"})
    assert status == 200 and "A/B: version 2 against version 2" in body["summary"]
