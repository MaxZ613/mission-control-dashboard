"""5.2 D3 (docs/briefs/s5-2-d3-states.md): going live, the shadow test and revert, through the real wiring.

Each move is prepared (nothing changes), signed with Windows Hello under its own purpose over `id \\0 nonce \\0
sha256(summary)` (the summary opening with the target's id and the record's active commit), and committed after every
check runs again under the repo's lock. The record (lineage) is the only source of truth; the mc-loop/active ref follows
it. A card's approval keeps its version approved and moves nothing. The shadow runs on the fixture loop of
tests/shadow_fixture.py (a synthetic eval for `--split shadow`): no model, no cost, no real loop repo.
"""
from __future__ import annotations

import dataclasses
import threading
from pathlib import Path

import pytest

from core.agents import launcher
from core.agents import lineage as lg
from core.agents import loop_wiring as W
from loop_wiring_harness import ALICE, LH, add_rule, events_of, git
from shadow_fixture import shadow_harness


@pytest.fixture(autouse=True)
def _no_unseen_cap(monkeypatch):
    """5.2 FX1: these cases launch several runs on one small fixture pin (4 unseen items), past the hard cap on unseen
    looks; they test shadows and go-lives, not the cap (tests/test_loop_unseen_cap_fx1.py), so it is lifted here."""
    from core.agents import loop_gates
    monkeypatch.setattr(loop_gates, "unseen_cap", lambda n, override=None: 100)
from test_agents_b7 import MALLORY

pytestmark = pytest.mark.timeout(900)


def record(h: LH) -> lg.Store:
    """The repo's lineage as written on disk, folded again (what a restart reads)."""
    return lg.fold(h.wiring._lineage_path(h.repo_id).read_bytes())


def ref(h: LH) -> str | None:
    out = git(h.loop, "for-each-ref", "--format=%(objectname)", W.ACTIVE_REF)
    return out or None


def vid_of(h: LH, run_id: str, number: int) -> str:
    v = h.run(run_id).runner._version(number)
    return lg.version_id(v["commit"], v["tree_hash"])


def refused(fn, *args):
    with pytest.raises(launcher.LaunchError) as caught:
        fn(*args)
    return caught.value


def restart(h: LH) -> LH:
    h.launcher.close()
    return LH(h.tmp, jobs=h.jobs, clock=h.clock)


def commit_body(p: dict, key=ALICE, purpose=None, summary=None) -> dict:
    return {"prepare_id": p["prepare_id"], "nonce": p["nonce"],
            "signature": LH.sign(p["prepare_id"], p["nonce"], p["summary"] if summary is None else summary, key,
                                 purpose or p["purpose"])}


def tick(h: LH, n: int = 6) -> None:
    for _ in range(n):
        h.clock.advance(1)
        h.wiring.tick()


def two_versions(tmp_path, **kw):
    """Version 2 live (approved, then made live) and version 3 approved from a second run on the pin (three rules, so
    the synthetic shadow scores it higher than version 2's two). Both runs stopped."""
    h = shadow_harness(tmp_path, **kw)
    first = h.start_loop(iterations=1)
    h.drive(first)
    h.approve_and_go_live(first)
    second = h.start_loop(iterations=1, start="pin")
    h.drive(second, propose=add_rule("sub", "mul", "div"))
    h.decide(second)
    h.settle(second)
    return h, first, second, vid_of(h, first, 2), vid_of(h, second, 3)


