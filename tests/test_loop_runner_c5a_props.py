"""Stage 5.1 C5a: the runner's restart path (save, load, continue at every step; a lost child re-run once, then a
crash), the strict state loader, and a property test that random event sequences never break the invariants."""

from __future__ import annotations

import copy
import json
import math

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from core.agents import loop_runner as lr
from tests.loop_runner_fakes import (PIN, SPLIT_N, START, T0, Sim, check_feed_words, commit, eval_file, facts, loop_json, replay,
                                     roundtrip, tree)


# --- restart at every step re-derives the same state ------------------------------------------------------------------------
def scripted() -> Sim:
    """A run touching every kind of step: waiting, a refused launch, best of 2, a turn-down, a repeat, a crash, two
    cards (the second supersedes), an approval, and the stop after N tries."""
    sim = Sim(best_of=2, iterations=3)
    sim.free = False
    sim.tick()
    sim.free = True
    sim.tick(1)
    sim.send(lr.ChildRefused(sim.work["key"]))
    sim.tick(1)
    sim.setup()
    sim.candidate(1, grader_hash="d" * 64)  # 6 turned down
    sim.candidate(2)  # 7
    sim.holdout()  # card 1 for 7
    sim.end_proposer(3)
    sim.gates(tree(2))  # a repeat of 7: skipped
    sim.candidate(4, dev=0.7)  # 8 builds on 7
    sim.holdout(0.8)  # card 2 supersedes card 1
    sim.send(lr.Decision("run1:card2", True))
    sim.end_proposer(None, ok=False)  # a crash
    sim.candidate(5, dev=0.1)  # 9, not better on check items
    assert sim.s["stop_reason"] == "iterations"
    return sim


def test_the_scripted_run_is_what_it_says():
    sim = scripted()
    assert [c["status"] for c in sim.s["cards"]] == ["superseded", "approved"]
    assert sim.s["active"] == 8
    assert [e["outcome"] for e in sim.s["iterations_log"]] == ["card", "card", "turned_down"]
    check_feed_words(sim.feed())


def test_a_restart_at_every_step_re_derives_the_same_state():
    straight = scripted()
    final = straight.runner.record()
    inputs = straight.inputs
    alive = {f"L{i}" for i in range(1, straight.launches + 1)}
    for k in range(len(inputs) + 1):
        runner = lr.LoopRunner.new(run_spec_of(straight))
        replay(runner, inputs[:k])
        before = runner.record()
        runner = roundtrip(runner)
        assert runner.record() == before
        last = inputs[k - 1] if k else ("tick", T0, True)
        resent = runner.restarted(alive, last[1], lambda role, free=last[2]: free)
        assert core(runner.record()) == before, f"restart changed the state at step {k}"
        assert all(isinstance(c, (lr.StartChild, lr.RunPreGates)) for c in resent)
        replay(runner, inputs[k:])
        assert core(runner.record()) == final, f"diverged after a restart at step {k}"


def core(record: dict) -> dict:
    """The record less the zero entries a same-key re-send leaves (they hold and charge nothing; a second end under
    that key still counts its cost, review M3 c)."""
    out = copy.deepcopy(record)
    out["killed"] = [k for k in out["killed"] if k["estimate"] or k["charged"]]
    return out


def run_spec_of(sim: Sim) -> dict:
    return copy.deepcopy(sim.runner.s["run"])


def lost_run(**over) -> Sim:
    sim = Sim(**over)
    sim.setup()
    sim.end_proposer(1)
    sim.gates(tree(1))
    sim.launch()  # its practice scoring
    return sim


def restart(sim: Sim, alive=()) -> list:
    sim.runner = roundtrip(sim.runner)
    out = sim.runner.restarted(set(alive), sim.now, sim.slots)
    sim.out += out
    return out


def test_a_lost_eval_is_run_again_once_with_a_new_key_and_counts_a_second_look():
    sim = lost_run()
    first = sim.work["key"]
    looks = sim.s["looks"][PIN]["train"]
    out = restart(sim)
    again = [c for c in out if isinstance(c, lr.StartChild)]
    assert len(again) == 1 and again[0].key != first and again[0].key.endswith("i1.c1.practice")
    assert sim.work["lost"] == 1 and "Running a check again: it was lost in a restart" in sim.feed()
    sim.launch()
    assert sim.s["looks"][PIN]["train"] == looks + 1
    restart(sim)  # lost again: a crash
    assert sim.s["candidates"][0]["status"] == "crashed" or sim.s["iterations_log"][-1]["outcome"] == "crash"
    assert "Version 6 crashed: the grader was lost in a restart twice" in sim.feed()
    assert sim.s["crashes"] == 1


