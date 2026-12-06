"""Stage 5.2 D8: the 5.1 leftovers in the collector's loop code (docs/briefs/s5-2-d8-collector-leftovers.md).

1. E-7: the loop's time limit is the time it ran (a monotonic clock, summed per process, saved), never the wall clock.
2. E-9: old candidate refs in a loop repo are pruned, never a protected one, a bounded number a pass.
3. A failed `git worktree add` leaves no branch behind (and touches nothing that was there before).
4. A child still "starting" at a restart is re-checked: never spawned -> asked again (not lost); spawned -> lost.
5. The stale-check and decision race: a new run on the repo can't start between a card's stale check and its decision.

Temp folders and temp git repositories only (the C5b harness); never the real store or a real loop repo.
"""

from __future__ import annotations

import copy
import json
import math
import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import children
from core.agents import launcher, lineage, loop_runner as lr, loop_wiring
from loop_runner_fakes import T0, Sim, eval_file, roundtrip, tree
from loop_wiring_harness import LH, add_rule, git, idle_proposer
from test_agents_b7 import CLI

pytestmark = pytest.mark.timeout(240)


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


class Died(BaseException):
    """The collector dies here (a BaseException: no `except Exception` in the wiring catches it)."""


def restart(h: LH) -> LH:
    h.launcher.close()
    return LH(h.tmp, jobs=h.jobs, clock=h.clock)


def proposer_spawns(h: LH) -> list[dict]:
    return [s for s in h.jobs.spawned if s["argv"][0] == str(CLI[0])]


def eval_spawns(h: LH) -> list[dict]:
    return [s for s in h.jobs.spawned if s["argv"][0] != str(CLI[0])]


def propose_cmd(run, key="w90.i1.c1.propose"):
    return lr.StartChild(key, "propose", None, run.meta["pin"], None, 1, 1,
                         {"number": 1, "commit": run.meta["pin"], "practice": 0.5, "check": 0.5, "artifact": None})


def tick_until_dead(h: LH, ticks: int = 200) -> None:
    with pytest.raises(Died):
        for _ in range(ticks):
            h.clock.advance(1)
            h.wiring.tick()


# =========================================================================================================================
# 1. E-7: the time limit counts the time the loop ran
# =========================================================================================================================
def test_a_wall_clock_jump_forward_does_not_reach_the_limit():
    sim = Sim(loop_wall_s=600)
    sim.setup()
    sim.launch()
    sim.now += 10 * 3600  # the clock is set ten hours on: no time ran
    sim.tick()
    sim.send(lr.ProposerEnded(sim.work["key"], True, "1" * 40, 0.3))
    assert sim.s["phase"] == "iterating" and sim.s["stop_reason"] is None and sim.s["elapsed_s"] == 0


def test_a_wall_clock_set_back_stops_on_time_and_the_record_still_loads():
    sim = Sim(loop_wall_s=600)
    sim.setup()
    sim.now -= 10 * 3600  # set back past the start
    sim.tick(600)  # ...while it ran for its 10 minutes
    assert sim.s["stop_reason"] == "wall"
    assert sim.s["stopped_at"] == sim.s["run"]["started_at"] == T0  # never "a stop before the start"
    assert roundtrip(sim.runner).s["stop_reason"] == "wall"


def test_the_limit_is_reached_exactly_at_the_sum():
    sim = Sim(loop_wall_s=600)
    sim.setup()
    for _ in range(599):
        sim.tick(1)
    assert sim.s["phase"] == "iterating" and sim.s["elapsed_s"] == 599
    sim.tick(1)
    assert sim.s["stop_reason"] == "wall" and sim.s["elapsed_s"] == 600


def test_the_sum_is_saved_and_a_stopped_run_adds_nothing():
    sim = Sim(loop_wall_s=600)
    sim.setup()
    sim.ran(250.5)
    again = roundtrip(sim.runner)
    assert again.s["elapsed_s"] == 250.5
    again.ran(400)
    out = again.restarted(set(), T0, lambda role: True)
    assert again.s["stop_reason"] == "wall" and any(isinstance(c, lr.Feed) for c in out)
    again.ran(100)
    assert again.s["elapsed_s"] == 650.5  # as it stopped


@pytest.mark.parametrize("bad", [-1.0, math.nan, math.inf, True, "5", None])
def test_a_bad_time_is_refused_and_changes_nothing(bad):
    sim = Sim()
    sim.ran(5)
    with pytest.raises(lr.RunnerError):
        sim.runner.ran(bad)
    assert sim.s["elapsed_s"] == 5


def _old_record(sim: Sim, **over) -> dict:
    record = copy.deepcopy(sim.runner.record())
    del record["elapsed_s"]  # saved before D8
    record.update(over)
    return record


def test_a_record_saved_before_d8_loads_with_the_span_it_had_reached():
    sim = Sim(loop_wall_s=3600)
    sim.setup()
    sim.now += 900
    sim.send(lr.StopRequested())
    loaded = lr.LoopRunner.load(_old_record(sim))
    assert loaded.s["elapsed_s"] == 900  # its stop minus its start

    sim2 = Sim(loop_wall_s=3600)
    sim2.setup()
    record = _old_record(sim2)
    record["feed"][-1]["at"] = T0 + 1200  # still running: its last feed line
    assert lr.LoopRunner.load(record).s["elapsed_s"] == 1200
    record["feed"][-1]["at"] = T0 + 99 * 3600  # never past its limit
    assert lr.LoopRunner.load(record).s["elapsed_s"] == 3600
    record["feed"][-1]["at"] = T0 - 50  # a clock set back: never below zero
    assert lr.LoopRunner.load(record).s["elapsed_s"] == 0
    record["feed"] = []
    assert lr.LoopRunner.load(record).s["elapsed_s"] == 0


