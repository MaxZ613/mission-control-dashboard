"""5.2 D6 (docs/briefs/s5-2-d6-hygiene.md): unseen-set hygiene, the pure parts.

The look limits and the fixed look state (loop_gates), loop.json's `look_limits`, the eval file's `dataset` block (the
grader contract D6x must meet), the reason rule, the lineage's `dataset` line (folding, order, privacy shape), the looks
per dataset segment, the loop page's hygiene view and the "unseen items worn" advice. The wiring's side is in
tests/test_loop_d6_wiring.py.
"""
from __future__ import annotations

import json

import pytest

from core.agents import lineage as lg
from core.agents import loop_gates as G
from core.agents import loop_runner as lr
from core.agents import loops

PIN = "a" * 64
OTHER_PIN = "b" * 64


# --- the limits and the state ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("n, limits", [(12, (6, 12)), (5, (3, 5)), (4, (2, 4)), (2, (1, 2)), (3, (2, 3)), (1, (1, 1))])
def test_the_default_limits_are_sized_to_the_unseen_set(n, limits):
    assert G.look_limits(n) == limits


def test_an_override_replaces_both_limits_and_a_bad_count_is_refused():
    assert G.look_limits(12, (2, 9)) == (2, 9)
    for bad in (0, -1, True, 2.0, None):
        with pytest.raises(loops.LoopError):
            G.look_limits(bad)


@pytest.mark.parametrize("warn, fresh, cases", [
    (6, 12, {0: "ok", 5: "ok", 6: "warn", 7: "warn", 11: "warn", 12: "fresh_set_needed", 13: "fresh_set_needed"}),
    (3, 5, {2: "ok", 3: "warn", 4: "warn", 5: "fresh_set_needed", 6: "fresh_set_needed"}),  # odd: ceil(5 / 2)
    (2, 9, {1: "ok", 2: "warn", 8: "warn", 9: "fresh_set_needed"}),  # an override
])
def test_the_state_at_and_on_either_side_of_both_limits(warn, fresh, cases):
    for looks, state in cases.items():
        assert G.look_state(looks, warn, fresh) == state, looks
    assert set(cases.values()) <= set(G.LOOK_STATES) == {"ok", "warn", "fresh_set_needed"}


# --- loop.json's look_limits ------------------------------------------------------------------------------------------------
def spec_doc(**over) -> dict:
    doc = {"name": "toy", "goal": "Answer questions", "item_noun": "question", "primary": "accuracy", "direction": "max",
           "baseline": "initial", "splits": {"train": 6, "dev": 4, "holdout": 12}, "rung": "5A", "budgets": {},
           "models": {"proposer": "sonnet", "eval": "haiku"}, "runs_candidate_code": False}
    doc.update(over)
    return doc


def parse(**over) -> loops.LoopSpec:
    return loops.parse_loop_spec(json.dumps(spec_doc(**over)).encode())


def test_look_limits_are_optional_and_read_as_warn_and_fresh_set():
    assert "look_limits" in loops.SPEC_OPTIONAL and parse().look_limits is None
    assert parse(look_limits={"warn": 4, "fresh_set": 9}).look_limits == (4, 9)
    assert parse(look_limits={"warn": 1, "fresh_set": 2}).look_limits == (1, 2)
    top = loops.LOOK_LIMIT_MAX
    assert parse(look_limits={"warn": top - 1, "fresh_set": top}).look_limits == (top - 1, top)


@pytest.mark.parametrize("bad", [
    {"warn": 6, "fresh_set": 6}, {"warn": 7, "fresh_set": 6}, {"warn": 0, "fresh_set": 6}, {"warn": 3},
    {"warn": 3, "fresh_set": 6, "x": 1}, {"warn": 3.0, "fresh_set": 6}, {"warn": True, "fresh_set": 6},
    {"warn": 3, "fresh_set": loops.LOOK_LIMIT_MAX + 1}, [3, 6], "3,6", None])
def test_bad_look_limits_are_refused(bad):
    with pytest.raises(loops.LoopError, match="look_limits"):
        parse(look_limits=bad)