def test_a_lost_proposer_is_run_again_once_then_a_crash():
    sim = Sim()
    sim.setup()
    sim.launch()
    restart(sim)
    assert "Running a proposal again: it was lost in a restart" in sim.feed()
    sim.launch()
    restart(sim)
    assert "A proposal crashed: the writer was lost in a restart twice" in sim.feed()


def test_a_lost_setup_eval_twice_is_a_setup_crash_and_is_tried_again():
    sim = Sim()
    sim.tick()
    sim.launch()
    restart(sim)
    sim.launch()
    restart(sim)
    assert sim.s["crashes"] == 1 and sim.s["phase"] == "setup" and sim.work["lost"] == 0
    assert "Setting up crashed: the grader was lost in a restart twice" in sim.feed()


def test_a_live_child_is_adopted_and_nothing_changes():
    sim = lost_run()
    before = sim.runner.record()
    assert restart(sim, alive={sim.work["launch_id"]}) == []
    assert sim.runner.record() == before


def test_a_child_asked_for_but_never_confirmed_is_asked_for_again_with_the_same_key():
    sim = Sim()
    sim.setup()
    key = sim.work["key"]
    out = restart(sim)
    assert [c.key for c in out if isinstance(c, lr.StartChild)] == [key] and sim.work["lost"] == 0


def test_pre_gates_in_flight_are_asked_for_again():
    sim = Sim()
    sim.setup()
    sim.end_proposer(1)
    out = restart(sim)
    assert out == [lr.RunPreGates(sim.work["key"], commit(1), START["commit"])]


def test_a_restart_of_a_stopped_run_starts_nothing_and_keeps_a_live_killed_childs_hold():
    sim = Sim()
    sim.setup()
    sim.launch()
    launch = sim.work["launch_id"]
    sim.send(lr.StopRequested())
    before = sim.runner.record()
    assert restart(sim, alive={launch}) == [] and sim.runner.record() == before
    assert sim.runner.reserved() == pytest.approx(0.30)


def test_a_restart_releases_the_hold_of_a_killed_child_that_is_gone():
    sim = Sim()
    sim.setup()
    sim.launch()
    sim.send(lr.StopRequested())
    spent = sim.s["spent"]
    restart(sim)  # not alive: its end will never come, but it may have spent its estimate (review M2)
    assert sim.s["killed"] == [] and sim.runner.reserved() == 0
    assert sim.s["spent"] == pytest.approx(spent + 0.30)
    assert sim.s["costs"][-1]["sample"] is False and sim.runner.estimate("propose", 1) == pytest.approx(0.30)


def test_the_end_of_a_child_that_finished_while_the_app_was_down_counts_before_the_restart():
    sim = Sim()
    sim.setup()
    sim.launch()
    sim.send(lr.StopRequested())
    key = sim.work["key"] if sim.work else sim.s["killed"][0]["key"]
    spent = sim.s["spent"]
    sim.runner = roundtrip(sim.runner)
    sim.send(lr.ProposerEnded(key, True, commit(1), 0.25))  # C5b delivers it first
    restart(sim)
    assert sim.s["spent"] == pytest.approx(spent + 0.25)


def test_a_late_end_of_a_lost_launch_still_counts_its_cost_but_nothing_else():
    sim = lost_run()
    lost_key = sim.work["key"]
    before = sim.s["spent"]
    restart(sim)
    spent = sim.s["spent"]
    assert spent == pytest.approx(before + 0.01)  # its estimate is charged as spent (review M2)
    new_key = sim.work["key"]
    assert sim.runner.reserved() == 0  # a lost launch holds nothing back
    sim.send(lr.EvalEnded(lost_key, "ok", eval_file("train", 0.9, cost=0.04)))
    assert sim.s["spent"] == pytest.approx(spent + 0.03) and sim.work["key"] == new_key  # only above the charge
    assert sim.s["versions"]["6"]["scores"]["train"] is None  # the result itself is not used


def test_a_restart_past_the_time_limit_stops_the_run():
    """5.2 D8 (E-7): the limit is the time the loop ran, saved with the run: a run that had used it all stops at the
    restart (and kills its live child)."""
    sim = lost_run(loop_wall_s=600)
    sim.ran(600)
    out = restart(sim, alive={sim.work["launch_id"]})
    assert sim.s["stop_reason"] == "wall" and any(isinstance(c, lr.KillChild) for c in out)