def test_a_record_with_an_out_of_range_sum_is_refused():
    sim = Sim()
    record = sim.runner.record()
    for bad in (-1.0, 2e9, "1", None):
        record["elapsed_s"] = bad
        with pytest.raises(lr.RunnerError):
            lr.LoopRunner.load(record)


# --- the wiring: the monotonic clock per tick ------------------------------------------------------------------------
def _idle_run(h: LH, **over) -> tuple[str, "loop_wiring.LoopRun"]:
    run_id = h.start_loop(**over)
    h.drive(run_id, propose=idle_proposer, until=lambda: bool(proposer_spawns(h)))
    h.clock.advance(1)
    h.wiring.tick()  # (the mark is set)
    return run_id, h.run(run_id)


def ticks(h: LH, n: int, step: float = 1.0) -> None:
    for _ in range(n):
        h.clock.advance(step)
        h.wiring.tick()


def test_the_wiring_adds_the_monotonic_time_of_each_tick_and_ignores_a_wall_jump(tmp_path):
    h = LH(tmp_path)
    _run_id, run = _idle_run(h)
    before = run.runner.s["elapsed_s"]
    ticks(h, 5)
    assert run.runner.s["elapsed_s"] == before + 5
    h.clock.wall_offset += 10 * 3600  # the wall clock jumps (the monotonic clock never sees it)
    ticks(h, 2)
    assert run.runner.s["elapsed_s"] == before + 7 and not run.stopped()
    h.clock.wall_offset -= 20 * 3600  # and back past the start
    ticks(h, 1)
    assert run.runner.s["elapsed_s"] == before + 8 and not run.stopped()
    writer = next(c for c in run.children.values() if c["role"] == "propose")
    assert writer["status"] == "running" and not writer["killed"]  # nor did the writer's own limit fire


def test_a_gap_longer_than_the_tick_gap_counts_nothing(tmp_path):
    h = LH(tmp_path)
    _run_id, run = _idle_run(h)
    before = run.runner.s["elapsed_s"]
    ticks(h, 1, loop_wiring.ELAPSED_GAP_S)  # at the gap: still counted (a slow tick)
    assert run.runner.s["elapsed_s"] == before + loop_wiring.ELAPSED_GAP_S
    ticks(h, 1, loop_wiring.ELAPSED_GAP_S + 1)  # past it: the PC slept
    assert run.runner.s["elapsed_s"] == before + loop_wiring.ELAPSED_GAP_S
    assert h.wiring.counts["elapsed_gaps"] == 1
    ticks(h, 1)
    assert run.runner.s["elapsed_s"] == before + loop_wiring.ELAPSED_GAP_S + 1


def test_a_slow_tick_is_run_time_not_a_sleep(tmp_path, monkeypatch):
    """Review 2: a tick's own work (git, exports, spawns) longer than the gap still counts; only the wait after it can
    be a sleeping PC."""
    h = LH(tmp_path)
    _run_id, run = _idle_run(h)
    real_poll = h.wiring._poll

    def slow_poll(r):
        h.clock.advance(loop_wiring.ELAPSED_GAP_S + 80)  # this tick's own work takes 200 s
        return real_poll(r)
    monkeypatch.setattr(h.wiring, "_poll", slow_poll)
    before = run.runner.s["elapsed_s"]
    ticks(h, 1)
    monkeypatch.setattr(h.wiring, "_poll", real_poll)
    ticks(h, 1)  # counts the 200 s of work and the 1 s wait after it
    assert run.runner.s["elapsed_s"] == before + 1 + loop_wiring.ELAPSED_GAP_S + 80 + 1
    assert h.wiring.counts["elapsed_gaps"] == 0
    counted = run.runner.s["elapsed_s"]
    monkeypatch.setattr(h.wiring, "_poll", slow_poll)
    ticks(h, 1)  # (its 1 s wait counts; then 200 s of work)
    monkeypatch.setattr(h.wiring, "_poll", real_poll)
    h.clock.advance(loop_wiring.ELAPSED_GAP_S + 1)  # a sleep after that slow tick: its work counts, the wait not
    ticks(h, 1)
    assert run.runner.s["elapsed_s"] == counted + 1 + loop_wiring.ELAPSED_GAP_S + 80
    assert h.wiring.counts["elapsed_gaps"] == 1


def test_a_restart_keeps_the_sum_the_downtime_does_not_count_and_the_limit_still_stops(tmp_path):
    h = LH(tmp_path)
    run_id, run = _idle_run(h, iterations=5)  # (the writer re-adopted after 5 h passes its own limit: the loop goes on)
    limit = run.runner.s["run"]["loop_wall_s"]
    run.runner.s["elapsed_s"] = float(limit - 3)  # (as if it had run that long)
    h.wiring._save(run)
    h.clock.advance(5 * 3600)  # down for five hours
    h2 = restart(h)
    run2 = h2.run(run_id)
    assert run2.runner.s["elapsed_s"] == limit - 3 and not run2.stopped()
    ticks(h2, 1)  # the first tick of this collector only sets its mark
    assert run2.runner.s["elapsed_s"] == limit - 3 and not run2.stopped()
    ticks(h2, 2)
    assert not run2.stopped()
    ticks(h2, 1)
    assert run2.stopped() and run2.runner.s["stop_reason"] == "wall"