# --- the eval file's dataset block (the contract D6x meets) --------------------------------------------------------------
def eval_raw(dataset=None, split="holdout", items=2) -> bytes:
    run = {"metrics": {"accuracy": 0.5}, "checks": {}, "slices": {},
           "items": {f"{i:064x}": {"score": 0.5, "pass": True} for i in range(items)}}
    doc = {"format": 1, "split": split, "runs": [run], "cost_usd": 0.0, "model_calls": 0}
    if dataset is not None:
        doc["dataset"] = dataset
    return json.dumps(doc).encode()


def read(dataset=None) -> loops.EvalFile:
    return loops.read_eval_file(eval_raw(dataset), split="holdout", primary="accuracy")


def test_an_eval_file_without_a_dataset_block_reads_as_before():
    assert read().dataset is None


def test_the_dataset_block_reads_the_version_and_only_the_counts_sent():
    full = read({"version": "2026.12.v3", "reason": "split_moved", "moved_from_unseen": 2, "new_items": 3,
                 "to_shadow": 1}).dataset
    assert full == loops.DatasetReport("2026.12.v3", "split_moved", 2, 3, 1)
    part = read({"version": "v1"}).dataset
    assert (part.version, part.reason, part.moved_from_unseen, part.new_items, part.to_shadow) == ("v1", None, None,
                                                                                                    None, None)
    assert read({"version": "v1", "moved_from_unseen": 0}).dataset.moved_from_unseen == 0


@pytest.mark.parametrize("bad", [
    {}, {"reason": "re_export"}, {"version": ""}, {"version": "has space"}, {"version": "x" * 41},
    {"version": "a/b"}, {"version": 3}, {"version": "v1", "reason": "moved"}, {"version": "v1", "new_items": -1},
    {"version": "v1", "to_shadow": True}, {"version": "v1", "moved_from_unseen": 1.5},
    {"version": "v1", "moved_from_unseen": loops.MAX_DATASET_COUNT + 1}, {"version": "v1", "day": "monday"},
    {"version": "v1", "unseen_kept": 2}, ["v1"], "v1"])
def test_a_bad_dataset_block_refuses_the_file(bad):
    with pytest.raises(loops.LoopError, match="dataset"):
        read(bad)


# --- the reason --------------------------------------------------------------------------------------------------------------
def test_the_grader_reason_wins_else_it_is_read_from_the_counts_else_unknown():
    assert G.dataset_reason("re_export", 3, 4) == "re_export"
    assert G.dataset_reason(None, 2, 5) == "split_moved"  # moved former unseen items: the split moved
    assert G.dataset_reason(None, 0, 5) == "items_added"
    assert G.dataset_reason(None, None, 1) == "items_added"
    assert G.dataset_reason(None, 0, 0) == "unknown"
    assert G.dataset_reason(None, None, None) == "unknown"
    assert set(loops.DATASET_REASONS) == {"re_export", "split_moved", "items_added", "unknown"}


# --- the lineage's dataset lines -----------------------------------------------------------------------------------------------
H1, H2, H3 = (lg.dataset_hash(PIN, v) for v in ("v1", "v2", "v3"))
NR = lg.NOT_REPORTED


def seen(pin=PIN, new=None, **over) -> dict:
    data = {"pin_hash": pin, "action": "seen", "old": None, "new": new or lg.dataset_hash(pin, "v1"), "segment": 1,
            "reason": None, "version": 1, "looks_at": 0, "moved_from_unseen": NR, "looks_carried": NR,
            "new_items": NR, "to_shadow": NR, "shadow_waiting": False}
    data.update(over)
    return data


def changed(old, new, segment, looks_at, pin=PIN, **over) -> dict:
    data = {"pin_hash": pin, "action": "changed", "old": old, "new": new, "segment": segment, "reason": "split_moved",
            "version": 3, "looks_at": looks_at, "moved_from_unseen": 2, "looks_carried": 4, "new_items": 2,
            "to_shadow": 0, "shadow_waiting": False}
    data.update(over)
    return data


def fold(*datas) -> lg.Store:
    raw, _seq, _last = lg.encode_events([("dataset", 100.0 + i, d) for i, d in enumerate(datas)])
    return lg.fold(raw)