def test_the_time_the_collector_was_down_does_not_count():
    """5.2 D8 (E-7): a long wall-clock gap across a restart (the collector down, the PC asleep) is not time the loop ran:
    the run goes on with the sum it had, and stops once this process has run it for the rest."""
    sim = lost_run(loop_wall_s=600)
    sim.ran(400)
    sim.now += 3 * 3600  # down for three hours
    restart(sim, alive={sim.work["launch_id"]})
    assert sim.s["phase"] == "iterating" and sim.s["elapsed_s"] == 400
    sim.tick(199)
    assert sim.s["phase"] == "iterating"
    sim.tick(1)
    assert sim.s["stop_reason"] == "wall" and sim.s["elapsed_s"] == 600


def test_a_rejection_drops_a_numbered_descendant_mid_scoring():
    sim = Sim()
    sim.setup()
    sim.candidate(1)
    sim.holdout()
    sim.end_proposer(2)
    sim.gates(tree(2))  # 7 builds on 6, now scoring on practice items
    sim.launch()
    sim.send(lr.Decision("run1:card1", False))
    assert sim.s["versions"]["7"]["status"] == "dropped" and sim.s["versions"]["6"]["status"] == "rejected"
    assert sim.s["parent"] == 5 and sim.s["iteration"] == 3


# --- the strict loader ------------------------------------------------------------------------------------------------------
def happy_record() -> dict:
    sim = Sim(best_of=2)
    sim.setup()
    sim.candidate(1)
    sim.candidate(2, dev=0.5)
    sim.holdout()
    sim.end_proposer(3)
    sim.gates(tree(3))
    return sim.runner.record()


def test_a_saved_record_is_json_and_loads_back_identically():
    record = happy_record()
    text = json.dumps(record, allow_nan=False)
    assert lr.LoopRunner.load(json.loads(text)).record() == record


def _set(path, value):
    def apply(rec):
        node = rec
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return apply


def _drop(path):
    def apply(rec):
        node = rec
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
    return apply


def _second_pending(rec):
    card = copy.deepcopy(rec["cards"][0])
    card["id"] = "run1:card9"
    rec["cards"].append(card)


def _dup_card(rec):
    rec["cards"].append(copy.deepcopy(rec["cards"][0]))
    rec["cards"][-1]["status"] = "superseded"


def _misfiled(rec):
    rec["versions"]["99"] = rec["versions"].pop("6")


