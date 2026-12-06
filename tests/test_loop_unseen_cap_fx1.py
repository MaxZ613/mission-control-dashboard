"""Stage 5.2 FX1, the hard cap on unseen looks per grader pin (the user's decision 3, 2026-12-02; D9 red team way 1).

The cap is D6's fresh-set number (loop_gates.unseen_cap: the unseen item count, or loop.json's look_limits.fresh_set).
An unseen scoring starts only when all its runs fit under it; past it the run stops with the fixed reason "Unseen set used
up: re-pin to go on", so no new card can follow. A launch and an A/B on the unseen items are refused before Hello when
their looks would pass it. Tidy cases first (one rule each), then the realistic shapes: several runs on one pin, repeats,
a restart, earlier A/B looks.
Fakes only: the runner Sim (no process), and the real wiring on the D5 fixture loop with fake jobs (no model, no cost).
"""
from __future__ import annotations

import pytest

from core.agents import launcher
from core.agents import loop_gates
from core.agents import loop_runner as lr
from core.agents import loop_wiring as W
from loop_runner_fakes import Sim, check_feed_words, eval_file, loop_json, roundtrip

pytestmark = pytest.mark.timeout(900)  # (the wiring cases drive the real fixture loop, as tests/test_loop_d5_wiring.py)
USED_UP = ("The unseen {noun} have been scored as often as they safely can be. A fresh set of unseen {noun} is "
           "needed to go on")  # 5.2 DF-A: the agreed stop sentence with the loop's noun
USED_DAYS = USED_UP.format(noun="days")  # (the runner fakes' loop)


# --- the rule ------------------------------------------------------------------------------------------------------------
def test_the_cap_is_the_fresh_set_number_and_an_override_moves_it():
    assert loop_gates.unseen_cap(12) == 12 and loop_gates.unseen_cap(5) == 5
    assert loop_gates.unseen_cap(12, (3, 7)) == 7  # loop.json's look_limits: {warn: 3, fresh_set: 7}
    assert loop_gates.UNSEEN_USED_UP == USED_UP and loop_gates.used_up_words() == USED_UP.format(noun="items")


@pytest.mark.parametrize("looks, runs, cap, room", [
    (0, 1, 4, True), (3, 1, 4, True), (4, 1, 4, False),  # at the cap: nothing more
    (2, 3, 4, False), (1, 3, 4, True),  # every run of a scoring must fit (never past the cap, not even by one)
    (0, 0, 0, True), (5, 1, 4, False)])
def test_a_scoring_fits_only_when_all_its_runs_fit(looks, runs, cap, room):
    assert loop_gates.unseen_room(looks, runs, cap) is room


# --- the runner (fixture: 4 unseen days, so the cap is 4; one run per unseen scoring) ---------------------------------
def better_try(sim: Sim, i: int) -> None:
    sim.candidate(i, dev=0.7)  # better on the check days: the pick sends it to the unseen days


def test_one_look_below_the_cap_a_better_try_makes_a_card():
    sim = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 2})
    sim.setup()  # 3 looks
    better_try(sim, 1)
    assert sim.cand_status() == "holdout"
    sim.holdout(0.9)  # the 4th look: exactly at the cap, allowed
    assert sim.card() is not None and sim.runner.unseen_looks() == 4 == sim.runner.unseen_cap()
    # then no room for another try: the run stops, and its card still waits for the user's decision
    assert sim.s["stop_reason"] == "unseen_used_up" and sim.card() is not None


def test_at_the_cap_no_paid_try_starts_and_the_run_stops_with_the_fixed_reason():
    """FX1 review 2: a try whose pick could never be scored on the unseen items is never paid for."""
    sim = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 3})
    sim.setup()  # 4 looks: the cap
    sim.tick()
    assert sim.s["phase"] == "stopped" and sim.s["stop_reason"] == "unseen_used_up"
    assert not [c for c in sim.of(lr.StartChild) if c.role == "propose"] and sim.s["iteration"] == 0
    texts = sim.feed()
    assert texts[-1] == "Stopped: the unseen days have been scored as often as they safely can be. A fresh set of unseen days is needed to go on"
    check_feed_words(texts)
    assert [e.fields["reason"] for e in sim.events("loop.stopped")] == ["unseen_used_up"]
    view = lr.view_model(sim.runner)
    assert view["status"] == "stopped" and view["stop_reason"] == "unseen_used_up"