def test_the_launchers_own_busy_time_is_run_time_not_a_sleep(tmp_path, monkeypatch):
    """Fix round 3: a tick made long by the launcher's own work after this run's part (other runs, the stopped ones, a
    prune) is not a sleeping PC: only the wait between two whole ticks can be one."""
    h = LH(tmp_path)
    _run_id, run = _idle_run(h)
    real = h.wiring._prune_due_repos
    monkeypatch.setattr(h.wiring, "_prune_due_repos", lambda: (h.clock.advance(loop_wiring.ELAPSED_GAP_S + 80), real()))
    before = run.runner.s["elapsed_s"]
    ticks(h, 1)  # (its own part is done before the 200 s of other work)
    monkeypatch.setattr(h.wiring, "_prune_due_repos", real)
    ticks(h, 1)
    assert run.runner.s["elapsed_s"] == before + 1 + loop_wiring.ELAPSED_GAP_S + 80 + 1
    assert h.wiring.counts["elapsed_gaps"] == 0
    counted = run.runner.s["elapsed_s"]
    h.clock.advance(loop_wiring.ELAPSED_GAP_S + 1)  # a real gap between two ticks still counts nothing
    ticks(h, 1)
    assert run.runner.s["elapsed_s"] == counted and h.wiring.counts["elapsed_gaps"] == 1


def test_a_readopted_writer_takes_its_age_from_the_wall_clock_once_at_the_restart(tmp_path):
    """The stated limit, pinned: a writer re-adopted after a restart gets its age before the restart from the wall
    clock, read once at its first poll; from then on only the monotonic clock counts (a later wall jump kills nothing)."""
    h = LH(tmp_path)
    run_id, run = _idle_run(h, iterations=5)
    wall_s = h.launcher.settings().wall_s
    key, writer = next((k, c) for k, c in run.children.items() if c["role"] == "propose")
    writer["started_wall"] = h.wiring._now() - (wall_s - 5)  # five seconds left on its own limit
    h.wiring._save(run)
    h2 = restart(h)
    run2 = h2.run(run_id)
    assert run2.children[key]["status"] == "running"
    ticks(h2, 1)  # its age is read here: wall_s - 4
    assert not run2.children[key].get("killed")
    h2.clock.wall_offset += 10 * 3600  # a wall jump after that is never seen
    ticks(h2, 3)
    assert not run2.children[key].get("killed")
    ticks(h2, 1)
    assert run2.children[key].get("killed") == "limit"


# =========================================================================================================================
# 3. A failed `git worktree add` leaves no branch
# =========================================================================================================================
def _branch_of(run, key="w90.i1.c1.propose") -> str:
    return f"mc-loop/{loop_wiring.short(run.run_id)}/{loop_wiring.marker_key(key)}"


def _worktree_of(h: LH, run) -> Path:
    return h.tmp / "worktrees" / launcher.repo_dir_name(run.meta["repo_id"]) / \
        f"loop-{loop_wiring.short(run.run_id)}-{run.meta.get('seq', 0) + 1}"


def test_a_worktree_add_that_fails_after_making_its_branch_leaves_no_branch(tmp_path):
    h = LH(tmp_path)
    run = h.run(h.start_loop())
    dot_worktrees = h.loop / ".git" / "worktrees"
    if dot_worktrees.is_dir():
        os.rmdir(dot_worktrees)
    dot_worktrees.write_text("x")  # git makes the branch, then can't make .git/worktrees/<name>: a real failure
    branch, wt = _branch_of(run), _worktree_of(h, run)
    out = h.wiring._start_child(run, propose_cmd(run))
    assert out == [lr.ProposerEnded("w90.i1.c1.propose", False, None, 0.0)] and proposer_spawns(h) == []
    assert git(h.loop, "branch", "--list", branch) == ""  # the branch the add made is gone
    assert not os.path.lexists(wt)


def test_a_branch_that_was_there_before_the_failed_add_is_kept(tmp_path):
    h = LH(tmp_path)
    run = h.run(h.start_loop())
    branch = _branch_of(run)
    git(h.loop, "branch", branch, run.meta["pin"])  # the add fails because it is there; it names the same commit
    out = h.wiring._start_child(run, propose_cmd(run))
    assert out == [lr.ProposerEnded("w90.i1.c1.propose", False, None, 0.0)]
    assert git(h.loop, "rev-parse", f"refs/heads/{branch}") == run.meta["pin"]  # not ours: never deleted


def test_a_folder_that_was_there_before_the_failed_add_is_kept(tmp_path):
    h = LH(tmp_path)
    run = h.run(h.start_loop())
    wt = _worktree_of(h, run)
    h.launcher._ensure_worktrees(wt.parent)  # (the private worktrees folder, as the launcher makes it)
    wt.mkdir()
    (wt / "keep.txt").write_text("keep")
    out = h.wiring._start_child(run, propose_cmd(run))
    assert out == [lr.ProposerEnded("w90.i1.c1.propose", False, None, 0.0)]
    assert (wt / "keep.txt").read_text() == "keep"
    assert git(h.loop, "branch", "--list", _branch_of(run)) == ""


