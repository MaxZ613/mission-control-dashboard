"""5.2 D5 (docs/briefs/s5-2-d5-gates-ab.md): declared slices, the slice guard and A/B through the real wiring.

The fixture loop of tests/d5_fixture.py declares three slices and reports two more; a version with a `rule: div` line
scores 0 on one slice of the unseen items. A/B runs the fixture loop's own eval on two versions from the record, paired
on the same items of one split, under its own Hello purpose (mc-ab-v1) and a cost cap. No model, no cost, no real loop
repo.
"""
from __future__ import annotations

import dataclasses
import json
import re
import threading
from pathlib import Path

import pytest

from core.agents import launcher
from core.agents import lineage as lg
from core.agents import loop_gates
from core.agents import loop_wiring as W
from core.agents import loops
from core.agents import presence as P
from d5_fixture import CANARIES, SLICES, d5_harness
from loop_wiring_harness import ALICE, LH, add_rule, commit
from test_agents_b7 import MALLORY

pytestmark = pytest.mark.timeout(900)
ROOT = Path(__file__).resolve().parent.parent


def record(h: LH) -> lg.Store:
    return lg.fold(h.wiring._lineage_path(h.repo_id).read_bytes())


def vid_of(h: LH, run_id: str, number: int) -> str:
    v = h.run(run_id).runner._version(number)
    return lg.version_id(v["commit"], v["tree_hash"])


def refused(fn, *args):
    with pytest.raises(launcher.LaunchError) as caught:
        fn(*args)
    return caught.value


def tick(h: LH, n: int = 6) -> None:
    for _ in range(n):
        h.clock.advance(1)
        h.wiring.tick()


def restart(h: LH) -> LH:
    h.launcher.close()
    return LH(h.tmp, jobs=h.jobs, clock=h.clock)


def feed(h: LH, run_id: str) -> list[str]:
    return [row["text"] for row in h.run(run_id).runner.s["feed"]]


def no_canary(text: str, allow=()) -> bool:
    """No canary slice name (tests/d5_fixture.py) in `text`, but those in `allow`; the leak named when there is one."""
    leaked = [c for c in CANARIES if c in text and c not in allow]
    assert not leaked, leaked
    return True


def ab_prepare(h: LH, a: str, b: str, split: str = "dev", privacy: str = "semi") -> dict:
    return h.wiring.ab_prepare({"repo": h.repo_id, "a": a, "b": b, "split": split, "privacy": privacy})


def ab_body(p: dict, key=ALICE, purpose: str = P.AB, summary: str | None = None) -> dict:
    return {"prepare_id": p["prepare_id"], "nonce": p["nonce"],
            "signature": LH.sign(p["prepare_id"], p["nonce"], p["summary"] if summary is None else summary, key,
                                 purpose)}


def ab_start(h: LH, a: str, b: str, split: str = "dev") -> dict:
    p = ab_prepare(h, a, b, split)
    assert p["purpose"] == P.AB == "mc-ab-v1"
    return h.wiring.ab_commit(ab_body(p))


def one_version(tmp_path, **kw):
    """Version 1 (the start) and version 2 (sub and mul: better, every slice up), approved; the run stopped."""
    h = d5_harness(tmp_path, **kw)
    run = h.start_loop(iterations=1)
    h.drive(run)
    h.decide(run)
    h.settle(run)
    return h, run, vid_of(h, run, 1), vid_of(h, run, 2)


