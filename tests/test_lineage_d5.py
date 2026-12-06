"""5.2 D5: the lineage's A/B lines (core/agents/lineage.py): typed, numbers and ids only, one A/B per repo, its start under
its own purpose (mc-ab-v1) and refold-safe (the file folds back to the same answers, and a line out of turn refuses the
whole file)."""
from __future__ import annotations

import pytest

from core.agents import lineage as lg

VA, VB = f"{'1' * 40}:none", f"{'2' * 40}:none"
ID1, ID2 = "0123456789abcdef", "fedcba9876543210"


def ab_line(action="ab_started", ab_id=ID1, *, a=VA, b=VB, split="dev", verdict=None, **numbers):
    started = action == "ab_started"
    nums = {"pin_hash": "c" * 64, "items": 4, "cost_cap_usd": 2.0, "spent_usd": 0.0, "looks": 0,
            "verdict": verdict or ("running" if started else "ended_early"), "improvement": None, "bar": None,
            "a_mean": None, "b_mean": None, **numbers}
    return ("ab", 5_000_000.0, {"ab_id": ab_id, "action": action, "a": a, "b": b, "split": split,
                                "purpose": lg.AB_PURPOSE if started else None, "numbers": nums})


def raw_of(events) -> bytes:
    """The file's bytes with a good hash chain: only the fold's own rules can refuse it."""
    return lg.encode_events(events)[0]


ANSWER = ab_line("ab_ended", verdict="better", spent_usd=0.02, looks=2, improvement=0.2, bar=0.05, a_mean=0.5,
                 b_mean=0.7)


def test_ab_lines_fold_back_to_the_same_answers():
    events = [ab_line(), ANSWER, ab_line(ab_id=ID2, split="holdout")]
    raw = raw_of(events)
    store = lg.fold(raw)
    assert store.ab == ID2
    answer = store.ab_results[ID1]
    assert answer["action"] == "ab_ended" and answer["numbers"]["verdict"] == "better"
    assert answer["numbers"]["looks"] == 2 and answer["numbers"]["improvement"] == 0.2
    assert lg.fold(raw).ab_results == store.ab_results
    # written through the store (to_append + advance), the same as folding the file
    live = lg.Store()
    data, seq, last = lg.to_append(live, events)
    lg.advance(live, events, seq, last)
    assert data == raw and live.ab_results == store.ab_results and live.ab == store.ab
    assert lg.AB_PURPOSE == "mc-ab-v1" and "ab" in lg.EVENT_TYPES


@pytest.mark.parametrize("events, words", [
    ([ab_line(), ab_line(ab_id=ID2)], "while one runs"),  # one per repo
    ([ab_line(), ab_line("ab_ended"), ab_line()], "started twice"),
    ([ab_line("ab_ended")], "not the running one"),  # an end with no start
    ([ab_line(), ab_line("ab_ended", ab_id=ID2)], "not the running one"),
    ([ab_line(), ab_line("ab_ended", b=f"{'3' * 40}:none")], "not the running one"),  # another pair
    ([ab_line(), ab_line("ab_ended", split="holdout")], "not the running one"),
    ([ab_line(), ab_line("ab_ended", pin_hash="d" * 64)], "not the running one"),
])
def test_ab_lines_out_of_turn_refuse_the_file(events, words):
    with pytest.raises(lg.LineageError, match=words):
        lg.fold(raw_of(events))


@pytest.mark.parametrize("change", [
    {"purpose": "mc-shadow-v1"}, {"purpose": None}, {"split": "train"}, {"split": "shadow"}, {"a": VB},
    {"ab_id": "XYZ"}, {"action": "ab_paused"}, {"slice": "beta"}, {"a": "not an id"},
])
def test_an_ab_start_of_the_wrong_shape_or_purpose_is_refused(change):
    etype, at, data = ab_line()
    with pytest.raises(lg.LineageError):
        lg.fold(raw_of([(etype, at, {**data, **change})]))


@pytest.mark.parametrize("numbers", [
    {"verdict": "better"},  # an answer without its improvement and bar
    {"verdict": "running"},  # an end that says it runs
    {"verdict": "ended_early", "improvement": 0.1, "bar": 0.05},  # numbers with no answer
    {"looks": -1}, {"spent_usd": -0.01}, {"items": 1.5}, {"pin_hash": "short"}, {"name": "beta"},
])
def test_an_ab_end_with_wrong_numbers_is_refused(numbers):
    etype, at, data = ab_line("ab_ended")
    with pytest.raises(lg.LineageError):
        lg.fold(raw_of([ab_line(), (etype, at, {**data, "numbers": {**data["numbers"], **numbers}})]))


def test_an_ab_end_carries_no_purpose_and_its_start_must_say_running():
    etype, at, data = ab_line("ab_ended")
    with pytest.raises(lg.LineageError, match="purpose"):
        lg.fold(raw_of([ab_line(), (etype, at, {**data, "purpose": lg.AB_PURPOSE})]))
    etype, at, data = ab_line()
    with pytest.raises(lg.LineageError, match="verdict"):
        lg.fold(raw_of([(etype, at, {**data, "numbers": {**data["numbers"], "verdict": "better", "improvement": 0.1,
                                                         "bar": 0.05}})]))


def test_ab_lines_have_no_entry_id_so_compaction_never_archives_them():
    events = [ab_line(), ANSWER]
    assert all("id" not in data for _t, _a, data in events)
    store = lg.fold(raw_of(events))
    view = lg.ab_view(store, 10)
    assert view["running"] is None and [r["ab_id"] for r in view["results"]] == [ID1]