def test_a_failed_add_leaves_another_missing_worktrees_entry_alone(tmp_path):
    """Fix round 2: the clean-up touches only this add's own entry, never a repo-wide prune of missing worktrees."""
    h = LH(tmp_path)
    run = h.run(h.start_loop())
    other = tmp_path / "elsewhere" / "other-wt"
    git(h.loop, "worktree", "add", "--detach", str(other), run.meta["pin"])
    entries = {p.name for p in (h.loop / ".git" / "worktrees").iterdir()}
    assert entries
    shutil.rmtree(other)  # its folder is gone (a USB drive, say): its entry is git's to judge, not this clean-up's
    git(h.loop, "branch", _branch_of(run), run.meta["pin"])  # this add fails (its branch is there)
    out = h.wiring._start_child(run, propose_cmd(run))
    assert out == [lr.ProposerEnded("w90.i1.c1.propose", False, None, 0.0)]
    assert entries <= {p.name for p in (h.loop / ".git" / "worktrees").iterdir()}


# =========================================================================================================================
# 4. A child still "starting" at a restart
# =========================================================================================================================
def _costs_of(run, key: str) -> list[dict]:
    return [c for c in run.runner.s["costs"] if c["key"] == key]


def held(run) -> list[dict]:
    """The kept children that hold or charged money (a same-key re-send keeps a zero entry: it holds nothing)."""
    return [k for k in run.runner.s["killed"] if k["estimate"] or k["charged"]]


def _dies(*_a, **_kw):
    raise Died()


def _spawn_then_die(h: LH, proposers_only: bool):
    real = h.jobs.spawn

    def spawn(argv, **kw):
        spawned = real(argv, **kw)
        if not proposers_only or argv[0] == str(CLI[0]):
            raise Died()  # spawned, but "running" was never saved
        return spawned
    h.jobs.spawn = spawn
    return real


def _dead_at(h: LH, run_id: str) -> str:
    """Tick until the collector dies; the key of the child it was starting (saved "starting", write-ahead)."""
    tick_until_dead(h)
    key = h.run(run_id).runner.s["work"]["key"]
    assert h.run(run_id).children[key]["status"] == "starting"
    return key


def test_a_proposer_that_died_before_its_spawn_is_asked_again_not_lost(tmp_path, monkeypatch):
    h = LH(tmp_path)
    run_id = h.start_loop()
    monkeypatch.setattr(h.wiring, "_spawn_proposer", _dies)  # after the write-ahead save, before anything ran
    key = _dead_at(h, run_id)
    assert proposer_spawns(h) == []
    h2 = restart(h)
    run = h2.run(run_id)
    assert h2.wiring.counts["never_started"] == 1 and h2.wiring.counts["lost"] == 0
    assert run.children[key]["status"] == "running" and len(proposer_spawns(h2)) == 1  # the same key, once
    assert _costs_of(run, key) == [] and run.runner.s["crashes"] == 0 and held(run) == []


def test_a_proposer_spawned_just_before_the_crash_that_finished_meanwhile_is_used_not_run_again(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    real = _spawn_then_die(h, proposers_only=True)
    key = _dead_at(h, run_id)
    h.jobs.spawn = real
    assert len(proposer_spawns(h)) == 1
    h.launcher.close()
    add_rule("sub", "mul")(h, proposer_spawns(h)[0])  # it finishes while the collector is down
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)
    run = h2.run(run_id)
    assert h2.wiring.counts["never_started"] == 0 and h2.wiring.counts["replayed"] == 1
    assert run.children[key]["end"]["ok"] is True and run.children[key]["end"]["commit"]
    h2.drive(run_id)
    assert run.runner.pending_card() is not None and len(proposer_spawns(h2)) == 1  # never started twice
    assert [c["actual"] for c in _costs_of(run, key)] == [pytest.approx(0.05)]  # its own cost