# --- the slice guard and undeclared slices, on the fixture loop -----------------------------------------------------------
def test_on_the_fixture_loop_a_planted_candidate_is_turned_down_by_the_slice_guard_and_undeclared_slices_are_counted(
        tmp_path):
    h = d5_harness(tmp_path)
    run = h.start_loop(iterations=1)
    h.drive(run, propose=add_rule("sub", "mul", "div"))
    runner = h.run(run).runner
    v2 = runner.s["versions"]["2"]
    assert runner.pending_card() is None and v2["status"] == "turned_down", (v2["lines"][-3:], v2["stats"])
    assert v2["gate"]["gate"] == "slice_guard" and v2["gate"]["code"] == "slice_worse"
    assert v2["gate"]["numbers"]["slice"] == 2 and v2["gate"]["numbers"]["slices"] == 3
    reason = [t for t in feed(h, run) if t.startswith("Version 2 rejected by the rules: made slice 2 of 3 worse by")]
    assert len(reason) == 1, feed(h, run)
    # said once, at the first scoring that reported them (the practice items), not again at each later scoring
    said = [t for t in feed(h, run) if "undeclared" in t]
    assert said == ["2 undeclared slices ignored when version 1 was scored on practice questions"], said
    assert runner.s["slices_ignored"] == 2
    # the reason names the slice at privacy off and keeps the index at semi and full
    off = h.wiring.detail({"run_id": run, "privacy": "off"})
    semi = h.wiring.detail({"run_id": run, "privacy": "semi"})
    full = h.wiring.detail({"run_id": run, "privacy": "full"})
    named = [r["text"] for r in off["feed"] if "rejected by the rules" in r["text"]]
    assert named and f"made slice {SLICES[1]} worse by" in named[0]
    for view in (semi, full):
        texts = json.dumps(view)
        assert "made slice 2 of 3 worse by" in texts
        assert no_canary(texts)
        assert view["slices"]["names"] is None and view["slices"]["count"] == 3
    assert off["slices"]["names"] == SLICES
    # the lineage keeps indexes only: no slice name (declared or not) anywhere in the record, nor in the run's record
    assert no_canary(h.wiring._lineage_path(h.repo_id).read_text(encoding="utf-8"))
    assert no_canary(json.dumps(runner.record()), allow=SLICES)  # the runner's own record: declared names only
    store = record(h)
    gates = [g for e in store.entries.values() for a in e["appearances"] for g in (a.get("gates") or [])]
    assert any(g["gate"] == "slice_guard" and g["numbers"]["slice"] == 2 for g in gates)


def test_a_clean_candidate_passes_every_new_gate_and_the_view_has_weakness_counts_and_tradeoff_points(tmp_path):
    h, run, v1, v2 = one_version(tmp_path)
    runner = h.run(run).runner
    gates = [line["gate"] for line in runner.s["versions"]["2"]["lines"]]
    assert gates[-3:] == ["item_check", "cost_quality", "slice_guard"] or gates[-2:] == ["cost_quality", "slice_guard"]
    view = h.wiring.detail({"run_id": run, "privacy": "semi"})
    assert {w["version"] for w in view["weakness"]} >= {1, 2}
    assert all(set(w) >= {"weak", "of", "scored"} and w["of"] == 3 for w in view["weakness"])
    points = {p["version"]: p for p in view["tradeoff"]["points"]}
    assert set(points) >= {1, 2} and view["tradeoff"]["share"] == 0.2


