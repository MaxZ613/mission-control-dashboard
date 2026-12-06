"""5.2 D6 (docs/briefs/s5-2-d6-hygiene.md): unseen-set hygiene through the real wiring.

The fixture loop of tests/d6_fixture.py (the toy loop cut to 4 unseen questions, so it warns at 2 looks and asks for a
fresh set at 4; 5.2 FB: the template itself has 12 since 5.2 SX) reports a dataset version when a test sets one. Looks are D3's accounting (a run's unseen scorings, each of its
R repeats, and A/B scorings); D6 only reads them per dataset version. Also D5 review L3: shadow and A/B evals hold a run
slot. No model, no cost, no real loop repo.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.agents import lineage as lg
from core.agents import loop_runner as lr
from core.agents import loop_wiring as W
from core.agents import loops
from core.agents import presence as P
from d6_fixture import CANARIES, CANARY_V1, CANARY_V2, CANARY_V3, d6_harness, set_dataset
from loop_wiring_harness import ALICE, LH, from_template, git, small_unseen_harness, state_doc
from tools import new_loop

pytestmark = pytest.mark.timeout(900)


@pytest.fixture(autouse=True)
def _no_unseen_cap(monkeypatch):
    """5.2 FX1: these cases read D6's warnings and segments past the fresh-set number, which the hard cap on unseen looks
    (the same number) now refuses; the cap has its own tests (tests/test_loop_unseen_cap_fx1.py), so it is lifted here."""
    from core.agents import loop_gates
    monkeypatch.setattr(loop_gates, "unseen_cap", lambda n, override=None: 100)


def d6_four(tmp_path, **kw) -> LH:
    """The D6 fixture loop with 4 unseen questions (5.2 FB: these cases count looks against a set of 4)."""
    return small_unseen_harness(d6_harness, tmp_path, **kw)


def record(h: LH) -> lg.Store:
    return lg.fold(h.wiring._lineage_path(h.repo_id).read_bytes())


def vid_of(h: LH, run_id: str, number: int) -> str:
    v = h.run(run_id).runner._version(number)
    return lg.version_id(v["commit"], v["tree_hash"])


def tick(h: LH, n: int = 8) -> None:
    for _ in range(n):
        h.clock.advance(1)
        h.wiring.tick()


def restart(h: LH) -> LH:
    env = dict(h.wiring.child_env_extra)
    h.launcher.close()
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    h2.wiring.child_env_extra = env
    return h2


def ab_start(h: LH, a: str, b: str, split: str = "holdout") -> dict:
    p = h.wiring.ab_prepare({"repo": h.repo_id, "a": a, "b": b, "split": split, "privacy": "semi"})
    return h.wiring.ab_commit({"prepare_id": p["prepare_id"], "nonce": p["nonce"],
                               "signature": LH.sign(p["prepare_id"], p["nonce"], p["summary"], ALICE, P.AB)})


def ab_run(h: LH, a: str, b: str, split: str = "holdout") -> dict:
    done = ab_start(h, a, b, split)
    tick(h, 8)
    store = record(h)
    assert store.ab is None, "the A/B did not end"
    return store.ab_results[done["ab_id"]]["numbers"]


def hygiene(h: LH, run_id: str, privacy: str = "semi") -> dict:
    return h.wiring.detail({"run_id": run_id, "privacy": privacy})["hygiene"]


def worn_lines(h: LH) -> list[dict]:
    return [a for a in record(h).advice.values() if a["sentence"] == "unseen_worn"]


def approved_run(tmp_path, **kw):
    """Version 1 (the start) and version 2, approved (waiting to go live); the run stopped."""
    h = d6_four(tmp_path, **kw.pop("harness", {}))
    if "version" in kw:
        set_dataset(h, kw.pop("version"))
    run = h.start_loop(iterations=1, **kw)
    h.drive(run)
    h.decide(run)
    h.settle(run)
    return h, run, vid_of(h, run, 1), vid_of(h, run, 2)


# --- look warnings -----------------------------------------------------------------------------------------------------------
def test_a_run_warns_at_half_the_unseen_items_and_an_ab_takes_it_to_a_fresh_set_with_its_advice(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path)
    view = h.wiring.detail({"run_id": run, "privacy": "semi"})
    warn = view["hygiene"]
    # the start version's unseen scoring and the candidate's: 2 looks, D3's own count (the page's "looks")
    assert warn["looks"] == view["looks"]["unseen"] == 2
    assert (warn["state"], warn["unseen"], warn["warn_at"], warn["fresh_at"]) == ("warn", 4, 2, 4)
    assert warn["line"] == "The 4 unseen questions have been scored 2 times: results are starting to fit them."
    assert not any(a["sentence"] == "unseen_worn" for a in view["story"]["advice"]) and worn_lines(h) == []
    n = ab_run(h, v1, v2)  # two scorings on the unseen items: two more looks
    assert n["looks"] == 2
    view = h.wiring.detail({"run_id": run, "privacy": "semi"})
    fresh = view["hygiene"]
    assert (fresh["state"], fresh["looks"]) == ("fresh_set_needed", 4)
    assert fresh["line"] == "The 4 unseen questions have been scored 4 times: results are starting to fit them. A fresh set of unseen questions is needed."
    worn = [a for a in view["story"]["advice"] if a["sentence"] == "unseen_worn"]
    assert len(worn) == 1 and worn[0]["text"] == "A fresh set of unseen questions is needed: results are starting to fit the ones there are"
    assert worn[0]["moves"] == ["more_data", "relabel_data", "stop"]
    # recorded once, linked to the run (no run saved meanwhile: the A/B's end records it)
    (line,) = worn_lines(h)
    assert line["run_id"] == run and line["advice_id"] == worn[0]["id"]


def test_the_worn_advice_is_recorded_once_and_survives_more_looks_a_refold_and_a_restart(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path)
    ab_run(h, v1, v2)
    ab_run(h, v2, v1)  # 6 looks now: still the same advice
    assert hygiene(h, run)["looks"] == 6 and len(worn_lines(h)) == 1
    raw = h.wiring._lineage_path(h.repo_id).read_bytes()
    h2 = restart(h)
    assert hygiene(h2, run)["state"] == "fresh_set_needed"
    tick(h2, 3)
    h2.wiring._save(h2.run(run))  # a save syncs the run's lineage: nothing new
    h2.wiring.detail({"run_id": run, "privacy": "off"})
    assert len(worn_lines(h2)) == 1
    assert h2.wiring._lineage_path(h2.repo_id).read_bytes().startswith(raw)


def test_overrides_from_loop_json_set_both_limits(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path, harness={"look_limits": {"warn": 3, "fresh_set": 5}})
    first = hygiene(h, run)
    assert (first["looks"], first["state"], first["warn_at"], first["fresh_at"], first["overridden"]) == (
        2, "ok", 3, 5, True)
    ab_run(h, v1, v2)
    assert hygiene(h, run)["state"] == "warn"  # 4 looks: the default would say fresh_set_needed
    ab_run(h, v1, v2)
    assert hygiene(h, run)["state"] == "fresh_set_needed"  # 6


def test_looks_are_counted_once_across_runs_and_abs(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path)
    pin_hash = h.run(run).meta["pin_hash"]
    key = f"{h.repo_id}:{pin_hash}"
    assert h.wiring.looks[key]["holdout"] == 2  # the stopped run folded its looks into the repo's record
    assert h.wiring._holdout_looks(h.repo_id, pin_hash) == 2  # and is not counted again from the run itself
    ab_run(h, v1, v2)
    assert h.wiring.looks[key]["holdout"] == 4 == h.wiring._holdout_looks(h.repo_id, pin_hash)
    # a second run on the pin: its prior looks are the record's; while it runs its own are added once
    run2 = h.start_loop(iterations=1, start="pin")
    h.drive(run2, until=lambda: h.run(run2).runner.s["looks"][pin_hash]["holdout"] >= 1)  # its first unseen look
    live = h.run(run2)
    assert not live.meta.get("run_ended")
    own = live.runner.s["looks"][pin_hash]["holdout"]
    assert own >= 1 and h.wiring._holdout_looks(h.repo_id, pin_hash) == 4 + own
    assert hygiene(h, run2)["looks"] == h.wiring.detail({"run_id": run2})["looks"]["unseen"] == 4 + own
    h.settle(run2)
    assert h.wiring._holdout_looks(h.repo_id, pin_hash) == 4 + own  # folded in at its end, not twice


# --- the go-live card ----------------------------------------------------------------------------------------------------------
def test_the_go_live_card_says_the_unseen_items_are_worn_and_never_blocks(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path)
    view = h.wiring.promotion_view(h.repo_id, "semi")
    assert view["hygiene"]["state"] == "warn"
    assert view["worn"] is None
    assert lr.worn_text("questions") not in h.prepare_promotion("go_live", v2)["summary"]
    ab_run(h, v1, v2)
    view = h.wiring.promotion_view(h.repo_id, "semi")
    assert view["hygiene"]["state"] == "fresh_set_needed" and view["blocked"] is None
    assert view["worn"] == "A fresh set of unseen questions is needed: results are starting to fit the ones there are"
    assert all(lr.worn_text("questions") not in c["question"] for c in view["candidates"])  # D3's questions are unchanged
    prepared = h.prepare_promotion("go_live", v2)
    assert lr.worn_text("questions") in prepared["summary"].splitlines()
    done = h.go_live(v2)  # said, never a block
    assert done["ok"] is True and record(h).active == v2


# --- dataset segments ------------------------------------------------------------------------------------------------------------
def test_a_new_dataset_version_starts_a_segment_with_its_reason_and_carried_looks(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path, version=CANARY_V1)
    store = record(h)
    pin_hash = h.run(run).meta["pin_hash"]
    (first,) = store.datasets[pin_hash]
    assert first["action"] == "seen" and first["segment"] == 1 and first["looks_at"] == 0
    assert first["new"] == lg.dataset_hash(pin_hash, CANARY_V1)
    # a re-export: one former unseen item moved to the check items, one new item, both said by the grader
    set_dataset(h, CANARY_V2, moved=1, new=1)
    ab_run(h, v1, v2)
    segs = record(h).datasets[pin_hash]
    assert len(segs) == 2  # the A/B's second eval reported the same version: nothing more
    second = segs[1]
    assert (second["action"], second["segment"], second["reason"]) == ("changed", 2, "split_moved")
    assert second["old"] == first["new"] and second["new"] == lg.dataset_hash(pin_hash, CANARY_V2)
    # it starts after the run's 2 looks (the A/B eval that reported it scored the new data: its look is the new one's)
    assert second["looks_at"] == 2 and second["moved_from_unseen"] == 1 and second["looks_carried"] == 2
    assert second["new_items"] == 1 and second["to_shadow"] == lg.NOT_REPORTED
    hyg = hygiene(h, run)
    assert hyg["segment"] == 2 and hyg["looks"] == 2 and hyg["state"] == "warn"  # this version's looks only
    assert [s["looks"] for s in hyg["segments"]] == [2, 2]
    assert hyg["segments"][1]["looks_carried"] == 2 and hyg["segments"][1]["reason"] == "split_moved"
    # not reported: the counts say so, and the reason is unknown (never a guess)
    set_dataset(h, CANARY_V3)
    ab_run(h, v1, v2)
    third = record(h).datasets[pin_hash][2]
    assert (third["reason"], third["moved_from_unseen"], third["looks_carried"], third["new_items"]) == (
        "unknown", lg.NOT_REPORTED, lg.NOT_REPORTED, lg.NOT_REPORTED)
    assert hygiene(h, run)["segments"][2]["looks_carried"] == "not_reported"


def test_looks_before_the_first_reported_version_count_to_it_and_a_repeat_writes_nothing(tmp_path):
    # the run's 2 looks happen before any version is reported; the A/B's first eval then reports version 1 (its own 1
    # look counted at its start) and its second the same version again
    h, run, v1, v2 = approved_run(tmp_path)
    pin_hash = h.run(run).meta["pin_hash"]
    set_dataset(h, CANARY_V1)
    ab_run(h, v1, v2)
    (first,) = record(h).datasets[pin_hash]  # one line: the repeat of the same version wrote nothing
    assert first["action"] == "seen" and first["looks_at"] == 0
    hyg = hygiene(h, run)
    assert hyg["segment"] == 1 and hyg["looks"] == 4 and [s["looks"] for s in hyg["segments"]] == [4]
    assert hyg["state"] == "fresh_set_needed"  # every earlier look counts to the first version
    assert h.wiring.counts["lineage_errors"] == 0
    assert h.wiring._lineage_flags(h.repo_id)["history_incomplete"] is False


@pytest.mark.parametrize("reason", ["re_export", "split_moved", "items_added", "unknown"])
def test_each_reported_reason_is_kept(tmp_path, reason):
    h, run, v1, v2 = approved_run(tmp_path, version=CANARY_V1)
    set_dataset(h, CANARY_V2, reason=reason, moved=0)
    ab_run(h, v1, v2)
    seg = record(h).datasets[h.run(run).meta["pin_hash"]][-1]
    assert seg["reason"] == reason and seg["moved_from_unseen"] == 0 and seg["looks_carried"] == 0


def test_a_run_s_own_unseen_scoring_of_the_new_data_counts_its_repeats_to_the_new_version(tmp_path):
    h = d6_four(tmp_path)
    set_dataset(h, CANARY_V1)
    holdouts = []

    def switch(argv, env):  # the second unseen scoring (the candidate's) sees a re-export
        if "--split" in argv and argv[argv.index("--split") + 1] == "holdout":
            holdouts.append(1)
            if len(holdouts) == 2:
                env["MC_D6_VERSION"] = CANARY_V2
    h.jobs.on_spawn = switch
    run = h.start_loop(iterations=1, repeats=2)
    h.drive(run)
    pin_hash = h.run(run).meta["pin_hash"]
    segs = record(h).datasets[pin_hash]
    assert [s["action"] for s in segs] == ["seen", "changed"]
    # each unseen scoring is R = 2 looks: the start version's 2 belong to the old version, the candidate's 2 to the new
    assert segs[1]["looks_at"] == 2 and segs[1]["version"] == 2 and segs[0]["version"] == 1
    hyg = hygiene(h, run)
    assert hyg["looks"] == 2 and [s["looks"] for s in hyg["segments"]] == [2, 2]


def test_new_items_to_a_waiting_shadow_are_recorded_and_none_without_one(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path, version=CANARY_V1, harness={"shadow": {"items": 20, "batches": 2}})
    pin_hash = h.run(run).meta["pin_hash"]
    set_dataset(h, CANARY_V2, new=2, shadow=2)  # version 2 is approved and waiting: its shadow takes the new days
    ab_run(h, v1, v2)
    seg = record(h).datasets[pin_hash][-1]
    assert seg["shadow_waiting"] is True and seg["new_items"] == 2 and seg["to_shadow"] == 2
    assert seg["reason"] == "items_added"
    h.go_live(v2)  # nothing waits any more
    set_dataset(h, CANARY_V3, new=2, shadow=0)
    ab_run(h, v1, v2)
    seg = record(h).datasets[pin_hash][-1]
    assert seg["shadow_waiting"] is False and seg["to_shadow"] == 0


def test_an_approved_version_is_no_waiting_shadow_on_a_loop_without_a_shadow_set(tmp_path):
    # D6 review 8: no `shadow` block in loop.json, so no shadow can ever wait, whatever the grader says it moved
    h, run, v1, v2 = approved_run(tmp_path, version=CANARY_V1)
    pin_hash = h.run(run).meta["pin_hash"]
    set_dataset(h, CANARY_V2, new=2, shadow=0)
    ab_run(h, v1, v2)
    seg = record(h).datasets[pin_hash][-1]
    assert seg["shadow_waiting"] is False and seg["new_items"] == 2 and seg["to_shadow"] == 0


def test_a_shadow_running_counts_as_waiting(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path)
    store = record(h)
    h.go_live(v2)
    store = h.wiring._lineage_store(h.repo_id)
    assert h.wiring._shadow_waiting(h.repo_id, store) is False
    h.wiring._shadows[h.repo_id] = {"child": None}
    try:
        assert h.wiring._shadow_waiting(h.repo_id, store) is True
    finally:
        del h.wiring._shadows[h.repo_id]


def test_segments_and_their_looks_survive_a_restart(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path, version=CANARY_V1)
    set_dataset(h, CANARY_V2, moved=1)
    ab_run(h, v1, v2)
    before = hygiene(h, run)
    h2 = restart(h)
    assert hygiene(h2, run) == before
    # the same version again after the restart is no change
    ab_run(h2, v1, v2)
    assert len(record(h2).datasets[h2.run(run).meta["pin_hash"]]) == 2


def test_a_dataset_line_that_cannot_be_written_breaks_nothing_and_is_tried_again(tmp_path, monkeypatch):
    h, run, v1, v2 = approved_run(tmp_path, version=CANARY_V1)
    pin_hash = h.run(run).meta["pin_hash"]
    real = h.wiring._lineage_append
    calls = []

    def fail_once(path, data):
        if b'"dataset"' in data and not calls:
            calls.append(1)
            raise OSError("disk full")
        return real(path, data)
    monkeypatch.setattr(h.wiring, "_lineage_append", fail_once)
    set_dataset(h, CANARY_V2, moved=1)
    n = ab_run(h, v1, v2)  # the A/B still answers
    assert n["verdict"] in ("better", "worse", "within_noise") and calls == [1]
    segs = record(h).datasets[pin_hash]
    assert len(segs) == 2 and segs[1]["new"] == lg.dataset_hash(pin_hash, CANARY_V2)  # the second eval wrote it
    assert h.wiring._lineage_flags(h.repo_id)["history_incomplete"] is True


# --- privacy -------------------------------------------------------------------------------------------------------------------
def no_canary(text: str) -> bool:
    leaked = [c for c in CANARIES if c in text]
    assert not leaked, leaked
    return True


def test_no_dataset_version_string_is_stored_or_shown_at_any_privacy_level(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path, version=CANARY_V1)
    set_dataset(h, CANARY_V2, moved=1, new=1)
    ab_run(h, v1, v2)
    set_dataset(h, CANARY_V3)
    ab_run(h, v1, v2)
    assert len(record(h).datasets[h.run(run).meta["pin_hash"]]) == 3
    assert no_canary(h.wiring._lineage_path(h.repo_id).read_text(encoding="utf-8"))
    assert no_canary(json.dumps(state_doc(h)))
    assert no_canary(json.dumps(h.events))
    views = {}
    for privacy in ("off", "semi", "full"):
        detail = h.wiring.detail({"run_id": run, "privacy": privacy})
        assert no_canary(json.dumps(detail))
        assert no_canary(json.dumps(h.wiring.promotion_view(h.repo_id, privacy)))
        assert no_canary(json.dumps(h.wiring.lineage({"repo": h.repo_id, "privacy": privacy})))
        assert no_canary(json.dumps(h.wiring.list_rows(privacy)))
        views[privacy] = detail["hygiene"]
    # every new field is a count, a fixed label or a segment number: the same at off, semi and full
    assert views["off"] == views["semi"] == views["full"]
    seg_keys = {"segment", "action", "reason", "version", "at", "looks", "moved_from_unseen", "looks_carried",
                "new_items", "to_shadow", "shadow_waiting"}
    assert all(set(s) == seg_keys for s in views["off"]["segments"])


# --- D5 review L3: max_runs holds across runs, shadows and A/Bs -----------------------------------------------------------------
def second_loop(tmp_path: Path) -> Path:
    path = tmp_path / "loop2"
    from_template(path, "loop", lambda target, _env: new_loop.new_loop(target))
    return path


def test_an_ab_eval_holds_a_run_slot_so_a_run_elsewhere_waits_for_it(tmp_path):
    loop2 = second_loop(tmp_path)
    h, run, v1, v2 = approved_run(tmp_path, harness={"max_runs": 1, "more_repos": ((loop2, "Toy two"),)})
    repo2 = LH.repo_id_of(loop2)
    h.jobs.hold_evals = True
    ab_start(h, v1, v2, "dev")
    tick(h, 3)
    assert h.wiring._abs[h.repo_id]["child"] is not None
    assert h.wiring.active_children() == 1 and h.launcher.active_count() == 1
    assert h.wiring._slots("eval") is False
    other = h.start_loop(repo=repo2, pin=git(loop2, "rev-parse", "HEAD"), iterations=1)
    spawned = len(h.jobs.spawned)
    tick(h, 6)
    assert h.run(other).busy() == 0 and len(h.jobs.spawned) == spawned  # its first eval waits for the slot
    h.wiring.ab_stop({"repo": h.repo_id})
    h.jobs.hold_evals = False
    tick(h, 3)
    assert len(h.jobs.spawned) > spawned  # the slot came back: the run goes on


def test_a_run_s_eval_holds_the_slot_so_an_ab_waits_for_it(tmp_path):
    loop2 = second_loop(tmp_path)
    h, run, v1, v2 = approved_run(tmp_path, harness={"max_runs": 1, "more_repos": ((loop2, "Toy two"),)})
    repo2 = LH.repo_id_of(loop2)
    h.jobs.hold_evals = True
    other = h.start_loop(repo=repo2, pin=git(loop2, "rev-parse", "HEAD"), iterations=1)
    tick(h, 3)
    assert h.run(other).busy() == 1
    ab_start(h, v1, v2, "dev")
    tick(h, 4)
    assert h.wiring._abs[h.repo_id]["child"] is None and h.wiring._abs[h.repo_id]["step"] == 0  # it waits
    assert h.launcher.active_count() == 1


def test_a_shadow_eval_holds_a_run_slot_too(tmp_path):
    h, run, v1, v2 = approved_run(tmp_path, harness={"max_runs": 1})
    assert h.wiring.active_children() == 0 and h.wiring._slots("eval") is True
    h.wiring._shadows["h:feedfacefeedface"] = {"child": None}
    assert h.wiring.active_children() == 0  # a shadow between its evals holds none
    h.wiring._shadows["h:feedfacefeedface"] = {"child": {"pid": 1}}
    try:
        assert h.wiring.active_children() == 1 and h.launcher.active_count() == 1
        assert h.wiring._slots("eval") is False
    finally:
        del h.wiring._shadows["h:feedfacefeedface"]


def test_a_shadow_or_ab_eval_being_started_holds_its_slot(tmp_path):
    # D6 review 2: the slot is checked and taken under the launcher's lock before the eval's child exists, so a launch
    # (or another loop's eval) in that window can't take it too; it is given back once the child holds it or the start fails
    h, run, v1, v2 = approved_run(tmp_path, harness={"max_runs": 1})
    assert h.wiring._reserve_side() is True
    try:
        assert h.wiring.active_children() == 1 and h.launcher.active_count() == 1
        assert h.wiring._reserve_side() is False and h.wiring._slots("eval") is False
    finally:
        h.wiring._release_side()
    assert h.wiring.active_children() == 0 and h.wiring._slots("eval") is True


def test_a_failed_ab_eval_start_gives_its_slot_back(tmp_path, monkeypatch):
    h, run, v1, v2 = approved_run(tmp_path, harness={"max_runs": 1})

    def broken(*_a, **_k):
        raise OSError("spawn failed")

    monkeypatch.setattr(h.wiring, "_spawn_ab_eval", broken)
    ab_start(h, v1, v2, "dev")
    tick(h, 2)  # the step breaks, so the A/B ends as failed (D5) and its reserved slot is free again
    assert h.repo_id not in h.wiring._abs
    assert h.wiring.active_children() == 0 and h.wiring._slots("eval") is True


def test_the_fixture_s_eval_without_a_version_reports_none(tmp_path):
    h, run, _v1, _v2 = approved_run(tmp_path)
    assert record(h).datasets == {}
    assert hygiene(h, run)["segments"] == [] and hygiene(h, run)["segment"] is None
    assert loops.read_dataset({"version": "v1"}).version == "v1"