def test_a_proposer_spawned_just_before_the_crash_still_running_is_ended_and_charged(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    real = _spawn_then_die(h, proposers_only=True)
    key = _dead_at(h, run_id)
    h.jobs.spawn = real
    launch_id = h.run(run_id).children[key]["launch_id"]
    h2 = restart(h)
    run = h2.run(run_id)
    assert launcher.job_name(launch_id) in h.jobs.terminated  # it can't be watched: its job is ended
    assert h2.wiring.counts["never_started"] == 0
    assert run.children[key]["status"] == "ended" and run.children[key]["end"]["ok"] is False
    costs = _costs_of(run, key)
    assert len(costs) == 1 and costs[0]["actual"] == pytest.approx(lr.PROPOSE_ESTIMATE_USD)  # unknown: the estimate
    assert run.runner.s["crashes"] == 1
    marker = loop_wiring.marker_key(key)
    assert sum(1 for s in proposer_spawns(h2) if s["env"].get(loop_wiring.MARKER_ENV, "").endswith(":" + marker)) == 1


def test_an_eval_that_died_before_its_spawn_is_asked_again_not_lost(tmp_path, monkeypatch):
    h = LH(tmp_path)
    run_id = h.start_loop()
    real_export = loop_wiring.loops.export_grader
    monkeypatch.setattr(loop_wiring.loops, "export_grader", _dies)  # before its stdout file: nothing ran
    key = _dead_at(h, run_id)
    monkeypatch.setattr(loop_wiring.loops, "export_grader", real_export)
    assert eval_spawns(h) == []
    h2 = restart(h)
    run = h2.run(run_id)
    assert h2.wiring.counts["never_started"] == 1 and h2.wiring.counts["lost"] == 0
    assert run.runner.s["work"]["key"] == key and run.runner.s["work"]["lost"] == 0  # asked again under its key
    assert _costs_of(run, key) == [] and held(run) == [] and len(eval_spawns(h2)) == 1


def test_an_eval_spawned_just_before_the_crash_is_lost_and_run_again_once(tmp_path):
    h = LH(tmp_path)
    run_id = h.start_loop()
    h.jobs.hold_evals = True  # (spawned, never run)
    real = _spawn_then_die(h, proposers_only=False)
    key = _dead_at(h, run_id)
    h.jobs.spawn, h.jobs.hold_evals = real, False
    h2 = restart(h)
    run = h2.run(run_id)
    assert h2.wiring.counts["lost"] == 1 and h2.wiring.counts["never_started"] == 0
    assert run.runner.s["work"]["key"] != key and run.runner.s["work"]["lost"] == 1  # run again, under a new key
    costs = _costs_of(run, key)  # the charge at the loss, then its kill's end (cost 0: nothing above the charge)
    assert sum(c["actual"] for c in costs) == pytest.approx(costs[0]["estimate"]) and costs[0]["estimate"] > 0


# =========================================================================================================================
# 5. The stale-check and decision race (fixed: the repo's lock)
# =========================================================================================================================
def _card_ready(h: LH) -> str:
    old = h.start_loop(iterations=3)
    h.drive(old)
    h.wiring.stop({"run_id": old})
    return old


def _commit_launch(h: LH, launch: dict) -> dict:
    return h.wiring.commit({"launch_id": launch["launch_id"], "nonce": launch["nonce"],
                            "signature": h.sign(launch["launch_id"], launch["nonce"], launch["summary"])})


def _decide(h: LH, p: dict) -> dict:
    return h.wiring.card_commit({"prepare_id": p["prepare_id"], "nonce": p["nonce"],
                                 "signature": h.card_sign(p["prepare_id"], p["nonce"], p["summary"])})


def test_a_launch_prepared_before_an_approval_is_refused_then_starts_when_prepared_again(tmp_path):
    """5.2 D3: an approval moves nothing, so a launch prepared before it still starts. A go-live moves the active
    version: a launch prepared before that is refused, then starts when prepared again (from the new active)."""
    h = LH(tmp_path)
    old = _card_ready(h)
    card = h.run(old).runner.pending_card()
    approved_commit = h.run(old).runner.s["versions"][str(card["version"])]["commit"]
    p = h.wiring.card_prepare({"run_id": old, "card_id": card["id"], "decision": "approve"})
    launch = h.wiring.prepare(h.body())  # its start was chosen with no active version
    assert _decide(h, p)["decision"] == "approve"
    first = _commit_launch(h, launch)["run_id"]  # the approval moved nothing: it starts
    h.settle(first)
    h.settle(old)
    launch = h.wiring.prepare(h.body())
    h.go_live()
    with pytest.raises(launcher.LaunchError) as late:
        _commit_launch(h, launch)
    assert late.value.status == 409 and late.value.message == loop_wiring.ACTIVE_CHANGED
    assert len(h.wiring.runs) == 2  # nothing started
    new = h.run(_commit_launch(h, h.wiring.prepare(h.body()))["run_id"])
    assert new.meta["mirror_expect"] == approved_commit


def test_a_new_run_started_after_its_summary_and_then_stopped_still_makes_an_older_card_stale(tmp_path, monkeypatch):
    """Review 4: the window between a new run's start and the marking of older cards (even if it is stopped at once)."""
    h = LH(tmp_path)
    old = _card_ready(h)
    card = h.run(old).runner.pending_card()
    p = h.wiring.card_prepare({"run_id": old, "card_id": card["id"], "decision": "approve"})
    monkeypatch.setattr(h.wiring, "_mark_stale", lambda run: None)  # (not reached yet)
    new = h.start_loop()
    h.wiring.stop({"run_id": new})
    with pytest.raises(launcher.LaunchError) as late:
        _decide(h, p)
    assert late.value.error == "stale" and late.value.message == loop_wiring.STALE_NEWER_RUN


def test_a_new_run_waits_for_a_decision_in_progress_and_is_then_refused(tmp_path):
    h = LH(tmp_path)
    old = _card_ready(h)
    card = h.run(old).runner.pending_card()
    p = h.wiring.card_prepare({"run_id": old, "card_id": card["id"], "decision": "approve"})
    launch = h.wiring.prepare(h.body())
    real_stale = h.wiring._stale_reason
    window: dict = {}

    def start_new_run():
        try:
            window["new"] = _commit_launch(h, launch)
        except launcher.LaunchError as exc:
            window["refused"] = exc

    def registered() -> bool:
        with h.wiring._mu:
            return any(r.run_id != old for r in h.wiring.runs.values())

    def stale_then_race(run, c):
        answer = real_stale(run, c)
        if run.run_id == old and "thread" not in window:  # the decision passed its check: a new run tries now
            window["thread"] = threading.Thread(target=start_new_run, daemon=True)
            window["thread"].start()
            for _ in range(100):  # (5 s: a run that could start in the window has started by then)
                if registered():
                    break
                window["thread"].join(0.05)
            window["started_in_window"] = registered()
        return answer
    h.wiring._stale_reason = stale_then_race
    done = h.wiring.card_commit({"prepare_id": p["prepare_id"], "nonce": p["nonce"],
                                 "signature": h.card_sign(p["prepare_id"], p["nonce"], p["summary"])})
    window["thread"].join(60)
    assert done["decision"] == "approve" and done["ref_mirror"] == "ok"
    assert window["started_in_window"] is False  # it waited for the decision to land
    # 5.2 D3: the approval moved no active version, so the waiting launch then starts (after the decision, never in
    # between: the card was decided before any newer run existed)
    assert "refused" not in window and window["new"]["ok"] is True
    assert len(h.wiring.runs) == 2


def test_a_run_that_started_first_makes_the_decision_stale(tmp_path):
    """The other order: the new run holds the repo's lock first, so the decision after it is refused (stale)."""
    h = LH(tmp_path)
    old = _card_ready(h)
    card = h.run(old).runner.pending_card()
    p = h.wiring.card_prepare({"run_id": old, "card_id": card["id"], "decision": "approve"})
    h.start_loop()
    with pytest.raises(launcher.LaunchError) as late:
        h.wiring.card_commit({"prepare_id": p["prepare_id"], "nonce": p["nonce"],
                              "signature": h.card_sign(p["prepare_id"], p["nonce"], p["summary"])})
    assert late.value.error == "stale"
    assert loop_wiring.ACTIVE_REF not in git(h.loop, "for-each-ref", "--format=%(refname)")


# =========================================================================================================================
# 2. E-9: the candidate ref prune
# =========================================================================================================================
C = [f"{i:040x}" for i in range(1, 20)]


def _ref(run8: str, n: int) -> str:
    return f"refs/heads/mc-loop/{run8}/w{n}-i1-c1-propose"


def test_candidate_refs_reads_only_candidate_refs():
    listing = "\n".join([
        f"{_ref('0123abcd', 5)} {C[0]} 100",
        f"refs/heads/mc-loop/active {C[1]} 200",
        f"refs/heads/mc-loop/0123abcd-0000-4000-8000-000000000000/start {C[2]} 300",
        f"refs/heads/mc-loop/" f"0123ABCD/w5-i1-c1-propose {C[3]} 400",  # another shape
        f"refs/heads/mc-loop/" f"0123abcd/w5-i1-c1-propose/x {C[4]} 500",
        f"{_ref('0123abcd', 6)} nothex 600",
        f"{_ref('0123abcd', 7)} {C[5]} notadate",
        "",
    ]).encode()
    assert loop_wiring.candidate_refs(listing) == [(100, _ref("0123abcd", 5), C[0]), (0, _ref("0123abcd", 7), C[5])]


def test_prune_plan_keeps_the_protected_and_the_newest_and_is_bounded():
    refs = [(i * 10, _ref("aaaaaaaa", i), C[i]) for i in range(1, 9)]  # dates 10 .. 80
    protected = {C[1], C[8]}  # the oldest and the newest
    old, kept, shielded = loop_wiring.prune_plan(refs, protected, keep=2, batch=10)
    assert [x[2] for x in old] == [C[2], C[3], C[4], C[5]]  # the oldest unprotected first; the 2 newest others stay
    assert kept == 2 and shielded == 2
    old, kept, _ = loop_wiring.prune_plan(refs, protected, keep=2, batch=3)
    assert [x[2] for x in old] == [C[2], C[3], C[4]] and kept == 3  # at most `batch`
    assert loop_wiring.prune_plan(refs, protected, keep=10, batch=10)[0] == []
    assert loop_wiring.prune_plan(refs, set(C), keep=0, batch=10)[0] == []  # every one protected
    same_day = [(5, _ref("aaaaaaaa", 1), C[1]), (5, _ref("aaaaaaaa", 2), C[2])]
    assert [x[1] for x in loop_wiring.prune_plan(same_day, set(), keep=1, batch=10)[0]] == [_ref("aaaaaaaa", 1)]


def _store(*entries, active=None) -> lineage.Store:
    store = lineage.Store()
    for i, (commit, state, was_active) in enumerate(entries):
        eid = f"{commit}:{'e' * 64}"
        store.entries[eid] = {"id": eid, "commit": commit, "state": state, "was_active": was_active}
    store.active = active
    return store


def test_lineage_protected_names_every_state_still_needed():
    store = _store((C[1], "active", True), (C[2], "approved", False), (C[3], "shadow", False),
                   (C[4], "candidate", False), (C[5], "retired", True), (C[6], "retired", False),
                   (C[7], "rejected", False), (C[8], "rejected", None), active=f"{C[9]}:{'e' * 64}")
    store.entries[f"{C[9]}:{'e' * 64}"] = {"id": f"{C[9]}:{'e' * 64}", "commit": C[9], "state": "retired",
                                           "was_active": False}
    assert loop_wiring.lineage_protected(store) == {C[1], C[2], C[3], C[4], C[5], C[9]}


def _old_refs(h: LH, n: int, start_date: int = 1_500_000_000) -> list[tuple[str, str]]:
    """n old candidate refs of a pruned run (not in the state), each at its own commit and commit date."""
    made = []
    for i in range(n):
        env = {**os.environ, "GIT_COMMITTER_DATE": f"{start_date + i * 60} +0000",
               "GIT_AUTHOR_DATE": f"{start_date + i * 60} +0000"}
        tree_oid = git(h.loop, "rev-parse", "HEAD^{tree}")
        oid = children.run(["git", "-C", str(h.loop), "-c", "user.name=t", "-c", "user.email=t@t", "commit-tree",
                              tree_oid, "-m", f"old {i}"], env=env, capture_output=True, text=True,
                             check=True).stdout.strip()
        name = _ref("feedf00d", 10 + i)
        git(h.loop, "update-ref", name, oid)
        made.append((name, oid))
    return made


def settle(h: LH, run_id: str) -> None:
    """Tick until the stopped run owes no child's end (a killed writer's end comes on a later tick)."""
    for _ in range(20):
        if not h.run(run_id).busy():
            return
        h.clock.advance(1)
        h.wiring.tick()
    raise AssertionError("the stopped run still owes an end")


def _candidate_names(h: LH) -> set[str]:
    out = git(h.loop, "for-each-ref", "--format=%(refname)", "refs/heads/mc-loop/")
    return {line for line in out.splitlines() if loop_wiring.CANDIDATE_REF_RX.fullmatch(line)}


def test_the_prune_keeps_every_protected_ref_and_removes_the_old_ones_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 2)
    monkeypatch.setattr(loop_wiring, "PRUNE_BATCH", 2)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=3)
    h.drive(run_id)  # a waiting card: its candidate's ref is protected
    run = h.run(run_id)
    card_commit = run.runner.s["versions"][str(run.runner.pending_card()["version"])]["commit"]
    assert h.wiring.prune_candidate_refs(h.repo_id) is None  # a live run on the repo: not now
    h.wiring.stop({"run_id": run_id})
    assert h.wiring.prune_candidate_refs(h.repo_id) is None  # stopped, but its killed writer still owes its end
    settle(h, run_id)
    git(h.loop, "update-ref", "refs/heads/other/keep", card_commit)  # not a candidate ref: never touched
    made = _old_refs(h, 6)
    before = _candidate_names(h)
    card_refs = {n for n in before if git(h.loop, "rev-parse", n) == card_commit}
    assert card_refs
    done = h.wiring.prune_candidate_refs(h.repo_id)
    after = _candidate_names(h)
    assert done == {"removed": 2, "kept": 4, "protected": len(card_refs)}
    assert before - after == {made[0][0], made[1][0]}  # the two oldest
    done = h.wiring.prune_candidate_refs(h.repo_id)
    assert done["removed"] == 2 and _candidate_names(h) == before - {m[0] for m in made[:4]}
    done = h.wiring.prune_candidate_refs(h.repo_id)
    assert done["removed"] == 0 and card_refs <= _candidate_names(h)  # the newest 2 others and the card's stay
    assert "refs/heads/other/keep" in git(h.loop, "for-each-ref", "--format=%(refname)")
    assert h.wiring.counts["refs_pruned"] == 4