# --- A/B ------------------------------------------------------------------------------------------------------------------
def test_an_ab_scores_both_versions_paired_answers_with_the_one_rule_and_counts_its_looks(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    pin_hash = h.wiring._pin_hash_of(h.repo_id, h.wiring.pins[h.repo_id])
    key = f"{h.repo_id}:{pin_hash}"
    before = dict(h.wiring.looks.get(key) or {"train": 0, "dev": 0, "holdout": 0})
    evals = h.jobs.eval_runs
    done = ab_start(h, v1, v2, "dev")
    assert done["status"] == "running" and record(h).ab == done["ab_id"]
    tick(h, 8)
    store = record(h)
    assert store.ab is None
    result = store.ab_results[done["ab_id"]]
    n = result["numbers"]
    assert h.jobs.eval_runs == evals + 2  # one scoring per version
    assert n["looks"] == 2 and n["items"] == 4  # both scored on the same 4 check items
    assert h.wiring.looks[key]["dev"] == before["dev"] + 2 and h.wiring.looks[key]["holdout"] == before["holdout"]
    assert n["verdict"] == loop_gates.noise_label(n["improvement"], n["bar"]) in ("better", "within_noise")
    assert n["improvement"] == pytest.approx(n["b_mean"] - n["a_mean"]) and n["improvement"] > 0  # the paired mean
    assert n["b_mean"] > n["a_mean"] and n["spent_usd"] == pytest.approx(0.02)
    semi = h.wiring.detail({"run_id": _run, "privacy": "semi"})
    assert no_canary(json.dumps(semi))  # the A/B view, the slices and the reasons at semi: indexes only
    view = semi["ab"]
    (row,) = view["results"]
    assert row["verdict"] == n["verdict"] and row["looks"] == 2 and row["a_number"] == 1 and row["b_number"] == 2
    assert row["words"] == W.ab_words(1, 2, n)
    # the record folds again to the same answer (refold-safe)
    again = lg.fold(h.wiring._lineage_path(h.repo_id).read_bytes())
    assert again.ab_results == store.ab_results and again.ab is None
    # the looks survive a restart with the rest of the state
    h2 = restart(h)
    assert h2.wiring.looks[key]["dev"] == before["dev"] + 2


def test_an_ab_on_the_unseen_items_counts_unseen_looks_and_a_swapped_pair_reads_worse(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    pin_hash = h.wiring._pin_hash_of(h.repo_id, h.wiring.pins[h.repo_id])
    key = f"{h.repo_id}:{pin_hash}"
    unseen = h.wiring.looks[key]["holdout"]
    done = ab_start(h, v2, v1, "holdout")
    tick(h, 8)
    n = record(h).ab_results[done["ab_id"]]["numbers"]
    assert n["verdict"] == "worse" and n["looks"] == 2 and h.wiring.looks[key]["holdout"] == unseen + 2


def test_one_ab_per_repo_and_none_beside_a_run_and_an_ab_blocks_runs_and_promotions(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    h.jobs.hold_evals = True
    ab_start(h, v1, v2)
    tick(h, 2)
    assert h.wiring.restart_blockers()  # its eval counts as a live child
    busy = refused(ab_prepare, h, v1, v2)
    assert (busy.status, busy.error) == (409, "ab running")
    # nothing else starts on the repo while it runs
    assert refused(h.wiring.prepare, h.body(start="pin")).status == 409
    assert refused(h.prepare_promotion, "go_live", v2).status == 409
    assert h.wiring.ab_stop({"repo": h.repo_id}) == {"ok": True, "repo": h.repo_id, "status": "ended_early"}
    assert record(h).ab is None and h.jobs.terminated
    h.jobs.hold_evals = False
    # a live run refuses an A/B
    run = h.start_loop(iterations=1, start="pin")
    live = refused(ab_prepare, h, v1, v2)
    assert (live.status, live.error) == (409, "run live")
    h.settle(run)


def test_an_ab_is_refused_during_a_shadow(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    h.wiring._shadows[h.repo_id] = {"stand_in": True}  # a shadow in memory (its record line aside)
    try:
        busy = refused(ab_prepare, h, v1, v2)
        assert (busy.status, busy.error) == (409, "shadow running")
    finally:
        del h.wiring._shadows[h.repo_id]
    assert ab_prepare(h, v1, v2)["purpose"] == P.AB  # and with it gone, it is offered


def test_the_cap_ends_an_ab_on_its_running_estimate_and_a_whole_second_eval_never_passes_it(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    # the first eval says it cost $1.50: a second like it would pass the $2 cap, so it never starts
    h.wiring.child_env_extra["MC_D5_COST"] = "1.5"
    evals = h.jobs.eval_runs
    done = ab_start(h, v1, v2)
    tick(h, 6)
    n = record(h).ab_results[done["ab_id"]]["numbers"]
    assert (n["verdict"], n["spent_usd"], n["looks"]) == ("over_cap", 1.5, 1) and h.jobs.eval_runs == evals + 1
    del h.wiring.child_env_extra["MC_D5_COST"]
    # an eval that writes nothing until its end is stopped once its time estimate reaches the cap, and charged it
    h.jobs.hold_evals = True
    done = ab_start(h, v1, v2)
    tick(h, 2)
    ab = h.wiring._abs[h.repo_id]
    assert ab["child"] is not None and ab["per_item"] > 0
    killed = len(h.jobs.terminated)
    seconds = int(ab["plan"]["cost_cap"] / ab["per_item"] / 2)
    h.clock.advance(seconds)
    h.wiring.tick()
    assert h.wiring._abs[h.repo_id]["child"] is not None and len(h.jobs.terminated) == killed
    h.clock.advance(seconds + 5)
    tick(h, 3)
    n = record(h).ab_results[done["ab_id"]]["numbers"]
    assert n["verdict"] == "over_cap" and n["spent_usd"] >= 2.0 and len(h.jobs.terminated) > killed
    h.jobs.hold_evals = False


def test_the_proof_is_bound_to_its_purpose_and_the_nonce_is_good_once(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    for purpose in (P.SHADOW, P.GOLIVE, P.CARD, launcher.PURPOSE):  # any other purpose's signature is refused
        p = ab_prepare(h, v1, v2)
        bad = refused(h.wiring.ab_commit, ab_body(p, purpose=purpose))
        assert (bad.status, bad.error) == (403, "proof refused")
        assert refused(h.wiring.ab_commit, ab_body(p)).error == "unknown ab"  # the prepare is used up either way
    p = ab_prepare(h, v1, v2)
    assert refused(h.wiring.ab_commit, ab_body(p, key=MALLORY)).status == 403  # not the enrolled key
    p = ab_prepare(h, v1, v2)
    assert refused(h.wiring.ab_commit, ab_body(p, summary=p["summary"] + " ")).status == 403  # another summary
    # an A/B nonce never stands in for a promotion's, nor the other way round
    p = ab_prepare(h, v1, v2)
    cross = refused(h.wiring.promote_commit, ab_body(p))
    promo = h.prepare_promotion("go_live", v2)
    back = refused(h.wiring.ab_commit, ab_body(promo))
    # each kind keeps its own prepares, so the other's id is simply unknown there (the purpose-bound nonce is the
    # second lock, checked above with every other purpose's signature)
    assert (cross.status, cross.error) == (409, "unknown promotion")
    assert (back.status, back.error) == (409, "unknown ab")
    # the good one, once; its summary carries no slice name
    p = ab_prepare(h, v1, v2)
    assert no_canary(p["summary"]) and no_canary(json.dumps(ab_prepare(h, v1, v2, privacy="full")))
    body = ab_body(p)
    assert h.wiring.ab_commit(body)["status"] == "running"
    assert refused(h.wiring.ab_commit, body).error == "unknown ab"
    # the summary opens with its fixed lines: B as the target, the active commit, A and the split
    active_commit = h.wiring._record_active(h.repo_id)[1]
    assert W.ab_summary_bound(p["summary"], v1, v2, "dev", active_commit)
    assert not W.ab_summary_bound(p["summary"], v2, v1, "dev", active_commit)
    assert not W.ab_summary_bound(p["summary"], v1, v2, "holdout", active_commit)
    h.wiring.ab_stop({"repo": h.repo_id})


def test_a_commit_after_the_active_version_or_the_plan_moved_starts_nothing(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    # the record's active version moved between the summary and the proof (a stand-in for a go-live meanwhile)
    p = ab_prepare(h, v1, v2)
    real_active = h.wiring._record_active
    store, commit, active_id = real_active(h.repo_id)
    h.wiring._record_active = lambda repo_id: (store, "f" * 40, active_id)
    moved = refused(h.wiring.ab_commit, ab_body(p))
    assert (moved.status, moved.error) == (409, "stale")
    h.wiring._record_active = real_active
    # the pin, noise or cost changed (a stand-in: the plan comes back with another cap)
    p = ab_prepare(h, v1, v2)
    real_problem = h.wiring._ab_problem

    def other_cap(*args):
        problem, plan = real_problem(*args)
        return problem, dict(plan, cost_cap=plan["cost_cap"] + 1.0)
    h.wiring._ab_problem = other_cap
    changed = refused(h.wiring.ab_commit, ab_body(p))
    assert (changed.status, changed.error) == (409, "stale")
    h.wiring._ab_problem = real_problem
    assert record(h).ab is None and not record(h).ab_results and h.repo_id not in h.wiring._abs
    assert h.wiring.ab_commit(ab_body(ab_prepare(h, v1, v2)))["status"] == "running"  # unchanged: it starts
    h.wiring.ab_stop({"repo": h.repo_id})


# --- fix round (docs/briefs/s5-2-d5-review.md) ----------------------------------------------------------------------------
def test_prepare_refuses_over_the_cap_with_no_pin_and_with_an_unknown_active_version(tmp_path, monkeypatch):
    h, _run, v1, v2 = one_version(tmp_path)
    evals = h.jobs.eval_runs
    monkeypatch.setattr(loop_gates, "AB_COST_CAP_USD", 0.001)  # the estimate (2 x 4 items x $0.004) is over it
    over = refused(ab_prepare, h, v1, v2)
    assert (over.status, over.error) == (409, "over cap") and "over its $0.00 cap" in over.message
    monkeypatch.undo()
    pin = h.wiring.pins.pop(h.repo_id)
    nopin = refused(ab_prepare, h, v1, v2)
    assert (nopin.status, nopin.error) == (409, "no pin")
    h.wiring.pins[h.repo_id] = pin
    real_active = h.wiring._record_active
    store = real_active(h.repo_id)[0]
    h.wiring._record_active = lambda repo_id: (store, W.UNKNOWN_ACTIVE, None)
    unknown = refused(ab_prepare, h, v1, v2)
    assert (unknown.status, unknown.error) == (500, "summary refused")
    h.wiring._record_active = real_active
    assert h.jobs.eval_runs == evals and record(h).ab is None and not h.wiring._ab_pending
    assert ab_prepare(h, v1, v2)["purpose"] == P.AB  # all back: offered


def test_noise_from_another_grader_pin_is_not_used(tmp_path):
    h, run1, v1, v2 = one_version(tmp_path)
    assert ab_prepare(h, v1, v2)["purpose"] == P.AB  # the first pin's noise is known
    # re-pin: the grader changes (the test's own copy of the toy loop), and a run under the new pin starts and stops
    # before any unseen judgement, so no noise is known under it
    base = h.loop / "immutable" / "eval_base.py"
    commit(h.loop, {"immutable/eval_base.py": base.read_bytes() + b"\n# grader edited\n"}, "re-pin")
    run2 = h.start_loop(iterations=1, pin=h.head(), start="pin")
    h.settle(run2)
    assert h.run(run2).meta["pin_hash"] != h.run(run1).meta["pin_hash"]
    nonoise = refused(ab_prepare, h, v1, v2)
    assert (nonoise.status, nonoise.error) == (409, "no noise") and "grader pin" in nonoise.message


def test_a_commit_pruned_from_the_repo_is_refused_at_prepare_and_at_commit_before_any_spend(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    gone = v2.split(":", 1)[0]
    real_git = h.wiring.loop_git

    def pruned(cwd, args, **kw):
        if args and args[-1] == f"{gone}^{{commit}}":
            return loops.LoopGitResult(1)
        return real_git(cwd, args, **kw)
    evals = h.jobs.eval_runs
    h.wiring.loop_git = pruned
    at_prepare = refused(ab_prepare, h, v1, v2)
    assert (at_prepare.status, at_prepare.error) == (409, "commit missing")
    assert at_prepare.message.startswith("Version 2's commit is no longer in the loop repository")
    h.wiring.loop_git = real_git
    p = ab_prepare(h, v1, v2)  # present when prepared; pruned before Hello
    h.wiring.loop_git = pruned
    at_commit = refused(h.wiring.ab_commit, ab_body(p))
    assert (at_commit.status, at_commit.error) == (409, "commit missing")
    h.wiring.loop_git = real_git
    assert h.jobs.eval_runs == evals and record(h).ab is None and h.repo_id not in h.wiring._abs


def test_a_leftover_ab_ends_with_what_it_really_spent_and_looked_at(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    done = ab_start(h, v1, v2)
    for _ in range(12):  # the first eval runs and is read; the second is spawned and left running
        h.clock.advance(1)
        h.wiring.tick()
        ab = h.wiring._abs.get(h.repo_id)
        if ab is not None and ab["looks"] >= 1:
            h.jobs.hold_evals = True
        if ab is not None and ab["looks"] == 2:
            break
    ab = h.wiring._abs[h.repo_id]
    assert ab["step"] == 1 and ab["looks"] == 2 and ab["spent"] == pytest.approx(0.01)
    assert h.wiring.ab_progress[h.repo_id] == {"ab_id": done["ab_id"], "spent": 0.01, "looks": 2}
    h.jobs.hold_evals = False
    h2 = restart(h)  # the second eval dies with the collector
    n = record(h2).ab_results[done["ab_id"]]["numbers"]
    assert (n["verdict"], n["spent_usd"], n["looks"]) == ("failed", 0.01, 2)  # not the start line's $0 and 0 looks
    assert h.repo_id not in h2.wiring.ab_progress


def test_the_spend_is_kept_as_soon_as_an_eval_is_read_even_while_the_next_waits_for_a_slot(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    done = ab_start(h, v1, v2)
    for _ in range(6):  # the first eval spawns (and the fake runs it at once)
        h.clock.advance(1)
        h.wiring.tick()
        if h.wiring._abs[h.repo_id]["looks"] == 1:
            break
    h.wiring._slots = lambda kind: False  # no free run slot: the second eval waits
    tick(h, 3)
    ab = h.wiring._abs[h.repo_id]
    assert (ab["step"], ab["looks"], ab["spent"]) == (1, 1, pytest.approx(0.01))
    assert h.wiring.ab_progress[h.repo_id] == {"ab_id": done["ab_id"], "spent": 0.01, "looks": 1}
    h2 = restart(h)
    n = record(h2).ab_results[done["ab_id"]]["numbers"]
    assert (n["verdict"], n["spent_usd"], n["looks"]) == ("failed", 0.01, 1)


def test_an_ab_only_in_the_record_blocks_a_new_run(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    h.jobs.hold_evals = True
    ab_start(h, v1, v2)
    tick(h, 2)
    assert h.wiring.restart_blockers() == 1  # its eval is the one live child
    h.wiring._abs.pop(h.repo_id)  # memory lost it; the record still says it runs
    blocked = refused(h.wiring.prepare, h.body(start="pin"))
    assert (blocked.status, blocked.error) == (409, "ab running")
    h.jobs.hold_evals = False


def test_the_commit_rechecks_the_summary_and_holds_the_repos_lock(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    p = ab_prepare(h, v1, v2)
    swapped = p["summary"].replace(f"Against: {v1}", f"Against: {v2}", 1)  # signed, but not bound to the pair
    h.wiring._ab_pending[p["prepare_id"]] = dataclasses.replace(h.wiring._ab_pending[p["prepare_id"]],
                                                               summary=swapped)
    bad = refused(h.wiring.ab_commit, ab_body(p, summary=swapped))
    assert (bad.status, bad.error) == (500, "summary refused") and record(h).ab is None
    # a commit waits for the repo's lock (held here by another step on the repo)
    p = ab_prepare(h, v1, v2)
    lock, held, done = h.wiring._repo_lock(h.repo_id), threading.Event(), threading.Event()
    release = threading.Event()

    def hold():
        with lock:
            held.set()
            release.wait(10)
    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    answer = {}

    def commit_it():
        answer["got"] = h.wiring.ab_commit(ab_body(p))
        done.set()
    worker = threading.Thread(target=commit_it)
    worker.start()
    assert not done.wait(0.5)  # still waiting for the lock
    release.set()
    holder.join(10)
    worker.join(30)
    assert done.is_set() and answer["got"]["status"] == "running"
    h.wiring.ab_stop({"repo": h.repo_id})


def test_on_the_fixture_loop_a_grader_that_sends_no_item_counts_has_no_slice_judged(tmp_path):
    h = d5_harness(tmp_path)
    h.wiring.child_env_extra["MC_D5_NOCOUNT"] = "1"
    run = h.start_loop(iterations=1)
    h.drive(run, propose=add_rule("sub", "mul", "div"))
    runner = h.run(run).runner
    card = runner.pending_card()
    assert card is not None and card["version"] == 2  # the planted slice drop is not judged without counts
    assert card["gates"][-1]["reason"] == "No declared slice got worse past its allowance (0 of 3 judged, 3 not " \
                                          "judged (no item count))"


def test_bad_ab_requests_are_refused_before_anything(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    for body in ({"repo": h.repo_id, "a": v1, "b": v2}, {"repo": h.repo_id, "a": v1, "b": v2, "split": "train"},
                 {"repo": h.repo_id, "a": v1, "b": v2, "split": "shadow"},
                 {"repo": h.repo_id, "a": v1, "b": v2, "split": "dev", "extra": 1},
                 {"repo": h.repo_id, "a": "nope", "b": v2, "split": "dev"}):
        assert refused(h.wiring.ab_prepare, body).status == 400
    same = refused(ab_prepare, h, v1, v1)
    assert (same.status, same.error) == (409, "not an option")
    unknown = refused(ab_prepare, h, v1, f"{'9' * 40}:none")
    assert unknown.error == "not an option"
    assert refused(h.wiring.ab_stop, {"repo": h.repo_id}).status == 409  # nothing to stop
    assert refused(h.wiring.ab_commit, {"prepare_id": "x"}).status == 400
    assert record(h).ab is None and not record(h).ab_results


def test_a_stop_whose_end_line_cannot_be_written_says_so_and_the_next_tick_writes_it(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    h.jobs.hold_evals = True
    done = ab_start(h, v1, v2)
    tick(h, 2)
    real = h.wiring._ab_line

    def broken(repo_id, data):
        if data["action"] == "ab_ended":
            raise W.WiringError(503, "history write failed", "stand-in")
        return real(repo_id, data)
    h.wiring._ab_line = broken
    stop = refused(h.wiring.ab_stop, {"repo": h.repo_id})
    assert (stop.status, stop.error) == (503, "history write failed")  # not a 200 while its end waits
    assert record(h).ab == done["ab_id"] and h.wiring._abs[h.repo_id]["ending"]["verdict"] == "ended_early"
    again = refused(h.wiring.ab_stop, {"repo": h.repo_id})  # a second stop keeps the waiting end, not a new one
    assert again.status == 503
    # a step that breaks while the end waits keeps the waiting end's numbers (not "failed")
    h.wiring._ab_line = real
    h.wiring._tick_ab = lambda repo_id, ab: (_ for _ in ()).throw(RuntimeError("stand-in"))
    tick(h, 1)
    store = record(h)
    assert store.ab is None and store.ab_results[done["ab_id"]]["numbers"]["verdict"] == "ended_early"
    assert h.repo_id not in h.wiring._abs
    h.jobs.hold_evals = False


def test_a_step_that_breaks_ends_the_ab_as_failed_once(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    h.jobs.hold_evals = True
    done = ab_start(h, v1, v2)
    tick(h, 2)
    ended = h.wiring.counts["abs_ended"]
    real_end = h.wiring._end_ab

    def end_then_break(repo_id, ab):  # the step itself ends the A/B, then raises: the handler must not end it again
        real_end(repo_id, ab, "failed")
        raise RuntimeError("stand-in")
    h.wiring._tick_ab = end_then_break
    tick(h, 1)
    assert h.wiring.counts["abs_ended"] == ended + 1
    store = record(h)
    assert store.ab is None and store.ab_results[done["ab_id"]]["numbers"]["verdict"] == "failed"
    h.jobs.hold_evals = False


def test_a_restart_ends_a_running_ab_as_failed(tmp_path):
    h, _run, v1, v2 = one_version(tmp_path)
    h.jobs.hold_evals = True
    done = ab_start(h, v1, v2)
    tick(h, 2)
    h.jobs.hold_evals = False
    h2 = restart(h)
    store = record(h2)
    assert store.ab is None and store.ab_results[done["ab_id"]]["numbers"]["verdict"] == "failed"
    assert ab_prepare(h2, v1, v2)["purpose"] == P.AB  # the repo is free again


# --- never from an agent's path -------------------------------------------------------------------------------------------
@pytest.mark.parametrize("extra", [
    {"ab": {"a": "x", "b": "y"}}, {"a": f"{'1' * 40}:none", "b": f"{'2' * 40}:none", "split": "dev"},
    {"purpose": "mc-ab-v1"}, {"action": "ab"},
])
def test_a_launch_request_naming_an_ab_is_refused(tmp_path, extra):
    h = LH(tmp_path)
    status, body = h.launcher.request_launch({"template": "loop-run", "repo": "loop", **extra})
    assert (status, body) == (400, {"error": "bad request"})


def test_the_ab_routes_are_app_only_and_no_hook_or_desk_command_reaches_them():
    from core.agents import collector
    assert {k: v for k, v in collector.LOOP_ROUTES.items() if k.startswith("ab/")} == {
        "ab/prepare": "ab_prepare", "ab/commit": "ab_commit", "ab/stop": "ab_stop"}

    class Stub:
        launcher = None
    app = object()
    routes = collector.loop_routes(Stub(), app)
    assert all(r.principal is app for r in routes)  # the app's signed key only: never the hook ingest token
    for module in ("hook_ingest.py", "launcher.py", "jobs.py"):
        source = (ROOT / "core" / "agents" / module).read_text(encoding="utf-8")
        assert not re.search(r"\bab_(prepare|commit|stop)\b|mc-ab-v1|\.AB\b", source), module
    collector_src = (ROOT / "core" / "agents" / "collector.py").read_text(encoding="utf-8")
    commands = set(re.findall(r'command\.name == "(\w+)"', collector_src))
    assert commands and not any("ab" == c or c.startswith("ab_") for c in commands)
    assert "ab" not in launcher.REQUEST_KEYS and not set(launcher.REQUEST_KEYS) & {"a", "b", "split"}