def test_with_room_for_too_few_repeats_no_paid_try_starts():
    sim = Sim(repeats=3, prior_looks={"train": 0, "dev": 0, "holdout": 0})
    sim.tick()
    sim.end_eval(eval_file("train", 0.5))
    sim.end_eval(eval_file("dev", 0.5, runs=lr.K_RERUNS))
    sim.end_eval(eval_file("holdout", 0.5, runs=3))  # 3 of 4: one look left, a pick needs 3
    sim.tick()
    assert sim.s["stop_reason"] == "unseen_used_up" and not [c for c in sim.of(lr.StartChild) if c.role == "propose"]
    # FX1 fix round (E2): with a look left, the words never say "used up"
    assert sim.feed()[-1] == "Stopped: not enough unseen looks left for another try (1 left; a try needs 3)"


@pytest.mark.parametrize("looks, cap, need, words", [
    (4, 4, "a try needs 1", USED_UP.format(noun="items")),
    (5, 4, "a try needs 1", USED_UP.format(noun="items")),  # (past it: still 0 left)
    (3, 4, "a try needs 3", "Not enough unseen looks left for another try (1 left; a try needs 3)"),
    (2, 8, "this A/B needs 2", "Not enough unseen looks left for another try (6 left; this A/B needs 2)")])
def test_the_words_say_used_up_only_when_no_look_is_left(looks, cap, need, words):
    assert loop_gates.unseen_words(looks, cap, need) == words


@pytest.mark.parametrize("looks, cap, r, tries", [
    (0, 4, 1, 3), (0, 4, 2, 1), (0, 4, 3, 0), (1, 4, 1, 2), (2, 4, 1, 1), (3, 4, 1, 0), (4, 4, 1, 0), (0, 12, 3, 3),
    (6, 4, 1, 0)])
def test_the_room_in_tries_is_what_is_left_after_the_setup_in_whole_tries(looks, cap, r, tries):
    assert loop_gates.unseen_tries(looks, cap, r) == tries


def test_a_restart_during_the_setups_unseen_scoring_at_a_tight_cap_counts_the_lost_look_and_stops():
    """FX1 fix round (E1): the setup's unseen scoring takes the pin's last look; the collector stops while it runs (the
    eval is lost, kill-on-close). The lost run still counts as a look (it may have scored), so its re-run has no room:
    the run stops with the fixed words, never past the cap."""
    sim = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 3})
    sim.tick()
    sim.end_eval(eval_file("train", 0.5))
    sim.end_eval(eval_file("dev", 0.5, runs=lr.K_RERUNS))
    sim.launch()  # the setup's unseen scoring started: look 4 of 4
    assert sim.runner.unseen_looks() == 4
    sim.runner = roundtrip(sim.runner)
    sim.out += sim.runner.restarted(set(), sim.now, sim.slots)  # nothing alive: the eval was lost
    sim.tick()
    assert sim.s["stop_reason"] == "unseen_used_up" and sim.runner.unseen_looks() == 4
    assert len([c for c in sim.of(lr.StartChild) if c.split == "holdout"]) == 1  # never run again
    texts = sim.feed()
    assert texts[-2:] == ["Running a check again: it was lost in a restart",
                          "Stopped: the unseen days have been scored as often as they safely can be. A fresh set of unseen days is needed to go on"]
    check_feed_words(texts)


def test_a_restart_during_a_picks_unseen_scoring_at_a_tight_cap_counts_the_lost_look_and_scores_no_card():
    sim = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 2})
    sim.setup()  # 3
    better_try(sim, 1)
    sim.launch()  # the pick's unseen scoring started: 4 of 4
    sim.runner = roundtrip(sim.runner)
    sim.out += sim.runner.restarted(set(), sim.now, sim.slots)
    sim.tick()
    assert sim.s["stop_reason"] == "unseen_used_up" and sim.runner.unseen_looks() == 4 and sim.card() is None
    assert sim.s["candidates"][-1]["status"] == "scored"  # kept its practice and check scores
    assert sim.feed()[-2] == "Version 6 not scored on unseen days: the unseen days have been scored as often as they safely can be. A fresh set of unseen days is needed to go on"