def test_the_prune_keeps_the_active_versions_ref_after_an_approval(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 0)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=3)
    h.drive(run_id)
    h.wiring.stop({"run_id": run_id})
    settle(h, run_id)
    h.decide(run_id)  # approved: now active (no card waits)
    run = h.run(run_id)
    active_commit = run.runner.s["versions"][str(run.runner.s["active"])]["commit"]
    _old_refs(h, 2)
    h.wiring.prune_candidate_refs(h.repo_id)
    left = _candidate_names(h)
    assert {git(h.loop, "rev-parse", n) for n in left} == {active_commit}


@pytest.mark.parametrize("source", ["lineage", "run_active", "active_ref"])
def test_each_protection_alone_keeps_its_ref(tmp_path, monkeypatch, source):
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 0)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    h.drive(run_id, until=lambda: h.run(run_id).stopped())
    made = _old_refs(h, 3)
    target = made[1][1]
    real_lineage = loop_wiring.lineage_protected
    monkeypatch.setattr(loop_wiring, "lineage_protected", lambda store: real_lineage(store) | (
        {target} if source == "lineage" else set()))
    if source == "run_active":
        run = h.run(run_id)
        run.runner.s["versions"][str(run.runner.s["active"])]["commit"] = target
    if source == "active_ref":
        git(h.loop, "update-ref", loop_wiring.ACTIVE_REF, target)
    h.wiring.prune_candidate_refs(h.repo_id)
    left = {git(h.loop, "rev-parse", n) for n in _candidate_names(h)}
    assert target in left and made[0][1] not in left and made[2][1] not in left