# --- an approval, then going live -------------------------------------------------------------------------------------
def test_an_approval_moves_nothing_and_going_live_is_its_own_hello_step(tmp_path):
    h = shadow_harness(tmp_path)
    run_id = h.start_loop(iterations=3, plateau=3)  # it keeps trying after the approval: still live
    h.drive(run_id)
    card = h.wiring.detail({"run_id": run_id})["card"]
    # an older app signs a card as a launch: refused (fail closed), and the nonce is used up
    p = h.wiring.card_prepare({"run_id": run_id, "card_id": card["id"], "decision": "approve"})
    assert p["purpose"] == "mc-card-v1"
    lines = p["summary"].split("\n")
    v2 = vid_of(h, run_id, 2)
    assert lines[:2] == [f"Target: {v2}", "Active commit: none"]
    assert "making it live is a separate step" in p["summary"]
    old_app = refused(h.wiring.card_commit, commit_body(p, purpose=launcher.PURPOSE))
    assert (old_app.status, old_app.error) == (403, "proof refused")
    again = refused(h.wiring.card_commit, commit_body(p))
    assert again.status == 409  # single use: the right signature after a wrong one finds nothing
    h.decide(run_id)
    store = record(h)
    entry = store.entries[v2]
    assert (entry["state"], entry["was_active"], store.active) == ("approved", False, None)
    assert ref(h) is None  # the ref is not moved by an approval
    feed = [line["text"] for line in h.wiring.detail({"run_id": run_id})["feed"]]
    assert any("making it live is a separate step" in t for t in feed)
    # while the run is live, nothing is offered and nothing can be prepared
    view = h.wiring.promotion_view(h.repo_id, "semi")
    assert not h.run(run_id).stopped() and view["blocked"] == "run_live"
    live = refused(h.wiring.promote_prepare, {"repo": h.repo_id, "action": "go_live", "target": v2})
    assert (live.status, live.message) == (409, W.STOP_THE_RUN)
    h.settle(run_id)
    view = h.wiring.promotion_view(h.repo_id, "semi")
    assert view["blocked"] is None and view["active"] is None and view["reverts"] == []
    (c,) = view["candidates"]
    assert (c["id"], c["number"], c["state"], c["shadow_possible"], c["no_shadow"], c["recommend"]) == \
        (v2, 2, "approved", False, "no_active", "go_live")
    # a go-live prepared, then signed under every other purpose: refused, nothing moves
    for wrong in ("mc-card-v1", "mc-shadow-v1", "mc-revert-v1", "mc-launch-v1", "mc-ab-v1"):
        p = h.prepare_promotion("go_live", v2)
        assert p["purpose"] == "mc-golive-v1" and p["action"] == "go_live"
        assert p["summary"].split("\n")[:2] == [f"Target: {v2}", "Active commit: none"]
        bad = refused(h.wiring.promote_commit, commit_body(p, purpose=wrong))
        assert (bad.status, bad.error) == (403, "proof refused"), wrong
        reuse = refused(h.wiring.promote_commit, commit_body(p))
        assert (reuse.status, reuse.error) == (409, "unknown promotion")
    p = h.prepare_promotion("go_live", v2)
    assert refused(h.wiring.promote_commit, commit_body(p, key=MALLORY)).status == 403
    p = h.prepare_promotion("go_live", v2)
    assert refused(h.wiring.promote_commit, commit_body(p, summary=p["summary"] + "x")).status == 403
    assert record(h).active is None and ref(h) is None
    done = h.go_live(v2)
    assert done == {"ok": True, "action": "go_live", "target": v2, "active": v2, "ref": "ok"}
    store = record(h)
    assert store.active == v2 and store.entries[v2]["state"] == "active" and store.entries[v2]["was_active"] is True
    assert ref(h) == v2.split(":")[0]
    assert [p[1] for p in store.promotions] == ["go_live"]
    assert h.wiring.detail({"run_id": run_id})["ref_mirror"] == "ok"
    # an agent (or a hand) moves the ref: the page says it differs; the record stays the source
    start = h.run(run_id).runner._version(1)["commit"]
    git(h.loop, "update-ref", W.ACTIVE_REF, start)
    assert h.wiring.promotion_view(h.repo_id, "semi")["ref"] == "differs"
    assert h.wiring.detail({"run_id": run_id})["ref_mirror"] == "differs"
    assert record(h).active == v2
    # after a restart the record is read again, the same
    h2 = restart(h)
    assert h2.wiring.promotion_view(h2.repo_id, "semi")["active"]["id"] == v2


def test_bad_promotion_requests_are_refused_before_anything(tmp_path):
    h = LH(tmp_path)
    target = f"{'1' * 40}:{'2' * 64}"
    for body in ({}, {"repo": h.repo_id, "action": "go_live"},
                 {"repo": h.repo_id, "action": "go_live", "target": target, "extra": 1},
                 {"repo": h.repo_id, "action": "ab", "target": target},
                 {"repo": h.repo_id, "action": "delete", "target": target},
                 {"repo": h.repo_id, "action": "go_live", "target": "main"},
                 {"repo": h.repo_id, "action": "go_live", "target": target, "privacy": "loud"}):
        assert refused(h.wiring.promote_prepare, body).status == 400, body
    for body in ({}, {"prepare_id": "x", "nonce": "0" * 32, "signature": "AA=="},
                 {"prepare_id": "00000000-0000-4000-8000-000000000001", "nonce": "0" * 32, "signature": "A",
                  "purpose": "mc-golive-v1"}):
        assert refused(h.wiring.promote_commit, body).status == 400
    for body in ({}, {"repo": "x"}, {"repo": h.repo_id, "now": True}):
        assert refused(h.wiring.shadow_stop, body).status == 400
    assert refused(h.wiring.shadow_stop, {"repo": h.repo_id}).status == 409  # none runs
    # a version the record does not hold is never offered
    missing = refused(h.wiring.promote_prepare, {"repo": h.repo_id, "action": "go_live", "target": target})
    assert missing.status == 409