BAD_RECORDS = [
    ("an unknown top key", _set(["extra"], 1)),
    ("a missing top key", _drop(["seen"])),
    ("an unknown format", _set(["format"], 2)),
    ("an unknown key in a version", _set(["versions", "5", "extra"], 1)),
    ("a missing key in the run", _drop(["run", "plateau"])),
    ("a bool as a count", _set(["iteration"], True)),
    ("NaN spent", _set(["spent"], math.nan)),
    ("a string as a number", _set(["spent"], "1")),
    ("an unknown phase", _set(["phase"], "paused")),
    ("a work key of the wrong shape", _set(["work", "key"], "x")),
    ("an unknown candidate status", _set(["candidates", 0, "status"], "lost")),
    ("two pending cards", _second_pending),
    ("two cards with one id", _dup_card),
    ("a card for an unknown version", _set(["cards", 0, "version"], 77)),
    ("an unknown active version", _set(["active"], 77)),
    ("an unknown parent version", _set(["parent"], 77)),
    ("a version filed under another number", _misfiled),
    ("a feed detail key of the wrong shape", lambda r: r["feed"][0]["details"].update({"Bad-Key": 1})),
    ("a feed detail that is not a plain value", lambda r: r["feed"][0]["details"].update({"x": [1]})),
    ("too many feed lines", lambda r: r["feed"].extend([r["feed"][0]] * lr.MAX_FEED)),
    ("an item key that is not a sha256", lambda r: r["versions"]["5"]["holdout_items"].update({"zz": 1.0})),
    ("a negative look count", _set(["looks", PIN, "holdout"], -1)),
    ("no look counts for the pin", lambda r: r["looks"].update({"d" * 64: r["looks"].pop(PIN)})),
    ("a stop reason while running", _set(["stop_reason"], "user")),
    ("stopped without a reason", _set(["phase"], "stopped")),
    ("work in a stopped run", lambda r: r.update(phase="stopped", stop_reason="user")),
    ("no noise while iterating", _set(["noise"], None)),
    ("more candidates than best_of", lambda r: r["candidates"].extend(copy.deepcopy(r["candidates"] * 2))),
    ("candidates out of order", _set(["candidates", 0, "index"], 2)),
    ("a version number in use", _set(["next_number"], 6)),
    ("a broken loop.json", _set(["run", "loop_json"], "{}")),
    ("a run spec out of range", _set(["run", "iterations"], 0)),
    ("an eval with no split", _set(["work", "split"], None)),
    ("work for an unknown candidate", _set(["work", "cand"], 3)),
    ("a negative spend", _set(["spent"], -1.0)),
    ("a cost with no run unit", lambda r: r["costs"][0].update(units=0)),
    ("a setup with no scores while iterating", _set(["versions", "5", "scores", "train"], None)),
    ("a work op without a role", _set(["work", "role"], None)),
    # (work=None isolates these from the "work out of step" check)
    ("a scored candidate with no number",
     lambda r: (r["candidates"][0].update(status="scored", number=None), r.update(work=None))),
    ("an unseen scoring not picked", lambda r: (r["candidates"][0].update(status="holdout"), r.update(work=None))),
    ("work out of step with its candidate", lambda r: r["candidates"][0].update(status="eval_dev")),
    ("a candidate past its proposal with no commit", lambda r: r["candidates"][0].update(commit=None)),
    ("a winner that is no candidate", _set(["winner"], 77)),
    ("work for a candidate outside a try", _set(["in_iteration"], False)),
    ("an active version with no unseen scores", _set(["versions", "5", "holdout_items"], None)),
    ("a killed child's launch id of the wrong shape",
     lambda r: r["killed"].append({"key": "w1.x", "kind": "propose", "units": 1, "estimate": 0.1, "iteration": 1,
                                   "launch_id": "bad id", "charged": 0.0})),
]


@pytest.mark.parametrize("name,mutate", BAD_RECORDS, ids=[b[0] for b in BAD_RECORDS])
def test_the_strict_loader_refuses_a_bad_record(name, mutate):
    record = happy_record()
    assert record["work"] is not None and record["work"]["role"] == "eval"
    mutate(record)
    with pytest.raises(lr.RunnerError):
        lr.LoopRunner.load(record)


@pytest.mark.parametrize("record", [None, [], "x", {"format": 1}, {}])
def test_the_strict_loader_refuses_what_is_not_a_record(record):
    with pytest.raises(lr.RunnerError):
        lr.LoopRunner.load(record)


def test_loading_copies_the_record():
    record = happy_record()
    runner = lr.LoopRunner.load(record)
    record["spent"] = 99.0
    assert runner.s["spent"] != 99.0
    out = runner.record()
    out["spent"] = 98.0
    assert runner.s["spent"] != 98.0


# --- the property test: random event sequences never break the invariants ---------------------------------------------------
SCORES = [0.3, 0.5, 0.6, 0.8, 0.9]
COSTS = [0.0, 0.01, 0.2, 0.9]
FAILS = [dict(grader_hash="d" * 64), dict(changed_paths=("loop.json",)), dict(numstat=((50, 0, "harness/x"),)),
         dict(line_counts={"a.md": (401, 1)}), dict(name_status=(("M", "harness/x"),)),
         dict(export_error=("grader", "The grader holds a link."), tree_hash=None),
         dict(export_error=("harness", "The harness holds a link."), tree_hash=None)]