def test_a_waiting_cards_ref_is_kept_by_the_card_alone(tmp_path, monkeypatch):
    """The card's own protection, with the lineage's taken away (its candidate is also a lineage candidate)."""
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 0)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    h.drive(run_id, until=lambda: h.run(run_id).stopped())
    run = h.run(run_id)
    card_commit = run.runner.s["versions"][str(run.runner.pending_card()["version"])]["commit"]
    made = _old_refs(h, 2)
    monkeypatch.setattr(loop_wiring, "lineage_protected", lambda store: set())
    h.wiring.prune_candidate_refs(h.repo_id)
    left = {git(h.loop, "rev-parse", n) for n in _candidate_names(h)}
    assert card_commit in left and not {m[1] for m in made} & left


def test_the_prune_removes_nothing_when_the_history_is_incomplete_or_a_ref_moved(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 0)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    h.drive(run_id, until=lambda: h.run(run_id).stopped())
    made = _old_refs(h, 3)
    before = _candidate_names(h)
    h.wiring._lineage_incomplete.add(h.repo_id)
    assert h.wiring.prune_candidate_refs(h.repo_id) == {} and _candidate_names(h) == before
    h.wiring._lineage_incomplete.discard(h.repo_id)
    real = h.wiring.loop_git

    def moves_first(cwd, args, **kw):
        if "update-ref" in args and "--stdin" in args:
            git(h.loop, "update-ref", made[0][0], made[2][1])  # someone moved one meanwhile
        return real(cwd, args, **kw)
    h.wiring.loop_git = moves_first
    done = h.wiring.prune_candidate_refs(h.repo_id)
    assert done["removed"] == 0 and _candidate_names(h) == before  # all or none
    assert h.wiring.counts["prune_errors"] == 2