def test_looks_gone_between_the_try_and_its_pick_stop_the_run_before_the_unseen_scoring():
    """The guard at the unseen scoring itself (room checked at the try's start, gone by its pick: a record changed in
    between) still stops the run: no look past the cap, and the pick keeps its practice and check scores."""
    sim = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 2})
    sim.setup()  # 3 looks: one left at the try's start
    sim.s["run"]["prior_looks"]["holdout"] = 3  # (the count moved meanwhile)
    better_try(sim, 1)
    assert sim.card() is None and not sim.of(lr.RecordCard)
    assert sim.s["phase"] == "stopped" and sim.s["stop_reason"] == "unseen_used_up"
    assert sim.runner.unseen_looks() == 4  # no look past the cap
    assert not [c for c in sim.of(lr.StartChild) if c.split == "holdout" and c.version == 6]
    cand = sim.s["candidates"][-1]
    assert cand["status"] == "scored" and sim.s["versions"]["6"]["scores"]["holdout"] is None
    texts = sim.feed()
    used = "the unseen days have been scored as often as they safely can be. A fresh set of unseen days is needed to go on"
    assert f"Version 6 not scored on unseen days: {used}" in texts
    assert texts[-1] == f"Stopped: {used}"
    check_feed_words(texts)
    assert [e.fields["reason"] for e in sim.events("loop.stopped")] == ["unseen_used_up"]
    assert sim.s["iterations_log"][-1]["outcome"] == "skipped"  # neither a turn-down nor a card
    view = lr.view_model(sim.runner)
    assert view["status"] == "stopped" and view["stop_reason"] == "unseen_used_up"


def test_a_run_started_at_the_cap_never_scores_its_start_version_on_the_unseen_items():
    sim = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 4})
    sim.tick()
    sim.end_eval(eval_file("train", 0.5))
    sim.end_eval(eval_file("dev", 0.5, runs=lr.K_RERUNS))
    assert sim.s["phase"] == "stopped" and sim.s["stop_reason"] == "unseen_used_up"
    assert not [c for c in sim.of(lr.StartChild) if c.split == "holdout"] and sim.runner.unseen_looks() == 4


def test_with_repeats_a_setup_scoring_that_would_pass_the_cap_does_not_start():
    sim = Sim(repeats=3, prior_looks={"train": 0, "dev": 0, "holdout": 2})
    sim.tick()
    sim.end_eval(eval_file("train", 0.5))
    sim.end_eval(eval_file("dev", 0.5, runs=lr.K_RERUNS))  # 2 + 3 = 5 would pass 4
    assert sim.s["stop_reason"] == "unseen_used_up" and sim.runner.unseen_looks() == 2
    assert not [c for c in sim.of(lr.StartChild) if c.split == "holdout"]


def test_an_override_raises_the_cap_and_a_better_try_makes_its_card():
    sim = Sim(loop_json(look_limits={"warn": 3, "fresh_set": 6}), prior_looks={"train": 0, "dev": 0, "holdout": 4})
    sim.setup()  # 5
    better_try(sim, 1)
    sim.holdout(0.9)  # 6
    assert sim.card() is not None and sim.runner.unseen_cap() == 6


def test_a_restart_keeps_the_count_and_still_stops_at_the_cap():
    sim = Sim(prior_looks={"train": 0, "dev": 0, "holdout": 3})
    sim.setup()
    sim.runner = roundtrip(sim.runner)  # the collector restarts: the runner's record is all it has
    sim.out += sim.runner.restarted(set(), sim.now, sim.slots)
    assert sim.runner.unseen_looks() == 4
    sim.tick()
    assert sim.s["stop_reason"] == "unseen_used_up" and sim.card() is None


# (the red team's decoys against the cap: tests/test_d9_redteam.py)


# --- the wiring (the D5 fixture loop): the launch, the A/B and the served words -------------------------------------
def _harness(tmp_path):
    from d5_fixture import d5_harness
    h = d5_harness(tmp_path)
    run = h.start_loop(iterations=1)
    h.drive(run)
    h.decide(run)
    h.settle(run)
    with h.wiring._mu:  # 5.2 BR: these cases are the setup that scores afresh (reuse: test_loop_baseline_reuse_br.py)
        h.wiring.unseen_scores.clear()
    return h, run


def _refused(fn, *args) -> launcher.LaunchError:
    with pytest.raises(launcher.LaunchError) as caught:
        fn(*args)
    return caught.value