class Invariants:
    def __init__(self, sim: Sim):
        self.sim = sim
        self.looks = dict(sim.s["looks"][PIN])
        self.costs_at_start = 0
        self.stopped = False
        self.holdout_versions: dict[int, set] = {}
        self.alerts = 0

    def check(self, out: list, event=None, restarted: bool = False, pending_before=None, active_before=None) -> None:
        s = self.sim.s
        run = s["run"]
        # one pending card at most
        assert sum(1 for c in s["cards"] if c["status"] == "pending") <= 1
        # looks only increase
        now = s["looks"][PIN]
        assert all(now[k] >= self.looks[k] for k in now)
        self.looks = dict(now)
        # the active version moves only on an approval of the pending card
        if s["active"] != active_before:
            assert isinstance(event, lr.Decision) and event.approved and pending_before is not None
            assert event.card_id == pending_before["id"] and s["active"] == pending_before["version"]
        assert s["versions"][str(s["active"])]["status"] in ("start", "approved")
        # every new child starts within the cap; spent stays within the cap plus the overruns since that start
        for c in out:
            if isinstance(c, lr.StartChild) and not restarted:
                assert not self.stopped, "a child started after the stop"
                assert s["spent"] + self.sim.runner.reserved() + s["work"]["estimate"] <= run["cost_cap_usd"] + 1e-9
                self.costs_at_start = len(s["costs"])
                if c.split == "holdout" and s["phase"] == "iterating":
                    version = s["versions"][str(c.version)]
                    assert c.version == s["winner"]
                    assert any(g["gate"] == "check_score" and g["passed"] for g in version["lines"])
                    self.holdout_versions.setdefault(s["iteration"], set()).add(c.version)
                    assert len(self.holdout_versions[s["iteration"]]) == 1
        overrun = sum(max(0.0, c["actual"] - c["estimate"]) for c in s["costs"][self.costs_at_start:])
        assert s["spent"] <= run["cost_cap_usd"] + overrun + 1e-9
        # a stop is final; one alert at most
        if self.stopped:
            assert s["phase"] == "stopped"
        self.stopped = s["phase"] == "stopped"
        self.alerts += sum(1 for c in out if isinstance(c, lr.RaiseAlert))
        assert self.alerts <= 1 and (self.alerts == 1) == (s["stop_reason"] == "crashes")
        assert s["iteration"] <= run["iterations"] and s["crashes"] <= lr.MAX_CRASHES
        assert s["turndowns"] <= run["plateau"]
        check_feed_words(c.text for c in out if isinstance(c, lr.Feed))
        # the record survives a save and a load unchanged
        assert roundtrip(self.sim.runner).record() == self.sim.runner.record()