def test_the_dataset_hash_is_salted_by_the_pin_and_never_the_string():
    assert H1 != H2 and lg.dataset_hash(OTHER_PIN, "v1") != H1
    assert len(H1) == 64 and "v1" not in H1
    assert lg.dataset_hash(PIN, "v1") == H1  # the same version under the same pin: the same hash (a restart agrees)


def test_seen_then_changed_lines_fold_into_segments_per_pin_and_refold_the_same():
    store = fold(seen(), changed(H1, H2, 2, 4), seen(pin=OTHER_PIN), changed(H2, H3, 3, 9, reason="unknown",
                                                                            moved_from_unseen=NR, looks_carried=NR))
    assert [s["segment"] for s in store.datasets[PIN]] == [1, 2, 3]
    assert [s["reason"] for s in store.datasets[PIN]] == [None, "split_moved", "unknown"]
    assert len(store.datasets[OTHER_PIN]) == 1
    raw, _s, _l = lg.encode_events(store.events)
    assert lg.fold(raw).datasets == store.datasets


@pytest.mark.parametrize("lines", [
    [changed(H1, H2, 2, 4)],  # a change before the pin's first version
    [seen(), seen(new=H2)],  # seen twice
    [seen(), changed(H3, H2, 2, 4)],  # from a version the pin does not have now
    [seen(), changed(H1, H2, 3, 4)],  # a segment skipped
    [seen(), changed(H1, H2, 2, 4), changed(H1, H3, 3, 6)],  # from the old version again
])
def test_a_dataset_change_out_of_order_refuses_the_file(lines):
    with pytest.raises(lg.LineageError, match="out of order"):
        fold(*lines)


@pytest.mark.parametrize("data", [
    seen(new="v1"),  # a raw version string, never stored
    seen(new="canary_dentist_visit"),
    seen(reason="re_export"),  # the first version has no reason
    seen(segment=2),
    seen(looks_carried=3),  # nothing to carry from on the first version
    seen(old=H2),
    changed(H1, H1, 2, 4),  # a change to the same version
    changed(H1, H2, 2, 4, reason="moved"),
    changed(H1, H2, 2, 4, reason=None),
    changed(H1, H2, 2, 4, moved_from_unseen=NR),  # carried looks without the moved count: a guess
    changed(H1, H2, 2, 4, looks_carried=NR),  # the moved count without its carried looks
    changed(H1, H2, 2, -1),
    changed(H1, H2, 2, 4, new_items=-2),
    changed(H1, H2, 2, 4, to_shadow="two"),
    changed(H1, H2, 2, 4, shadow_waiting=1),
    changed(H1, H2, 2, 4, version=0),
    {**changed(H1, H2, 2, 4), "day": "monday"},
])
def test_a_dataset_line_of_the_wrong_shape_is_refused(data):
    with pytest.raises(lg.LineageError):
        lg.encode_events([("dataset", 1.0, data)])


def test_dataset_lines_survive_the_cap_compaction_and_carry_no_entry_id():
    entry = {"id": f"{'c' * 40}:{'d' * 64}", "commit": "c" * 40, "tree_hash": "d" * 64, "rules_id": "d" * 64,
             "made_from": None, "parent_id": None, "source": "run", "state": "rejected", "decision": "gate",
             "was_active": False, "edit": None, "first_seen": 1.0}
    raw, _s, _l = lg.encode_events([("entry.created", 1.0, entry), ("dataset", 2.0, seen()),
                                    ("dataset", 3.0, changed(H1, H2, 2, 4))])
    store = lg.fold(raw)
    _archive, live = lg.compact(store, [entry["id"]], "0123456789abcdef.archive-1.jsonl", 9.0)
    assert lg.fold(live).datasets == store.datasets


# --- looks per segment, the view and the advice -----------------------------------------------------------------------------
def test_looks_are_counted_per_dataset_version():
    store = fold(seen(), changed(H1, H2, 2, 4), changed(H2, H3, 3, 9, looks_carried=5))
    view = lg.dataset_view(store, PIN, 12)
    assert [s["looks"] for s in view["segments"]] == [4, 5, 3]  # 0-4, 4-9, 9-now (12)
    assert view["looks"] == 3 and view["segment"] == 3
    assert view["segments"][1]["looks_carried"] == 4 and view["segments"][1]["moved_from_unseen"] == 2
    # no segment recorded: every look is the current version's; another pin's segments are not this one's
    assert lg.dataset_view(None, PIN, 7) == {"segment": None, "looks": 7, "segments": []}
    assert lg.dataset_view(store, OTHER_PIN, 7)["looks"] == 7
    # a look count below a segment's start (a state file lost) never reads negative
    assert lg.dataset_view(store, PIN, 2)["looks"] == 0