# --- shadow, go-live, revert ------------------------------------------------------------------------------------------
def test_shadow_then_go_live_then_revert_each_under_its_purpose(tmp_path):
    h, first, second, v2, v3 = two_versions(tmp_path)
    view = h.wiring.promotion_view(h.repo_id, "semi")
    assert view["active"]["id"] == v2 and view["ref"] == "ok"
    (c,) = view["candidates"]
    assert (c["id"], c["shadow_possible"], c["recommend"]) == (v3, True, "shadow")
    assert "Shadow test first (recommended)" in c["question"]
    p = h.prepare_promotion("shadow", v3)
    assert p["purpose"] == "mc-shadow-v1"
    lines = p["summary"].split("\n")
    assert lines[:2] == [f"Target: {v3}", f"Active commit: {v2.split(':')[0]}"]
    assert any("no worse than version 2 by more than 0.030" in line for line in lines)
    assert any(line.startswith("Cost cap: $2.00") for line in lines)
    # a go-live signature can't start a shadow
    assert refused(h.wiring.promote_commit, commit_body(p, purpose="mc-golive-v1")).status == 403
    h.promote("shadow", v3)
    store = record(h)
    assert store.shadow == v3 and store.entries[v3]["state"] == "shadow" and store.active == v2
    assert store.shadow_results[v3]["verdict"] == "running" and store.shadow_results[v3]["batch"] == 1
    # one shadow per repo, and nothing else moves beside it
    busy = h.wiring.promotion_view(h.repo_id, "semi")
    assert busy["blocked"] == "shadow_running" and busy["shadow"]["target"] == v3
    assert refused(h.wiring.promote_prepare, {"repo": h.repo_id, "action": "go_live", "target": v3}).message == \
        W.SHADOW_BUSY
    assert refused(h.wiring.prepare, h.body(start="pin")).status == 409  # no loop run beside a shadow
    evals = h.jobs.eval_runs
    tick(h)
    assert h.jobs.eval_runs == evals + 2  # the candidate's eval, then the active version's, one at a time
    shadow_argv = [s["argv"] for s in h.jobs.spawned][-2:]
    for argv in shadow_argv:
        assert argv[argv.index("--split") + 1] == "shadow" and argv[argv.index("--batch") + 1] == "1"
        assert argv[argv.index("--repeat") + 1] == "1"
    store = record(h)
    result = store.shadow_results[v3]
    assert store.shadow is None and store.entries[v3]["state"] == "approved"
    assert result["verdict"] == "no_worse" and result["lower"] >= -0.03 and result["items"] == 40
    assert result["spent_usd"] == pytest.approx(0.02)
    (c,) = h.wiring.promotion_view(h.repo_id, "semi")["candidates"]
    assert c["recommend"] == "go_live" and c["result"]["verdict"] == "no_worse"
    assert c["question"].startswith("Version 3 was no worse than version 2 on 40 new")
    # the go-live summary carries the result it was shown with
    p = h.prepare_promotion("go_live", v3)
    assert any(line.startswith("Shadow test: no_worse on 40 fresh items (batch 1)") for line in p["summary"].split("\n"))
    h.promote("go_live", v3)
    store = record(h)
    assert store.active == v3 and ref(h) == v3.split(":")[0]
    assert (store.entries[v2]["state"], store.entries[v2]["was_active"]) == ("retired", True)
    # a third run's card waits; a revert then makes it stale for good
    third = h.start_loop(iterations=1, start="pin")
    h.drive(third, propose=add_rule("sub", "mul", "div", "rem"))
    waiting = h.wiring.detail({"run_id": third})["card"]
    assert waiting is not None and waiting["status"] == "pending"
    h.settle(third)
    card_p = h.wiring.card_prepare({"run_id": third, "card_id": waiting["id"], "decision": "approve"})
    assert card_p["summary"].split("\n")[1] == f"Active commit: {v3.split(':')[0]}"
    view = h.wiring.promotion_view(h.repo_id, "semi")
    assert [r["id"] for r in view["reverts"]] == [v2]
    p = h.prepare_promotion("revert", v2)
    assert p["purpose"] == "mc-revert-v1"
    assert p["summary"].split("\n")[:2] == [f"Target: {v2}", f"Active commit: {v3.split(':')[0]}"]
    assert refused(h.wiring.promote_commit, commit_body(p, purpose="mc-golive-v1")).status == 403
    mark = h.wiring._mark_stale_repo
    h.wiring._mark_stale_repo = lambda repo_id: None  # (the stale mark is checked below; this checks the backstop)
    h.promote("revert", v2)
    moved = refused(h.wiring.card_commit, {"prepare_id": card_p["prepare_id"], "nonce": card_p["nonce"],
                                           "signature": h.card_sign(card_p["prepare_id"], card_p["nonce"],
                                                                    card_p["summary"])})
    assert (moved.status, moved.message) == (409, W.ACTIVE_MOVED)  # its summary named the active commit before
    h.wiring._mark_stale_repo = mark
    mark(h.repo_id)
    store = record(h)
    assert store.active == v2 and ref(h) == v2.split(":")[0]
    assert (store.entries[v3]["state"], store.entries[v3]["was_active"]) == ("retired", True)
    assert [p[1] for p in store.promotions] == ["go_live", "shadow_started", "shadow_ended", "go_live", "revert"]
    assert h.run(third).meta["stale_cards"] == [waiting["id"]]
    assert [e["data"]["status"] for e in events_of(h, "loop.card") if e["run_id"] == third][-1] == "superseded"
    stale = refused(h.wiring.card_prepare, {"run_id": third, "card_id": waiting["id"], "decision": "approve"})
    assert stale.status == 409
    # a restart reads the same record, and the counts say what happened
    h2 = restart(h)
    again = h2.wiring.promotion_view(h2.repo_id, "semi")
    assert again["active"]["id"] == v2 and [r["id"] for r in again["reverts"]] == [v3]
    assert h.wiring.counts["shadows_started"] == 1 and h.wiring.counts["shadows_ended"] == 1