def drive_one(sim: Sim, data) -> tuple[list, object, bool]:
    """One random step: mostly the natural next event for the current work, with random outcomes."""
    action = data.draw(st.sampled_from(["progress"] * 8 + ["tick", "slots", "stop", "decide", "stale", "restart",
                                                           "late"]))
    work = sim.work
    if action == "tick":
        return sim.tick(data.draw(st.sampled_from([0.0, 1.0, 60.0, 4000.0]))), None, False
    if action == "slots":
        sim.free = not sim.free
        return sim.tick(1), None, False
    if action == "stop":
        event = lr.StopRequested()
        return sim.send(event), event, False
    if action == "decide":
        ids = [c["id"] for c in sim.s["cards"]] + ["bogus"]
        event = lr.Decision(data.draw(st.sampled_from(ids)), data.draw(st.booleans()))
        return sim.send(event), event, False
    if action == "stale":
        event = data.draw(st.sampled_from([lr.ProposerEnded("w9999.stale", True, commit(1)),
                                           lr.EvalEnded("w9999.stale", "error"), lr.ChildStarted("w9999.x", "L0"),
                                           facts("w9999.gates", tree(1))]))
        before = sim.runner.record()
        out = sim.send(event)
        assert out == [] and sim.runner.record() == before
        return out, event, False
    if action == "late" and sim.s["killed"]:  # the end of a killed or lost child arrives late: only its cost counts
        entry = data.draw(st.sampled_from(sim.s["killed"]))
        cost = data.draw(st.sampled_from(COSTS))
        spent, held = sim.s["spent"], sim.runner.reserved()
        event = (lr.ProposerEnded(entry["key"], True, commit(1), cost) if entry["kind"] == "propose"
                 else lr.EvalEnded(entry["key"], "error", cost_usd=cost))
        # two entries can share a key (a same-key re-send, then a kill): the one holding the most back is released
        entry = max((k for k in sim.s["killed"] if k["key"] == entry["key"]), key=lambda k: k["estimate"])
        out = sim.send(event)
        assert sim.s["spent"] == pytest.approx(spent + max(0.0, cost - entry["charged"]))
        assert sim.runner.reserved() == pytest.approx(held - entry["estimate"])
        return out, event, False
    if action == "restart":
        alive = set()
        if work is not None and work.get("launch_id") and data.draw(st.booleans()):
            alive.add(work["launch_id"])
        sim.runner = roundtrip(sim.runner)
        out = sim.runner.restarted(alive, sim.now, sim.slots)
        sim.out += out
        return out, None, True
    # progress
    if sim.s["phase"] == "stopped" or work is None:
        return sim.tick(1), None, False
    if not work["started"]:
        sim.free = True
        return sim.tick(1), None, False
    if work["op"] == "pregates":
        kind = data.draw(st.sampled_from(["pass", "pass", "fail", "repeat"]))
        th = data.draw(st.sampled_from([tree(i) for i in range(6)] + [START["tree_hash"]]))
        over = data.draw(st.sampled_from(FAILS)) if kind == "fail" else {}
        event = facts(work["key"], th, sim.rung, **over)
        return sim.send(event), event, False
    if work["launch_id"] is None:
        if data.draw(st.integers(0, 9)) == 0:
            event = lr.ChildRefused(work["key"])
        else:
            sim.launches += 1
            event = lr.ChildStarted(work["key"], f"L{sim.launches}")
        return sim.send(event), event, False
    cost = data.draw(st.sampled_from(COSTS))
    if work["role"] == "propose":
        ok = data.draw(st.integers(0, 5)) > 0
        event = lr.ProposerEnded(work["key"], ok, commit(data.draw(st.integers(0, 5))) if ok else None, cost)
        return sim.send(event), event, False
    outcome = data.draw(st.sampled_from(["ok"] * 6 + ["error", "no_file", "harness_refused"]))
    file = None
    if outcome == "ok":
        runs = work["units"]
        scores = [data.draw(st.sampled_from(SCORES)) for _ in range(runs)]
        checks = {"no_overlap": data.draw(st.integers(0, 7)) > 0}
        file = eval_file(work["split"], [[x] * SPLIT_N[work["split"]] for x in scores],
                         runs=runs, checks=checks, cost=cost)
    event = lr.EvalEnded(work["key"], outcome, file, cost_usd=cost, message="The harness holds a link.")
    return sim.send(event), event, False


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large])
@given(st.data())
@pytest.mark.machine_dependent("needs more than the 30 s per-test limit on a slower or busier machine (the timeout then ends the whole worker)")
def test_random_event_sequences_never_break_the_invariants(data):
    sim = Sim(loop_json(rung=data.draw(st.sampled_from(["5A", "5B"])),
                        direction=data.draw(st.sampled_from(["max", "min"]))),
              best_of=data.draw(st.integers(1, 3)), iterations=data.draw(st.integers(1, 6)),
              plateau=data.draw(st.integers(1, 4)), cost_cap_usd=data.draw(st.sampled_from([0.5, 1.0, 3.0, 8.0])),
              loop_wall_s=3600)
    inv = Invariants(sim)
    inv.check(sim.tick(), active_before=sim.s["active"])
    for _ in range(data.draw(st.integers(5, 120))):
        pending_before = copy.deepcopy(sim.runner.pending_card())
        active_before = sim.s["active"]
        out, event, restarted = drive_one(sim, data)
        inv.check(out, event, restarted, pending_before, active_before)
    view = lr.view_model(sim.runner)
    json.dumps(view, allow_nan=False)
    check_feed_words(e["text"] for e in view["feed"])


# --- second review fix round: range checks (M1), labels (L2), numbers (L3) ---------------------------------------------------
def _killed(**over):
    entry = {"key": "w1.x", "kind": "propose", "units": 1, "estimate": 0.1, "iteration": 1, "launch_id": "L1",
             "charged": 0.0}
    entry.update(over)
    return lambda r: r["killed"].append(entry)


def _stopped_at(delta):
    def apply(r):
        r.update(phase="stopped", stop_reason="user", work=None, in_iteration=False, candidates=[],
                 stopped_at=r["run"]["started_at"] + delta)
    return apply


def _failed_record(r):
    return next(g for v in r["versions"].values() for g in v["lines"] + ([v["gate"]] if v["gate"] else [])
                if not g["passed"])


