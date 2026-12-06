"""Stage 5.1 C9: a loop eval's `claude -p` calls are filed under the loop by process ancestry, not hooks.

A live check (2026-11-24) found the eval's work folder holding the A5 hook entries while the calls' rows stayed "No
project · Claude": the CLI runs no project hooks in those `-p --setting-sources project` calls. So the registry asks the
loop wiring, for each claude process it sees, whether a RUNNING eval child started it (directly or a few levels up),
matching pid AND creation time at every step so a reused pid never counts. Only the link comes from this, never the
status. These tests use a fake process table: {pid: (parent pid, creation time)}.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone

import agents_a2_fixtures as a2
import pytest

from core.agents import projections as pj, schema
from core.agents.adapters import claude_registry as reg
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store
from loop_wiring_harness import LH

SESSION = "00000000-0000-4000-8000-0000000000c9"
CHILD_RUN = schema.make_run_id("claude-code", SESSION)


class Table:
    """The fake process table: running processes as {pid: (parent pid, creation time)}; the eval children come from the
    harness's FakeJobs (their parent is the collector, pid 1)."""

    def __init__(self, jobs):
        self.jobs, self.rows = jobs, {}

    def add(self, pid, parent, created):
        self.rows[pid] = (parent, created)
        self.jobs.procs[pid] = {"created": created, "alive": True, "proc": None, "out": None}

    def parent_of(self, pid):
        if pid in self.rows:
            return self.rows[pid][0]
        return 1 if pid in self.jobs.procs else None


@pytest.fixture
def held(tmp_path):
    """A loop whose first eval is spawned and held running; (harness, run id, eval child, table)."""
    h = LH(tmp_path)
    h.jobs.hold_evals = True
    run_id = h.start_loop()
    h.wiring.tick()
    (child,) = [c for c in h.run(run_id).children.values() if c["role"] == "eval" and c["status"] == "running"]
    table = Table(h.jobs)
    h.jobs.parent_of = table.parent_of
    return h, run_id, child, table


def test_a_claude_process_the_eval_started_is_filed_under_its_loop(held):
    h, run_id, child, table = held
    table.add(900, child["pid"], child["created"] + 10)
    assert h.wiring.loop_of_process(900, child["created"] + 10) == run_id
    assert h.wiring.counts["processes_filed"] == 1


def test_a_grandchild_is_filed_too_up_to_the_ancestry_limit(held):
    h, run_id, child, table = held
    t = child["created"]
    table.add(901, child["pid"], t + 1)  # e.g. a pipeline slot's pytest
    table.add(902, 901, t + 2)  # the claude call it makes
    assert h.wiring.loop_of_process(902, t + 2) == run_id
    pid, born = child["pid"], t  # a chain longer than MAX_ANCESTRY: not followed to its end
    for n in range(1, 6):
        table.add(910 + n, pid, t + n)
        pid, born = 910 + n, t + n
    assert h.wiring.loop_of_process(915, t + 5) is None
    assert h.wiring.loop_of_process(910 + 4, t + 4) == run_id  # exactly MAX_ANCESTRY levels


def test_a_reused_parent_pid_never_counts(held):
    """The claude process's recorded parent pid is the eval's, but the eval was created AFTER it: that pid belongs to a
    new process now, so the claude process is not the eval's."""
    h, run_id, child, table = held
    table.add(903, child["pid"], child["created"] - 50)
    assert h.wiring.loop_of_process(903, child["created"] - 50) is None
    # the same in the middle of a chain: a reused pid between the claude process and the eval
    table.add(904, child["pid"], child["created"] + 100)
    table.add(905, 904, child["created"] + 20)  # its parent pid 904 was created after it: reused
    assert h.wiring.loop_of_process(905, child["created"] + 20) is None


def test_a_process_whose_parent_is_not_an_eval_files_nothing(held):
    h, run_id, child, table = held
    table.add(800, 1, 10)  # the user's own shell
    table.add(906, 800, 20)
    assert h.wiring.loop_of_process(906, 20) is None
    table.add(907, child["pid"], child["created"] + 1)
    child["role"] = "propose"  # a proposer child's processes are the launcher's (filed by its session id), not an eval's
    assert h.wiring.loop_of_process(907, child["created"] + 1) is None
    child["role"] = "eval"
    table.add(908, child["pid"], child["created"] + 10)
    assert h.wiring.loop_of_process(908, child["created"] + 10) == run_id
    assert h.wiring.loop_of_process(908, child["created"] + 11) is None  # its creation time must match exactly
    assert h.wiring.loop_of_process(908, "x") is None and h.wiring.loop_of_process(None, 1) is None


def test_once_the_eval_has_ended_its_pid_files_nothing(held):
    h, run_id, child, table = held
    table.add(909, child["pid"], child["created"] + 10)
    h.jobs.procs[child["pid"]]["alive"] = False  # the eval process is gone (its pid may be reused)
    assert h.wiring.loop_of_process(909, child["created"] + 10) is None
    h.jobs.procs[child["pid"]]["alive"] = True
    child["status"] = "ended"  # the wiring's record says it ended
    assert h.wiring.loop_of_process(909, child["created"] + 10) is None


def test_a_process_whose_pid_was_reused_since_the_registry_saw_it_files_nothing(held):
    """Review L3: the claude process asked about has exited and its pid now belongs to an eval descendant."""
    h, run_id, child, table = held
    table.add(930, child["pid"], child["created"] + 50)  # the new process holding pid 930
    assert h.wiring.loop_of_process(930, child["created"] + 5) is None  # the registry's file names the old one