def _fill(h, run, upto: int) -> tuple[str, int]:
    meta = h.run(run).meta
    key = f"{h.repo_id}:{meta['pin_hash']}"
    cap = h.run(run).runner.unseen_cap()
    with h.wiring._mu:
        h.wiring.looks[key]["holdout"] = cap - upto
    return key, cap


def test_a_launch_at_the_cap_is_refused_before_hello_and_after_a_restart_too(tmp_path):
    from loop_wiring_harness import LH
    h, run = _harness(tmp_path)
    _key, cap = _fill(h, run, 0)
    err = _refused(h.wiring.prepare, h.body(iterations=1))
    assert err.status == 409 and err.error == "unseen used up"
    assert err.message == f"{USED_UP.format(noun='questions')}. Nothing was started."
    # the options say it as the repo's problem, in the same words, before any summary (fix round E3)
    (row,) = [r for r in h.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h.repo_id]
    assert row["problem"] == err.message
    _fill(h, run, 1)  # FX1 review 2: room for the setup's scoring only (R = 1): no try could ever make a card
    err = _refused(h.wiring.prepare, h.body(iterations=1))
    assert err.error == "unseen used up"
    assert err.message == ("Not enough unseen looks left for another try (1 left; a launch (its setup and one try) "
                           "needs 2). Nothing was started.")
    (row,) = [r for r in h.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h.repo_id]
    assert row["problem"] == err.message
    _fill(h, run, 2)
    (row,) = [r for r in h.wiring.options({"privacy": "semi"})["repos"] if r["id"] == h.repo_id]
    assert row["problem"] is None  # room for one launch: no problem
    _fill(h, run, 0)
    h.wiring._save(None)
    h.launcher.close()
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)  # the count is in the state file
    assert _refused(h2.wiring.prepare, h2.body(iterations=1)).error == "unseen used up"


def test_a_launch_with_room_for_setup_and_one_try_is_offered_and_looks_taken_before_hello_refuse_its_commit(tmp_path):
    h, run = _harness(tmp_path)
    key, cap = _fill(h, run, 2)
    prepared = h.wiring.prepare(h.body(iterations=1))  # the setup's run and one try's fit
    with h.wiring._mu:
        h.wiring.looks[key]["holdout"] = cap - 1  # (an A/B looked meanwhile)
    err = _refused(h.wiring.commit, {"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                                     "signature": h.sign(prepared["launch_id"], prepared["nonce"],
                                                         prepared["summary"])})
    assert err.error == "unseen used up" and len(h.wiring.runs) == 1  # nothing started


def test_the_summary_and_the_pin_answer_say_the_room_in_tries_before_hello(tmp_path):
    """FX1 fix round (E3): what Hello approves names the looks taken and the room left in tries at the run's R."""
    h, run = _harness(tmp_path)
    _key, cap = _fill(h, run, 3)  # cap - 3 taken: 3 left, the setup takes 1, room for 2 tries at R = 1
    lines = h.wiring.prepare(h.body(iterations=1))["summary"].split("\n")
    assert (f"Looks at the unseen questions: {cap - 3} of {cap} used under this grader; room for 2 tries at 1 run per version.") in lines
    assert not [x for x in lines if x.startswith("Looks at the unseen ") and "start again" in x]  # this pin has looks: no reset line
    pin = h.wiring.pin({"repo": h.repo_id, "privacy": "semi"})["unseen_room"]
    assert pin["looks"] == cap - 3 and pin["cap"] == cap and pin["tries"]["1"] == 2 and pin["tries"]["3"] == 0
    assert pin["lines"][0].startswith(f"Looks at the unseen questions: {cap - 3} of {cap} used")


def test_a_repin_that_starts_the_count_again_says_so_before_hello(tmp_path, monkeypatch):
    """FX1 fix round (S1): the count is keyed by the pin hash, so a re-pin that left the unseen items alone starts at 0;
    the summary says so, with the last pin's looks. (Shape only: the earlier run's pin is renamed in the state. 5.2 DF-A:
    the lineage record still proves those looks under the real pin, so its floor is set aside for this shape.)"""
    h, run = _harness(tmp_path)
    monkeypatch.setattr(h.wiring, "_record_looks", lambda repo_id, pin_hash: 0)
    key, cap = _fill(h, run, 0)
    old_hash = "e" * 64
    with h.wiring._mu:
        h.wiring.looks[f"{h.repo_id}:{old_hash}"] = {"train": 0, "dev": 0, "holdout": 3}
        h.wiring.looks[key] = {"train": 0, "dev": 0, "holdout": 0}
        h.run(run).meta["pin_hash"] = old_hash  # the earlier run was under another pin
    lines = h.wiring.prepare(h.body(iterations=1))["summary"].split("\n")
    assert "Looks at the unseen questions start again at 0 under this grader (3 used under the last one)." in lines
    assert f"Looks at the unseen questions: 0 of {cap} used under this grader; room for {cap - 1} tries at 1 run per version." in lines