RANGE_RECORDS = [
    ("a negative work estimate", _set(["work", "estimate"], -0.01), "negative amount"),
    ("a negative killed estimate", _killed(estimate=-0.1), "negative amount"),
    ("a negative killed charge", _killed(charged=-0.1), "negative amount"),
    ("a negative cost", lambda r: r["costs"][0].update(actual=-0.01), "negative amount"),
    ("a negative cost estimate", lambda r: r["costs"][0].update(estimate=-0.01), "negative amount"),
    ("a negative card mark", _set(["cost_mark"], -0.01), "negative amount"),
    ("a card mark past what was spent", lambda r: r.update(cost_mark=r["spent"] + 0.01), "card mark"),
    ("a negative turn-down row", _set(["turndowns"], -1), "turn-down row"),
    ("a turn-down row past the plateau", lambda r: r.update(turndowns=r["run"]["plateau"] + 1), "turn-down row"),
    ("a negative crash row", _set(["crashes"], -1), "crash row"),
    ("three crashes in a running loop", _set(["crashes"], 3), "crash row"),
    ("a stop before the start", _stopped_at(-1.0), "stop before the start"),
    ("a look count past a million", _set(["looks", PIN, "holdout"], lr.MAX_LOOKS + 1), "look count"),
    ("an unknown gate name", lambda r: r["cards"][0]["gates"][0].update(gate="nope"), "unknown gate"),
    ("an unknown reason code", lambda r: _failed_record(r).update(code="whatever"), "unknown gate"),
    ("a failed gate coded as passed", lambda r: _failed_record(r).update(code="passed"), "unknown gate"),
    ("a passed gate with a failure code", lambda r: r["cards"][0]["gates"][0].update(code="repeat"), "unknown gate"),
    ("a card id of another run", _set(["cards", 0, "id"], "run2:card1"), "card id"),
    ("a card id with no number", _set(["cards", 0, "id"], "run1:card"), "card id"),
    ("a card replacing an odd id", _set(["cards", 0, "replaces"], "x"), "card replacing"),
    ("a repeat naming an unknown version", lambda r: r["seen"].update({"e" * 64: 77}), "unknown version"),
    ("a next number past 999,999", _set(["next_number"], lr.MAX_VERSION + 2), "999,999"),
    ("a prior look count past a million", _set(["run", "prior_looks", "dev"], lr.MAX_LOOKS + 1), "look count"),
]


@pytest.mark.parametrize("name,mutate,match", RANGE_RECORDS, ids=[b[0] for b in RANGE_RECORDS])
def test_the_strict_loader_refuses_values_out_of_range(name, mutate, match):
    record = happy_record()
    mutate(record)
    with pytest.raises(lr.RunnerError, match=match):
        lr.LoopRunner.load(record)


@pytest.mark.parametrize("mutate", [_stopped_at(0.0), _set(["crashes"], 2), _set(["cost_mark"], 0.0),
                                    lambda r: r.update(turndowns=r["run"]["plateau"]),
                                    lambda r: r.update(cost_mark=r["spent"]),
                                    _set(["next_number"], lr.MAX_VERSION + 1),
                                    _set(["looks", PIN, "holdout"], lr.MAX_LOOKS),
                                    _killed(estimate=0.0, charged=0.0)])
def test_the_strict_loader_accepts_values_at_the_edges(mutate):
    record = happy_record()
    mutate(record)
    assert lr.LoopRunner.load(record).record() == record


def test_three_crashes_load_only_in_a_run_stopped_by_crashes():
    sim = Sim()
    for _ in range(3):
        sim.tick()
        sim.end_eval(outcome="error")
    record = sim.runner.record()
    assert record["crashes"] == 3 and record["stop_reason"] == "crashes"
    assert lr.LoopRunner.load(record).record() == record


# --- lost children are charged (M2), never run twice (M3) --------------------------------------------------------------------
def test_a_lost_child_is_killed_by_its_old_key_and_launch_before_it_runs_again():
    sim = lost_run()
    old = (sim.work["key"], sim.work["launch_id"])
    out = restart(sim)
    kills = [i for i, c in enumerate(out) if isinstance(c, lr.KillChild)]
    starts = [i for i, c in enumerate(out) if isinstance(c, lr.StartChild)]
    assert [(out[i].key, out[i].launch_id) for i in kills] == [old]
    assert starts and kills[0] < starts[0] and out[starts[0]].key != old[0]


def test_a_child_lost_twice_is_killed_both_times_and_charged_both_times():
    sim = lost_run()
    first = (sim.work["key"], sim.work["launch_id"])
    spent = sim.s["spent"]
    restart(sim)
    sim.launch()
    second = (sim.work["key"], sim.work["launch_id"])
    out = restart(sim)
    assert [(c.key, c.launch_id) for c in out if isinstance(c, lr.KillChild)] == [second]
    assert first in [(c.key, c.launch_id) for c in sim.of(lr.KillChild)]
    assert sim.s["spent"] == pytest.approx(spent + 0.02) and sim.s["crashes"] == 1