def test_the_prune_runs_at_the_tick_after_a_run_ends_and_once(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 0)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    _old_refs(h, 2)
    calls = []
    real = h.wiring.prune_candidate_refs
    monkeypatch.setattr(h.wiring, "prune_candidate_refs", lambda repo_id: calls.append(repo_id) or real(repo_id))
    h.drive(run_id, until=lambda: h.run(run_id).stopped())
    h.clock.advance(1)
    h.wiring.tick()
    h.wiring.tick()
    assert calls.count(h.repo_id) >= 1 and h.wiring.counts["refs_pruned"] == 2
    assert h.repo_id not in h.wiring._prune_due
    n = len(calls)
    h.wiring.tick()
    assert len(calls) == n  # done: not again until the next run ends or the collector starts


def test_the_prune_never_touches_a_repo_that_left_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 0)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    h.drive(run_id, until=lambda: h.run(run_id).stopped())
    _old_refs(h, 2)
    before = _candidate_names(h)
    assert h.wiring.prune_candidate_refs("h:" + "0" * 16) == {}
    assert _candidate_names(h) == before
    real = h.launcher.settings  # (review 5) a repo with runs that then left Settings
    monkeypatch.setattr(h.launcher, "settings", lambda: SimpleNamespace(
        max_runs=real().max_runs, repo=lambda repo_id: None))
    assert h.wiring.prune_candidate_refs(h.repo_id) == {} and _candidate_names(h) == before


def test_the_prune_keeps_a_branch_a_worktree_has_checked_out_and_fails_closed(tmp_path, monkeypatch):
    """Fix round 1: update-ref -d would delete a checked-out branch; the main worktree's counts too. An unreadable
    worktree list removes nothing."""
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 0)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    h.drive(run_id, until=lambda: h.run(run_id).stopped())
    made = _old_refs(h, 3)
    git(h.loop, "symbolic-ref", "HEAD", made[0][0])  # the main worktree has the oldest one checked out
    before = _candidate_names(h)
    real = h.wiring.loop_git

    def no_list(cwd, args, **kw):
        if "worktree" in args and "list" in args:
            return SimpleNamespace(code=128, out=b"", complete=True, refusal=None)
        return real(cwd, args, **kw)
    h.wiring.loop_git = no_list
    assert h.wiring.prune_candidate_refs(h.repo_id) == {} and _candidate_names(h) == before
    h.wiring.loop_git = real
    done = h.wiring.prune_candidate_refs(h.repo_id)
    left = _candidate_names(h)
    assert made[0][0] in left and made[1][0] not in left and made[2][0] not in left
    assert done["removed"] >= 2 and done["protected"] >= 1


def test_the_prune_removes_nothing_without_a_lineage_store_or_a_readable_active_ref(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 0)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    h.drive(run_id, until=lambda: h.run(run_id).stopped())
    _old_refs(h, 2)
    before = _candidate_names(h)
    real_store = h.wiring._lineage_store
    h.wiring._lineage_store = lambda repo_id: None  # refused, or not migrated
    assert h.wiring.prune_candidate_refs(h.repo_id) == {} and _candidate_names(h) == before
    h.wiring._lineage_store = real_store
    real = h.wiring.loop_git

    def unreadable_tip(cwd, args, **kw):
        if "rev-parse" in args and loop_wiring.ACTIVE_REF in args:
            return SimpleNamespace(code=128, out=b"", complete=True, refusal=None)
        return real(cwd, args, **kw)
    h.wiring.loop_git = unreadable_tip
    assert h.wiring.prune_candidate_refs(h.repo_id) == {} and _candidate_names(h) == before
    h.wiring.loop_git = real
    assert h.wiring.prune_candidate_refs(h.repo_id)["removed"] == 2  # once both can be read


def test_a_collector_start_queues_each_known_repo_once(tmp_path, monkeypatch):
    monkeypatch.setattr(loop_wiring, "KEEP_CANDIDATE_REFS", 0)
    h = LH(tmp_path)
    run_id = h.start_loop(iterations=1)
    h.drive(run_id, until=lambda: h.run(run_id).stopped())
    _old_refs(h, 2)  # made after its run's own prune
    h2 = restart(h)
    assert h2.wiring._prune_due == {h.repo_id}
    h2.wiring.tick()
    assert h2.wiring.counts["refs_pruned"] == 2 and h2.wiring._prune_due == set()


def test_a_branch_moved_after_a_failed_add_is_kept(tmp_path):
    """Item 3: the branch goes only while it names the commit it was made at (update-ref -d with the old value)."""
    h = LH(tmp_path)
    run = h.run(h.start_loop())
    branch = _branch_of(run)
    other = _old_refs(h, 1)[0][1]
    real = h.launcher.git

    def add_moves_then_fails(cwd, args, **kw):
        if "worktree" in args and "add" in args:
            git(h.loop, "branch", branch, other)  # there, at another commit, by the time the add gave up
            return launcher.GitResult(128)
        return real(cwd, args, **kw)
    h.launcher.git = add_moves_then_fails
    out = h.wiring._start_child(run, propose_cmd(run))
    assert out == [lr.ProposerEnded("w90.i1.c1.propose", False, None, 0.0)]
    assert git(h.loop, "rev-parse", f"refs/heads/{branch}") == other
