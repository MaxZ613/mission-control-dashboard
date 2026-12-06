"""5.2 LX: the A/B pickers' options carry the run each version's number comes from, that run's start, the version's best
known check score and one fixed outcome word, so the same number from two runs can't be confused (user friction,
2026-11-30: "version 6, 5, 4, 3, 2, 1, 5, 4, 3, 2, 5, 4, 3, 2, 1"). Synthetic entries only."""
from __future__ import annotations

import json
import re

from core.agents import lineage as lg
from core.agents import loop_wiring as W

RUN_IDS = ["r" * 31 + str(i) for i in range(3)]  # shape only; never served


def app(run: int, number: int, *, at: float | str, dev=None, status="candidate") -> dict:
    return {"run_id": RUN_IDS[run], "number": number, "proposed_at": at, "status": status,
            "scores": {"train": None, "dev": dev, "holdout": None}}


def entry(eid: str, state: str, apps: list, was_active=False) -> dict:
    return {"id": eid, "state": state, "was_active": was_active, "appearances": apps}


def three_runs() -> list:
    """Three runs whose numbers overlap (1-6, 2-5, 1-5), started on days 1, 5 and 9; newest entry first."""
    out = []
    seq = 0
    for run, (lo, hi), day in ((0, (1, 6), 1), (1, (2, 5), 5), (2, (1, 5), 9)):
        for n in range(lo, hi + 1):
            out.append((seq, entry(f"{run}-{n}", "rejected", [app(run, n, at=day * 86400.0 + n, dev=0.5 + n / 100)])))
            seq += 1
    return [e for _s, e in sorted(out, key=lambda p: p[0], reverse=True)]


def options(entries: list) -> list:
    return W.ab_options(entries, {e["id"]: W.LoopWiring._number_of(e) for e in entries})


def test_three_overlapping_runs_are_told_apart_by_run_ordinal_and_start():
    got = options(three_runs())
    assert len(got) == 15
    pairs = [(o["run"], o["number"]) for o in got]
    assert len(set(pairs)) == 15  # the same number never repeats inside one run
    assert {o["run"] for o in got} == {1, 2, 3}
    assert got[0]["run"] == 3 and got[0]["number"] == 5  # newest first, the newest run is numbered highest
    starts = {o["run"]: o["run_started"] for o in got}
    assert starts == {1: 86401.0, 2: 5 * 86400.0 + 2, 3: 9 * 86400.0 + 1}  # the run's first proposed version


def test_runs_are_ordered_by_start_not_by_id():
    late_first_id = [entry("a", "rejected", [app(0, 1, at=900.0)]), entry("b", "rejected", [app(2, 1, at=100.0)])]
    got = {o["id"]: o["run"] for o in options(late_first_id)}
    assert got == {"b": 1, "a": 2}


def test_the_check_score_is_the_best_known_in_its_run_by_the_loops_direction_and_none_when_never_scored():
    # the same version tried twice in run 1 (numbers 3 and 5) and once in run 2 (a score from another run is not used)
    two = entry("x", "approved", [app(0, 3, at=1.0, dev=0.61), app(0, 5, at=2.0, dev=0.777),
                                  app(1, 4, at=9.0, dev=0.95)])
    none = entry("y", "candidate", [app(1, 5, at=3.0)])
    got = {o["id"]: o for o in options([none, two])}
    assert got["x"]["check"] == 0.777 and got["y"]["check"] is None
    assert got["x"]["number"] == 3 and got["x"]["run"] == 1  # the run its shown number comes from
    low = {o["id"]: o for o in W.ab_options([none, two], {"x": 3, "y": 5}, "min")}
    assert low["x"]["check"] == 0.61  # on a "min" loop the best is the lowest


def test_the_run_is_the_one_the_shown_number_comes_from_and_the_oldest_when_two_runs_share_it():
    later_lower = entry("a", "approved", [app(0, 4, at=1.0), app(1, 2, at=50.0)])  # shown as version 2: run 2's number
    shared = entry("b", "retired", [app(0, 1, at=0.5, status="start"), app(1, 1, at=40.0, status="start")])
    got = {o["id"]: o for o in options([later_lower, shared])}
    assert (got["a"]["number"], got["a"]["run"]) == (2, 2)
    assert (got["b"]["number"], got["b"]["run"], got["b"]["run_started"]) == (1, 1, 0.5)


def test_the_outcome_is_one_fixed_word_for_each_state():
    cases = {
        "live": entry("a", "active", [app(0, 1, at=1.0)], was_active=True),
        "approved": entry("b", "approved", [app(0, 2, at=2.0)]),
        "approved-shadow": entry("c", "shadow", [app(0, 3, at=3.0)]),
        "approved-retired": entry("d", "retired", [app(0, 4, at=4.0)], was_active=True),
        "scored-start": entry("e", "retired", [app(0, 5, at=5.0, status="start")]),
        "rejected": entry("f", "rejected", [app(0, 6, at=6.0, status="turned_down")]),
        "crashed": entry("g", "rejected", [app(0, 7, at=7.0, status="crashed")]),
        "scored": entry("h", "candidate", [app(0, 8, at=8.0)]),
    }
    got = {o["id"]: o["outcome"] for o in options(list(cases.values()))}
    assert got == {"a": "live", "b": "approved", "c": "approved", "d": "approved", "e": "scored", "f": "rejected",
                   "g": "crashed", "h": "scored"}
    assert set(got.values()) <= set(W.AB_OUTCOMES)


def test_an_unrecorded_time_or_run_gives_none_and_never_text():
    no_time = entry("a", "candidate", [app(0, 1, at=lg.NOT_RECORDED)])
    no_run = entry("b", "candidate", [{**app(1, 1, at=5.0), "run_id": lg.NOT_RECORDED}])
    got = {o["id"]: o for o in options([no_time, no_run])}
    assert got["a"]["run"] == 1 and got["a"]["run_started"] is None
    assert got["b"]["run"] is None and got["b"]["run_started"] is None


def test_options_hold_numbers_ids_and_fixed_words_only_and_stay_capped():
    many = [entry(f"e{i}", "rejected", [app(0, i + 1, at=float(i), dev=0.5)]) for i in range(W.MAX_AB_OPTIONS + 7)]
    got = options(many[::-1])
    assert len(got) == W.MAX_AB_OPTIONS
    for o in got:
        assert set(o) == {"id", "number", "state", "run", "run_started", "check", "outcome"}
        assert o["state"] in lg.STATES and o["outcome"] in W.AB_OUTCOMES
        assert all(v is None or isinstance(v, (int, float)) for k, v in o.items() if k in ("run", "run_started",
                                                                                         "check", "number"))
    text = json.dumps(got)
    assert not any(r in text for r in RUN_IDS)  # run ids never reach the page
    assert not re.search(r"rrrr", text)