def test_a_worse_shadow_recommends_keeping_the_active_version_but_hello_can_still_make_it_live(tmp_path):
    h, _first, _second, v2, v3 = two_versions(tmp_path)
    h.wiring.child_env_extra["MC_SHADOW_SIGN"] = "-1"  # more rules score lower: version 3 is worse
    h.promote("shadow", v3)
    tick(h)
    result = record(h).shadow_results[v3]
    assert result["verdict"] == "worse" and result["lower"] < -0.03
    (c,) = h.wiring.promotion_view(h.repo_id, "semi")["candidates"]
    assert c["recommend"] == "keep_active" and "Keeping version 2 is recommended" in c["question"]
    # the summary at each privacy level: the repo's name only below full; ids and numbers at every level
    full = h.prepare_promotion("go_live", v3, privacy="full")["summary"]
    semi = h.prepare_promotion("go_live", v3, privacy="semi")["summary"]
    assert "Repository: id " in full and "Toy loop" not in full and "Toy loop" in semi
    assert full.split("\n")[:2] == semi.split("\n")[:2]
    assert "may be worse than version 2" in full
    # self-review 1: a worse verdict is not shadowed away on the next batch
    assert (c["shadow_possible"], c["no_shadow"]) == (False, "shadowed")
    assert refused(h.prepare_promotion, "shadow", v3).message == W.SHADOWED
    h.promote("go_live", v3)
    assert record(h).active == v3


def test_ending_early_a_crash_the_cap_and_a_restart_each_end_the_shadow_and_use_up_its_batch(tmp_path):
    h, _first, _second, v2, v3 = two_versions(tmp_path, batches=4)
    # ended early: the eval is spawned but left running; ending needs no Hello and kills it
    h.jobs.hold_evals = True
    h.promote("shadow", v3)
    tick(h, 2)
    assert h.wiring.promotion_view(h.repo_id, "semi")["shadow"]["step"] == "candidate"
    assert h.wiring.restart_blockers()  # a shadow child counts as a live child
    assert h.wiring.shadow_stop({"repo": h.repo_id}) == {"ok": True, "repo": h.repo_id, "status": "ended_early"}
    store = record(h)
    assert store.shadow is None and store.shadow_results[v3]["verdict"] == "ended_early" and store.active == v2
    assert h.jobs.terminated, "the held eval's job was ended"
    h.jobs.hold_evals = False
    # a crashed eval: failed, on the next batch
    h.wiring.child_env_extra["MC_SHADOW_CRASH"] = "1"
    h.promote("shadow", v3)
    tick(h)
    assert record(h).shadow_results[v3]["verdict"] == "failed" and record(h).shadow_results[v3]["batch"] == 2
    del h.wiring.child_env_extra["MC_SHADOW_CRASH"]
    # over the cap: the first eval says it cost $5; the second never starts
    h.wiring.child_env_extra["MC_SHADOW_COST"] = "5"
    evals = h.jobs.eval_runs
    h.promote("shadow", v3)
    tick(h)
    r = record(h).shadow_results[v3]
    assert (r["verdict"], r["batch"], r["spent_usd"]) == ("over_cap", 3, 5.0) and h.jobs.eval_runs == evals + 1
    del h.wiring.child_env_extra["MC_SHADOW_COST"]
    (c,) = h.wiring.promotion_view(h.repo_id, "semi")["candidates"]
    assert c["question"].startswith("The last shadow test reached its cost cap. Shadow test first")
    # a restart while a shadow runs: it ends as failed (its eval died with the job), the active version stays
    h.jobs.hold_evals = True
    h.promote("shadow", v3)
    tick(h, 2)
    h.jobs.hold_evals = False
    h2 = restart(h)
    store = record(h2)
    assert store.shadow is None and store.shadow_results[v3]["verdict"] == "failed" and store.active == v2
    assert store.shadow_results[v3]["batch"] == 4 and lg.shadow_batches(store, store.shadow_results[v3]["pin_hash"]) \
        == {1, 2, 3, 4}
    # every batch is used up now: no shadow, said before anything is spent
    (c,) = h2.wiring.promotion_view(h2.repo_id, "semi")["candidates"]
    assert (c["shadow_possible"], c["no_shadow"]) == (False, "fresh_items_used")
    assert refused(h2.prepare_promotion, "shadow", v3).error == "no shadow"
    assert h2.go_live(v3)["active"] == v3  # going live stays possible