def test_two_lost_proposals_cannot_push_the_run_past_its_cap():
    """Setup 0.03, proposals 0.30: a cap of 0.73 fits setup and two proposals, not three. Both proposals are lost
    (the second is the re-run), so a crash; their estimates are charged, so a third does not start and the late ends
    add only what they cost above the charge."""
    sim = Sim(cost_cap_usd=0.73)
    sim.setup()
    keys = []
    for _ in range(2):
        sim.launch()
        keys.append(sim.work["key"])
        restart(sim)
    assert sim.s["crashes"] == 1
    assert sim.s["stop_reason"] == "cost_cap" and sim.s["spent"] == pytest.approx(0.63)
    assert sim.s["spent"] + sim.runner.reserved() <= 0.73 + 1e-9
    for key in keys:
        sim.send(lr.ProposerEnded(key, True, commit(1), 0.30))
    assert sim.s["spent"] == pytest.approx(0.63)  # no double count
    sim.send(lr.ProposerEnded(keys[0], True, commit(1), 0.30))  # a third end under a used key: nothing
    assert sim.s["spent"] == pytest.approx(0.63)


def test_nothing_starts_after_a_load_until_restarted_has_run():
    sim = Sim()
    sim.setup()
    sim.launch()
    key = sim.work["key"]
    sim.runner = roundtrip(sim.runner)
    assert sim.tick() == []
    out = sim.send(lr.ProposerEnded(key, True, commit(1), 0.30))  # C5b replays an end that came while down
    assert not any(isinstance(c, (lr.StartChild, lr.RunPreGates)) for c in out)
    assert sim.s["spent"] == pytest.approx(0.33) and sim.s["candidates"][0]["status"] == "gating"
    out = sim.runner.restarted(set(), sim.now, sim.slots)
    assert out == [lr.RunPreGates(sim.work["key"], commit(1), START["commit"])]
    assert sim.tick() == []  # running normally again (nothing new to start: the pre-gates are out)


def test_a_second_end_after_a_same_key_resend_still_counts_its_cost():
    sim = Sim()
    sim.setup()
    key = sim.work["key"]
    out = restart(sim)  # asked for but never confirmed: asked for again under the same key
    assert [c.key for c in out if isinstance(c, lr.StartChild)] == [key]
    sim.launch()
    sim.send(lr.ProposerEnded(key, True, commit(1), 0.30))
    spent = sim.s["spent"]
    sim.send(lr.ProposerEnded(key, True, commit(2), 0.25))  # the first launch did run after all
    assert sim.s["spent"] == pytest.approx(spent + 0.25)
    assert sim.s["candidates"][0]["commit"] == commit(1)  # only its cost counts


def test_a_late_end_releases_the_hold_when_a_resent_key_was_then_killed():
    """Found by the property test: a same-key re-send leaves a zero entry, a stop then kills the work under the same
    key; the first late end releases the hold, and the zero entry stays for a second end."""
    sim = Sim()
    sim.tick()
    key = sim.work["key"]
    restart(sim)
    sim.send(lr.StopRequested())
    assert sim.runner.reserved() == pytest.approx(0.01)
    sim.send(lr.EvalEnded(key, "error", cost_usd=0.0))
    assert sim.runner.reserved() == 0
    sim.send(lr.EvalEnded(key, "error", cost_usd=0.02))
    assert sim.s["killed"] == [] and sim.s["spent"] == pytest.approx(0.02)


def test_a_tick_after_a_load_starts_nothing_until_restarted():
    sim = Sim()
    sim.free = False
    sim.tick()  # waiting for a slot: nothing started
    sim.runner = roundtrip(sim.runner)
    sim.free = True
    assert sim.tick() == []
    out = sim.runner.restarted(set(), sim.now, sim.slots)
    assert [type(c) for c in out if isinstance(c, lr.StartChild)] == [lr.StartChild]


def test_the_strict_loader_checks_a_versions_deciding_gate():
    record = happy_record()
    gated = [v for v in record["versions"].values() if v["gate"] is not None]
    assert gated
    gated[0]["gate"]["code"] = "whatever"
    with pytest.raises(lr.RunnerError, match="unknown gate"):
        lr.LoopRunner.load(record)


def test_a_late_end_under_its_charge_gives_nothing_back():
    sim = lost_run()
    lost_key = sim.work["key"]
    restart(sim)  # charged 0.01
    spent = sim.s["spent"]
    sim.send(lr.EvalEnded(lost_key, "error", cost_usd=0.004))
    assert sim.s["spent"] == pytest.approx(spent) and sim.s["killed"] == []
    assert all(c["actual"] >= 0 for c in sim.s["costs"])