def test_the_hygiene_view_has_the_fixed_state_its_numbers_and_one_line():
    ok = lg.hygiene_view(None, PIN, 5, 12, None, "days")
    assert (ok["state"], ok["looks"], ok["warn_at"], ok["fresh_at"], ok["line"]) == ("ok", 5, 6, 12, None)
    warn = lg.hygiene_view(None, PIN, 6, 12, None, "days")
    assert warn["state"] == "warn" and warn["line"] == "The 12 unseen days have been scored 6 times: results are starting to fit them."
    fresh = lg.hygiene_view(None, PIN, 12, 12, None, "days")
    assert fresh["state"] == "fresh_set_needed"
    assert fresh["line"] == "The 12 unseen days have been scored 12 times: results are starting to fit them. A fresh set of unseen days is needed."
    one = lg.hygiene_view(None, PIN, 1, 2, None, "questions")
    assert one["line"] == "The 2 unseen questions have been scored once: results are starting to fit them."
    over = lg.hygiene_view(None, PIN, 2, 12, (2, 9), "days")
    assert over["state"] == "warn" and over["overridden"] is True and ok["overridden"] is False
    # the looks are the current segment's: a new version starts again
    store = fold(seen(), changed(H1, H2, 2, 10))
    again = lg.hygiene_view(store, PIN, 13, 12, None, "days")
    assert (again["state"], again["looks"], again["segment"]) == ("ok", 3, 2)


def test_the_worn_advice_holds_only_at_fresh_set_needed_and_is_one_advice_per_segment():
    def hygiene(looks, segment=None):
        store = fold(seen(), changed(H1, H2, 2, 0)) if segment == 2 else None
        return lg.hygiene_view(store, PIN, looks, 4, None, "questions")
    assert lr.worn_advice("run-1", hygiene(3)) == [] and lr.worn_advice("run-1", None) == []
    (a,) = lr.worn_advice("run-1", hygiene(4))
    assert a["sentence"] == "unseen_worn" and a["text"] == lr.worn_text() == "A fresh set of unseen items is needed: results are starting to fit the ones there are"
    assert a["moves"] == ["more_data", "relabel_data", "stop"] and set(a["moves"]) <= set(G.MOVES)
    # more looks: the same advice (recorded once); another segment or run: another
    assert lr.worn_advice("run-1", hygiene(9))[0]["id"] == a["id"]
    assert lr.worn_advice("run-1", hygiene(4, segment=2))[0]["id"] != a["id"]
    assert lr.worn_advice("run-2", hygiene(4))[0]["id"] != a["id"]
    # it is a line the lineage accepts (plan_outer checks it as the fold will)
    events = lg.plan_outer(lg.Store(), "run-1", PIN, [], [a], 5.0)
    assert [e[0] for e in events] == ["advice.shown"] and events[0][2]["sentence"] == "unseen_worn"
    store = lg.fold(lg.encode_events(events)[0])
    assert lg.plan_outer(store, "run-1", PIN, [], lr.worn_advice("run-1", hygiene(9)), 6.0) == []


def test_a_reported_looks_carried_is_checked_and_not_kept():
    # D6 review 3: the brief's wording lets the split script send looks_carried; it is accepted when it is a count (the
    # collector's own count is the one recorded) and refuses the file when it is not
    report = loops.read_dataset({"version": "v2", "moved_from_unseen": 2, "looks_carried": 5})
    assert report.moved_from_unseen == 2 and not hasattr(report, "looks_carried")
    for bad in (-1, "5", 1.5, True, loops.MAX_DATASET_COUNT + 1):
        with pytest.raises(loops.LoopError, match="dataset"):
            loops.read_dataset({"version": "v2", "looks_carried": bad})