def test_the_cap_is_never_passed_by_a_whole_eval_a_recorded_shadow_can_be_ended_and_one_verdict_per_version(tmp_path):
    """Self-review 2, 5 and 1: the second eval never starts when it would take the spend past the cap; an eval still
    running is stopped once its own running cost reaches the cap; a shadow only the record still holds (its end at a
    restart not written) is said and can be ended; and a version with a finished verdict is not shadowed again."""
    h, _first, _second, v2, v3 = two_versions(tmp_path, batches=5)
    # the first eval costs $1.50: a second like it would pass the $2 cap, so it never starts
    h.wiring.child_env_extra["MC_SHADOW_COST"] = "1.5"
    evals = h.jobs.eval_runs
    h.promote("shadow", v3)
    tick(h)
    r = record(h).shadow_results[v3]
    assert (r["verdict"], r["batch"], r["spent_usd"]) == ("over_cap", 1, 1.5) and h.jobs.eval_runs == evals + 1
    del h.wiring.child_env_extra["MC_SHADOW_COST"]
    # an eval still running whose own cost so far reaches the cap is stopped there
    h.jobs.hold_evals = True
    h.promote("shadow", v3)
    tick(h, 2)
    child = h.wiring._shadows[h.repo_id]["child"]
    Path(child["out"]).write_text('{"cost_usd": 2.5}', encoding="utf-8")
    tick(h, 3)
    r = record(h).shadow_results[v3]
    assert (r["verdict"], r["batch"], r["spent_usd"]) == ("over_cap", 2, 2.5) and h.jobs.terminated
    # a shadow the record holds with nothing scoring it (as a restart whose end line could not be written leaves it)
    h.promote("shadow", v3)
    tick(h, 2)
    h.wiring._cleanup_shadow_child(h.wiring._shadows.pop(h.repo_id))
    view = h.wiring.promotion_view(h.repo_id, "semi")
    assert (view["blocked"], view["shadow"]) == ("shadow_running", None)
    assert h.wiring.shadow_stop({"repo": h.repo_id})["ok"] is True
    store = record(h)
    assert store.shadow is None and store.shadow_results[v3]["verdict"] == "failed" and store.active == v2
    assert refused(h.wiring.shadow_stop, {"repo": h.repo_id}).status == 409  # nothing left to end
    h.jobs.hold_evals = False
    # a finished verdict: one per version, never shadowed again until one batch passes
    h.promote("shadow", v3)
    tick(h)
    assert record(h).shadow_results[v3]["verdict"] == "no_worse"
    (c,) = h.wiring.promotion_view(h.repo_id, "semi")["candidates"]
    assert (c["shadow_possible"], c["no_shadow"], c["recommend"]) == (False, "shadowed", "go_live")
    again = refused(h.prepare_promotion, "shadow", v3)
    assert (again.status, again.error, again.message) == (409, "not an option", W.SHADOWED)
    assert lg.shadow_batches(record(h), r["pin_hash"]) == {1, 2, 3, 4}


def test_a_shadow_is_only_offered_when_its_fresh_items_are_enough_and_within_the_cap(tmp_path):
    h, _first, _second, v2, v3 = two_versions(tmp_path, days=900)  # (5.2 D3q: enough fresh days for 300 a batch)
    key = (h.repo_id, h.wiring.pins[h.repo_id])
    spec = h.wiring._specs[key]

    def reason(shadow):
        h.wiring._specs[key] = dataclasses.replace(spec, shadow=shadow)
        (c,) = h.wiring.promotion_view(h.repo_id, "semi")["candidates"]
        return c["no_shadow"], c["question"]

    older = " Its evidence was against version 1, an older base than the live version."  # (fix round 6)
    assert reason(None) == ("no_fresh_items", f"{W.NO_FRESH} Make version 3 live?{older}")  # a bank: no shadow
    no, text = reason((4, 3))  # fewer than the floor of 5
    assert no == "not_enough_fresh_items" and "the test needs 5" in text
    no, text = reason((300, 3))  # 2 x 300 x $0.004 = $2.40, over the $2 cap
    assert no == "over_cap" and "$2.40" in text and "$2.00" in text
    assert reason((40, 3))[0] is None
    h.wiring._specs[key] = dataclasses.replace(spec, shadow=(300, 3))
    assert refused(h.prepare_promotion, "shadow", v3).error == "no shadow"
    # what was shown is what is committed: a plan that changes between prepare and commit is refused
    h.wiring._specs[key] = dataclasses.replace(spec, shadow=(40, 3))
    p = h.prepare_promotion("shadow", v3)
    h.wiring._specs[key] = dataclasses.replace(spec, shadow=(50, 3))
    assert refused(h.wiring.promote_commit, commit_body(p)).error == "stale"
    assert record(h).shadow is None and record(h).active == v2