def test_a_child_added_while_the_lookup_runs_never_raises(held):
    """Review M2: children are added under run.lock, not the wiring's lock."""
    h, run_id, child, table = held
    run = h.run(run_id)

    class Growing(dict):
        def values(self):
            self["late"] = dict(child, key="late")
            return super().values()

    run.children = Growing(run.children)
    table.add(931, child["pid"], child["created"] + 1)
    assert h.wiring.loop_of_process(931, child["created"] + 1) == run_id


def test_a_failing_process_lookup_never_raises(held):
    h, _run_id, child, _table = held

    def boom(_pid):
        raise OSError("access denied")

    h.jobs.parent_of = boom
    assert h.wiring.loop_of_process(900, child["created"] + 1) is None


def test_with_no_loop_running_nothing_is_looked_up(tmp_path):
    h = LH(tmp_path)
    asked = []
    h.jobs.parent_of = lambda pid: asked.append(pid)
    assert h.wiring.loop_of_process(900, 10) is None and asked == []


# --- the registry, end to end -----------------------------------------------------------------------------------------------
NOW = datetime(2026, 11, 24, 12, 30, tzinfo=timezone.utc)
LOOP = "29291b51-6698-4fab-af49-da6f5e01ed24"


def registry(tmp_path, alive, loop_of):
    ad = reg.ClaudeRegistryAdapter(tmp_path / "claude", Salt.fixed(), clock=lambda: NOW,
                                   liveness=a2.FakeLiveness(alive))
    ad.loop_of_process = loop_of
    return ad


def test_the_registry_files_a_loop_eval_process_and_keeps_its_own_status(tmp_path):
    a2.write_registry(tmp_path / "claude", 4242, SESSION, status="waiting", waiting="input needed")
    asked = []

    def loop_of(pid, created):
        asked.append((pid, created))
        return LOOP if (pid, created) == (4242, a2.FT0 + 4242) else None

    ad = registry(tmp_path, {4242: str(a2.FT0 + 4242)}, loop_of)
    with Store(":memory:", Salt.fixed()) as store:
        ingest_once(ad, store)
        ingest_once(ad, store)  # a second poll asks no more (a positive answer is kept)
        (started,) = [e for e in store.iter_events() if e["type"] == "run.started"]
        assert (started["parent_run_id"], started["root_run_id"], started["link"]) == (LOOP, LOOP, "loop")
        row = pj.StatusTracker().feed(list(store.iter_events())).snapshot(NOW)[CHILD_RUN]
    assert (row.parent_run_id, row.link) == (LOOP, "loop")
    assert row.status == "waiting_input"  # the registry's own status, as for any session
    assert asked == [(4242, a2.FT0 + 4242)] and ad.stats.loop_processes == 1


def test_the_registry_files_nothing_for_another_process_and_asks_once(tmp_path):
    """Review M1: run.started has the same id on every poll, so only the first is stored; the answer is asked once per
    process and kept (a later "yes" could never reach the stored event)."""
    a2.write_registry(tmp_path / "claude", 4243, SESSION)
    asked = []
    ad = registry(tmp_path, {4243: str(a2.FT0 + 4243)}, lambda pid, created: asked.append(pid))
    with Store(":memory:", Salt.fixed()) as store:
        ingest_once(ad, store)
        ad.forget_emitted()  # even a re-emit (after a wipe) asks no more
        ingest_once(ad, store)
        (started,) = [e for e in store.iter_events() if e["type"] == "run.started"]
    assert (started["parent_run_id"], started["link"]) == (None, None)
    assert asked == [4243] and ad.stats.loop_processes == 0


@pytest.mark.parametrize("answer", ["not-a-uuid", 7, CHILD_RUN])
def test_a_bad_answer_files_nothing(tmp_path, answer):
    a2.write_registry(tmp_path / "claude", 4244, SESSION)
    ad = registry(tmp_path, {4244: str(a2.FT0 + 4244)}, lambda pid, created: answer)
    with Store(":memory:", Salt.fixed()) as store:
        ingest_once(ad, store)
        (started,) = [e for e in store.iter_events() if e["type"] == "run.started"]
    assert started["parent_run_id"] is None


def test_the_collector_wires_the_loop_lookup_into_the_main_registry():
    from core.agents import collector

    class Main:
        owned_session = None
        loop_of_process = None

    class Loops:
        def loop_of_process(self, pid, created):
            return None

    class Launcher:
        loops = Loops()

        def session_of_process(self, pid, created, named):
            return None

    main = Main()
    launcher = Launcher()
    collector.wire_owned_sessions({"claude.registry": main}, launcher)
    assert main.loop_of_process == launcher.loops.loop_of_process


@pytest.mark.skipif(sys.platform != "win32", reason="the real process table is Windows only")
def test_the_real_parent_lookup_finds_this_process_parent():
    """Review L7: the ctypes path itself (NtQueryInformationProcess), on this test process."""
    from core.agents import launch_jobs
    jobs = launch_jobs.WindowsJobs()
    assert jobs.parent_of(os.getpid()) == os.getppid()
    assert jobs.created(os.getppid()) <= jobs.created(os.getpid())
    assert jobs.parent_of(2 ** 32 - 4) is None