def test_a_stopped_run_not_yet_folded_in_counts_its_looks_at_the_launch(tmp_path):
    """FX1 review 5: a run that stopped but has not reached its end yet (its looks not in the repo's record) still
    counts, at the summary and at the commit."""
    h, run = _harness(tmp_path)
    key, cap = _fill(h, run, 2)
    old = h.run(run)
    pin_hash = old.meta["pin_hash"]
    prepared = h.wiring.prepare(h.body(iterations=1))  # control: room for 2
    with old.lock:
        old.meta["run_ended"] = False  # (stopped, its end not handled yet)
        own = dict(old.runner.s["looks"].get(pin_hash) or {"train": 0, "dev": 0, "holdout": 0})
        own["holdout"] = 1
        old.runner.s["looks"][pin_hash] = own
    assert h.wiring._holdout_looks(h.repo_id, pin_hash) == cap - 1
    assert _refused(h.wiring.prepare, h.body(iterations=1)).error == "unseen used up"
    err = _refused(h.wiring.commit, {"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                                     "signature": h.sign(prepared["launch_id"], prepared["nonce"],
                                                         prepared["summary"])})
    assert err.error == "unseen used up" and len(h.wiring.runs) == 1


def test_a_commit_carries_the_looks_taken_since_the_summary_into_the_run(tmp_path):
    h, run = _harness(tmp_path)
    key, cap = _fill(h, run, 3)
    prepared = h.wiring.prepare(h.body(iterations=1))
    with h.wiring._mu:
        h.wiring.looks[key]["holdout"] = cap - 2
    done = h.wiring.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                            "signature": h.sign(prepared["launch_id"], prepared["nonce"], prepared["summary"])})
    assert h.run(done["run_id"]).runner.s["run"]["prior_looks"]["holdout"] == cap - 2


def test_an_ab_on_the_unseen_items_is_refused_when_its_two_scorings_would_pass_the_cap(tmp_path):
    from test_loop_d5_wiring import ab_prepare, vid_of
    h, run = _harness(tmp_path)
    v1, v2 = vid_of(h, run, 1), vid_of(h, run, 2)
    _fill(h, run, 1)
    err = _refused(ab_prepare, h, v1, v2, "holdout")
    assert err.error == "unseen used up"  # one look left: not "used up" (fix round E2)
    assert err.message == "Not enough unseen looks left for another try (1 left; this A/B needs 2). Nothing was started."
    assert ab_prepare(h, v1, v2, "dev")["purpose"] == "mc-ab-v1"  # the check items are no unseen look
    _fill(h, run, 2)
    assert ab_prepare(h, v1, v2, "holdout")["purpose"] == "mc-ab-v1"  # both fit: offered


def test_the_look_warning_says_used_up_with_the_fixed_line(tmp_path):
    h, run = _harness(tmp_path)
    spec = h.run(run).runner.spec
    pin_hash = h.run(run).meta["pin_hash"]
    _fill(h, run, 1)
    view = h.wiring._hygiene(h.repo_id, pin_hash, spec)
    assert view["used_up"] is False and view["used_up_line"] is None and view["cap"] == view["fresh_at"]
    assert view["room"] == 1  # the looks left (a launch needs the setup's and one try's)
    _fill(h, run, 0)
    view = h.wiring._hygiene(h.repo_id, pin_hash, spec)
    assert view["used_up"] is True and view["used_up_line"] == USED_UP.format(noun="questions") and view["pin_looks"] == view["cap"]
    assert view["room"] == 0


def test_the_stop_reason_is_known_to_the_event_schema():
    from core.agents import schema
    assert set(lr.STOP_REASONS) == set(schema.LOOP_STOP_REASONS) and "unseen_used_up" in lr.STOP_REASONS
    assert W.loop_gates is loop_gates