def test_a_go_live_leaves_a_moved_ref_alone_marks_waiting_cards_and_a_never_live_version_is_never_put_back(tmp_path):
    h, first, _second, v2, v3 = two_versions(tmp_path)
    third = h.start_loop(iterations=1, start="pin")
    h.drive(third, propose=add_rule("sub", "mul", "div", "rem"))
    waiting = h.wiring.detail({"run_id": third})["card"]
    assert waiting is not None and waiting["status"] == "pending"
    h.settle(third)
    # (fix round 8) a card summary without its fixed lines is refused at the commit too, after the Hello
    card_p = h.wiring.card_prepare({"run_id": third, "card_id": waiting["id"], "decision": "approve"})
    h.wiring._cards[card_p["prepare_id"]].summary = bad = "\n".join(card_p["summary"].split("\n")[2:])
    unbound = refused(h.wiring.card_commit, {"prepare_id": card_p["prepare_id"], "nonce": card_p["nonce"],
                                             "signature": h.card_sign(card_p["prepare_id"], card_p["nonce"], bad)})
    assert (unbound.status, unbound.error) == (500, "summary refused")
    assert h.run(third).runner.pending_card()["id"] == waiting["id"]  # nothing was decided
    # someone moves the ref by hand: the go-live moves the record and leaves that ref where it is ("differs")
    hand = h.run(first).runner._version(1)["commit"]
    git(h.loop, "update-ref", W.ACTIVE_REF, hand)
    done = h.go_live(v3)
    assert (done["active"], done["ref"]) == (v3, "differs") and ref(h) == hand and record(h).active == v3
    # the go-live made the waiting card stale for good (its summary named the old active commit)
    assert h.run(third).meta["stale_cards"] == [waiting["id"]]
    assert [e["data"]["status"] for e in events_of(h, "loop.card") if e["run_id"] == third][-1] == "superseded"
    # a retired version that was never live is never put back
    never = h.record_entry("4" * 40, "5" * 64, state="retired")
    assert refused(h.prepare_promotion, "revert", never).error == "not an option"
    assert record(h).active == v3


def test_the_promotion_commit_rechecks_its_summary_an_unreadable_active_and_holds_the_repo_lock(tmp_path):
    """Fix round 8: after the Hello the commit refuses a summary without its fixed lines; a prepare refuses while the
    record's active commit is unknown; and the commit waits for the repo's lock (a launch or another move holding it)."""
    h, _first, _second, v2, v3 = two_versions(tmp_path)
    p = h.prepare_promotion("go_live", v3)
    h.wiring._promotions[p["prepare_id"]].summary = bad = "\n".join(p["summary"].split("\n")[2:])
    unbound = refused(h.wiring.promote_commit, commit_body(p, summary=bad))
    assert (unbound.status, unbound.error) == (500, "summary refused") and record(h).active == v2
    real = h.wiring._record_active
    h.wiring._record_active = lambda repo_id: (real(repo_id)[0], W.UNKNOWN_ACTIVE, None)
    try:
        unknown = refused(h.prepare_promotion, "go_live", v3)
    finally:
        h.wiring._record_active = real
    assert (unknown.status, unknown.error) == (500, "summary refused")
    # the commit waits while another holds the repo's lock, then goes on
    p = h.prepare_promotion("go_live", v3)
    lock, answer = h.wiring._repo_lock(h.repo_id), {}
    lock.acquire()
    try:
        worker = threading.Thread(target=lambda: answer.update(done=h.wiring.promote_commit(commit_body(p))),
                                  daemon=True)
        worker.start()
        worker.join(1.5)
        assert worker.is_alive() and "done" not in answer and record(h).active == v2
    finally:
        lock.release()
    worker.join(60)
    assert answer["done"]["active"] == v3 and record(h).active == v3


def test_a_ref_left_on_a_once_active_commit_follows_the_next_move_and_any_other_stays(tmp_path):
    """Fix round 9: a go-live's line written, its ref move cut off (a crash): the ref still names a commit the record
    once had active, so the next go-live or revert moves it on. A ref an agent or a hand moved elsewhere stays."""
    h, first, _second, v2, v3 = two_versions(tmp_path)
    real = h.wiring.loop_git
    h.wiring.loop_git = lambda cwd, args, **kw: \
        type("R", (), {"code": 1, "out": b"", "err": b""})() if "update-ref" in args else real(cwd, args, **kw)
    h.go_live(v3)  # the record moves; the ref stays on v2's commit
    h.wiring.loop_git = real
    assert record(h).active == v3 and ref(h) == v2.split(":")[0]
    assert h.wiring.promotion_view(h.repo_id, "semi")["ref"] == "differs"
    done = h.promote("revert", v2)  # v2's commit was once active: the ref follows
    assert done["ref"] == "ok" and ref(h) == v2.split(":")[0]
    done = h.promote("revert", v3)
    assert done["ref"] == "ok" and ref(h) == v3.split(":")[0]
    # a ref on a commit never active (the start version's) is left where it is
    hand = h.run(first).runner._version(1)["commit"]
    git(h.loop, "update-ref", W.ACTIVE_REF, hand)
    done = h.promote("revert", v2)
    assert done["ref"] == "differs" and ref(h) == hand and record(h).active == v2


def test_a_ref_stuck_on_an_older_once_active_commit_is_moved_on_to_a_third_version(tmp_path):
    """Fix round 9: the stuck ref names a once-active commit that is neither the live one nor the target, so only the
    once-active rule (not "already there") lets the next go-live move it."""
    h, first, _second, v2, v3 = two_versions(tmp_path)
    v1 = vid_of(h, first, 1)
    # a go-live of version 1 whose ref move never happened: the record says v1, the ref still names v2's commit
    h.wiring._promote_line(h.repo_id, {"action": "go_live", "id": v1, "active": v2, "purpose": "mc-golive-v1",
                                       "shadow": None})
    assert record(h).active == v1 and ref(h) == v2.split(":")[0]
    done = h.promote("go_live", v3)
    assert done["ref"] == "ok" and ref(h) == v3.split(":")[0] and record(h).active == v3


def test_a_record_only_shadow_blocks_a_new_run_and_a_stop_while_its_end_waits_keeps_the_verdict(tmp_path):
    """Fix rounds 3 and 5: a shadow the record holds with nothing in memory refuses a new run's prepare and its commit;
    a stop while a finished shadow's end line could not be written answers 503 and keeps that verdict."""
    h, _first, _second, v2, v3 = two_versions(tmp_path)
    launch = h.wiring.prepare(h.body())
    h.jobs.hold_evals = True
    h.promote("shadow", v3)
    tick(h, 2)
    h.wiring._cleanup_shadow_child(h.wiring._shadows.pop(h.repo_id))  # as a restart whose end line failed leaves it
    assert refused(h.wiring.prepare, h.body()).message == W.SHADOW_NO_RUN
    late = refused(h.wiring.commit, {"launch_id": launch["launch_id"], "nonce": launch["nonce"],
                                     "signature": h.sign(launch["launch_id"], launch["nonce"], launch["summary"])})
    assert (late.status, late.message) == (409, W.SHADOW_NO_RUN) and len(h.wiring.runs) == 2
    h.wiring.shadow_stop({"repo": h.repo_id})
    h.jobs.hold_evals = False
    # a finished verdict whose end line can't be written yet: a stop answers 503 and the verdict is what is recorded
    real = h.wiring._promote_line
    blocked = {"on": True}

    def failing_end(repo_id, data):
        if data["action"] == "shadow_ended" and blocked["on"]:
            raise W.WiringError(503, "history write failed", "x")
        return real(repo_id, data)
    h.wiring._promote_line = failing_end
    h.promote("shadow", v3)
    tick(h)
    sh = h.wiring._shadows[h.repo_id]
    assert sh["ending"] is not None and sh["ending"]["verdict"] == "no_worse"
    busy = refused(h.wiring.shadow_stop, {"repo": h.repo_id})
    assert (busy.status, busy.error) == (503, "history write failed")
    blocked["on"] = False
    h.wiring._promote_line = real
    tick(h)
    assert record(h).shadow is None and record(h).shadow_results[v3]["verdict"] == "no_worse"


def test_a_stop_ends_only_its_own_repos_leftover_and_waits_for_a_shadow_starting_elsewhere(tmp_path):
    """Fix round 4: ending a leftover shadow is per repo, under that repo's lock. A shadow being started on another repo
    (its line written, its memory not yet set, under that repo's lock) is never taken for a leftover."""
    from shadow_fixture import add_shadow
    from tools import new_loop
    from loop_wiring_harness import commit
    other = tmp_path / "other"
    new_loop.new_loop(other)
    commit(other, add_shadow(other), "shadow fixture")
    h = shadow_harness(tmp_path, more_repos=((other, "Other loop"),))
    b = h.repo_id_of(other)
    vb = h.record_entry(git(other, "rev-parse", "HEAD"), "e" * 64, repo=b)
    numbers = {"pin_hash": "d" * 64, "batch": 1, "items": 40, "needed": 12, "margin": 0.03, "cost_cap_usd": 2.0,
               "spent_usd": 0.0, "verdict": "running", "mean_diff": None, "lower": None}
    lock_b, started = h.wiring._repo_lock(b), threading.Event()

    def start_on_b():  # as _start_shadow does it under B's lock: the line first, then the memory
        with lock_b:
            h.wiring._promote_line(b, {"action": "shadow_started", "id": vb, "active": None,
                                       "purpose": "mc-shadow-v1", "shadow": numbers})
            started.set()
            threading.Event().wait(1.0)
            with h.wiring._mu:
                h.wiring._shadows[b] = {"target": vb}
    worker = threading.Thread(target=start_on_b, daemon=True)
    worker.start()
    started.wait(10)
    assert refused(h.wiring.shadow_stop, {"repo": h.repo_id}).status == 409  # repo A: nothing; B is not touched
    sweep = threading.Thread(target=h.wiring._end_leftover_shadows, daemon=True)  # every repo, as at a start
    sweep.start()
    worker.join(30)
    sweep.join(30)
    assert lg.fold(h.wiring._lineage_path(b).read_bytes()).shadow == vb  # B's shadow was never ended as a leftover
    with h.wiring._mu:
        del h.wiring._shadows[b]


def test_a_shadow_eval_that_writes_its_cost_only_at_the_end_is_stopped_on_the_time_estimate(tmp_path):
    """Fix round 1: the grader contract is a running cost in --out; a grader that writes nothing until its end (the
    fixture's) is stopped once one item a second at the cost per item reaches the cap, and that estimate is charged."""
    h, _first, _second, v2, v3 = two_versions(tmp_path)
    h.jobs.hold_evals = True
    h.promote("shadow", v3)
    tick(h, 2)
    sh = h.wiring._shadows[h.repo_id]
    assert sh["child"] is not None and sh["per_item"] == pytest.approx(0.004)
    killed = len(h.jobs.terminated)
    seconds = int(sh["cost_cap"] / sh["per_item"] / 2)  # half the cap's worth: still running
    h.clock.advance(seconds)
    h.wiring.tick()
    assert h.wiring._shadows[h.repo_id]["child"] is not None and len(h.jobs.terminated) == killed
    h.clock.advance(seconds + 5)  # past the cap's worth: stopped, charged its estimate
    tick(h, 3)
    r = record(h).shadow_results[v3]
    assert r["verdict"] == "over_cap" and r["spent_usd"] >= 2.0 and len(h.jobs.terminated) > killed
    assert record(h).active == v2
    h.jobs.hold_evals = False


def test_an_approved_version_judged_against_an_older_base_says_so(tmp_path):
    """Fix round 6: version 3 was made by a run that started from the pin (version 1's rules) while version 2 is live:
    its card says its evidence was against that older base."""
    h, first, _second, v2, v3 = two_versions(tmp_path)
    (c,) = h.wiring.promotion_view(h.repo_id, "semi")["candidates"]
    assert c["id"] == v3 and c["question"].endswith(
        "Its evidence was against version 1, an older base than the live version.")
    # with version 1's rules live (its base), the card says nothing more
    v1 = vid_of(h, first, 1)
    h.wiring._promote_line(h.repo_id, {"action": "go_live", "id": v1, "active": v2, "purpose": "mc-golive-v1",
                                       "shadow": None})
    (c,) = h.wiring.promotion_view(h.repo_id, "semi")["candidates"]
    assert c["id"] == v3 and "older base" not in c["question"]


def test_a_launch_prepared_before_the_record_moved_is_refused_even_when_the_ref_did_not_move(tmp_path):
    """The launch's start-from was chosen from the record's active version. A move written to the record meanwhile
    (here straight to it, so the ref stays where it was: only the record can tell) refuses the launch; prepared again,
    it starts from the new active version."""
    h, _first, _second, v2, v3 = two_versions(tmp_path)
    launch = h.wiring.prepare(h.body())
    h.wiring._promote_line(h.repo_id, {"action": "go_live", "id": v3, "active": v2, "purpose": "mc-golive-v1",
                                       "shadow": None})
    assert ref(h) == v2.split(":")[0]  # the ref did not move
    late = refused(h.wiring.commit, {"launch_id": launch["launch_id"], "nonce": launch["nonce"],
                                     "signature": h.sign(launch["launch_id"], launch["nonce"], launch["summary"])})
    assert (late.status, late.message) == (409, W.ACTIVE_CHANGED)
    assert len(h.wiring.runs) == 2  # nothing started
    again = h.wiring.prepare(h.body())
    started = h.wiring.commit({"launch_id": again["launch_id"], "nonce": again["nonce"],
                               "signature": h.sign(again["launch_id"], again["nonce"], again["summary"])})
    assert started["ok"] is True and len(h.wiring.runs) == 3


def test_a_go_live_prepared_before_another_moved_the_active_version_is_refused(tmp_path):
    h, _first, _second, v2, v3 = two_versions(tmp_path)
    late = h.prepare_promotion("go_live", v3)
    # someone else's move (another session, written straight to the record): the active version is no longer v2
    v1 = vid_of(h, _first, 1)
    h.wiring._promote_line(h.repo_id, {"action": "go_live", "id": v1, "active": v2, "purpose": "mc-golive-v1",
                                       "shadow": None})
    moved = refused(h.wiring.promote_commit, commit_body(late))
    assert (moved.status, moved.message) == (409, W.ACTIVE_MOVED)
    assert record(h).active == v1 and record(h).entries[v3]["state"] == "approved"
    h.promote("revert", v2)
    late = h.prepare_promotion("go_live", v3)
    h.go_live(v3)
    h.promote("revert", v2)
    stale = refused(h.wiring.promote_commit, commit_body(late))  # v3's summary said "Active commit: <v2>": still v2,
    # but its state changed (it was made live and put back): the re-check under the lock refuses it
    assert stale.status == 409
    assert record(h).active == v2
    # a summary that would not open with its fixed lines is never offered for Hello
    real = W.promotion_summary
    try:
        W.promotion_summary = lambda *a, **kw: "\n".join(real(*a, **kw).split("\n")[2:])
        broken = refused(h.prepare_promotion, "revert", v3)  # (v3 was live and put back: a revert target now)
        assert (broken.status, broken.error) == (500, "summary refused")
    finally:
        W.promotion_summary = real
