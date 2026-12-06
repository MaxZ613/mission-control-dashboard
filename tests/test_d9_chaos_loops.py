"""Stage 5.2 FX1: the chaos run's three loop cases (D9 CH, docs/briefs/s5-2-d9-chaos-report.md: D, F4 and J), copied from
the chaos worktree's tests/test_d9_chaos.py and fixed in core/agents/loop_wiring.py and loop_runner.py.

D. A disk-full failure of the loop's write-ahead save (contract 8) must not leave the child "starting" and the run in setup
   holding a launch slot until the collector restarts.
F4. A grader that hangs is ended at the child time limit; the loop page must say so, not that it "stopped with an error".
J. A loop run's run.ended that never reached the store is sent again at the next start (as a launch's records are).

Temp folders and fake jobs only (tests/loop_wiring_harness.py): no process, no model, no real collector.
"""

from __future__ import annotations

import errno
from pathlib import Path

import pytest

from core.agents import agents_settings, launcher, projections
from core.agents import loop_runner as lr
from loop_wiring_harness import LH

pytestmark = pytest.mark.timeout(400)


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


# --- D. a failed write-ahead save leaves the loop stuck --------------------------------------------------------------------
def test_a_disk_full_write_ahead_save_does_not_leave_the_loop_stuck_in_setup(tmp_path, monkeypatch):
    """The state file cannot be written for one tick (disk full) just as the loop's first eval is to start. Once there is
    room again the loop must go on to its card without a collector restart, and must not hold a launch slot meanwhile.
    Before FX1 the child stayed "starting", the runner waited for a start that was never sent again, the loop page said
    "setting up" for good and the slot stayed taken (a restart did recover it)."""
    h = LH(tmp_path)
    run_id = h.start_loop()
    real = agents_settings._write

    def full(path, data, **kw):
        if Path(path).name == launcher.STATE_FILE:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(path, data, **kw)
    monkeypatch.setattr(agents_settings, "_write", full)
    h.clock.advance(1)
    with pytest.raises(OSError):  # (the launcher's monitor thread logs this tick's error and goes on)
        h.wiring.tick()
    run = h.run(run_id)
    assert not [c for c in run.children.values() if c["status"] == "starting"], "the unsaved child is still starting"
    # FX1 fix round (E4): the wait says why, never "Waiting for a free run slot" (no slot was short)
    texts = [f["text"] for f in run.runner.s["feed"]]
    assert texts[-1] == lr.UNSAVED_WAIT and "Waiting for a free run slot" not in texts
    monkeypatch.setattr(agents_settings, "_write", real)  # room again
    try:
        h.drive(run_id, ticks=60)
    except AssertionError as error:  # only the harness's "did not get there" timeout; anything else is raised
        if "did not get there" not in str(error):
            raise
    stuck = {k: c["status"] for k, c in run.children.items() if c["status"] == "starting"}
    assert not stuck, f"a child left starting for good: {stuck}; the page says {h.wiring.detail({'run_id': run_id})['status']}"
    assert run.runner.pending_card() is not None, f"no card; stop reason {run.runner.s['stop_reason']}"


# --- F4. a hung grader: the right words ------------------------------------------------------------------------------------
def test_a_hung_grader_ended_at_the_time_limit_is_not_called_an_error(tmp_path):
    """The grader never ends (an eval left running). The child limit ends it, as it should; the loop page's line must say
    it ran past its time limit, not that it "stopped with an error" (which sends the user looking for a crash)."""
    h = LH(tmp_path)
    h.jobs.hold_evals = True  # spawned, never finished: a hung grader
    run_id = h.start_loop()
    h.wiring.tick()
    run = h.run(run_id)
    wall = h.launcher.settings().wall_s
    for _ in range(int(wall // 60) + 3):
        h.clock.advance(60)
        h.wiring.tick()
    assert any(c.get("killed") == "limit" for c in run.children.values())  # the limit did end it
    lines = [f["text"] for f in run.runner.s["feed"] if "crashed" in f["text"]]
    assert lines, "no line about the ended grader"
    assert all("stopped with an error" not in t for t in lines) and any("limit" in t or "time" in t for t in lines), lines


# --- J. a loop run's end that never reached the store ----------------------------------------------------------------------
def test_a_loop_run_end_that_never_reached_the_store_is_sent_again_at_the_next_start(tmp_path):
    """A loop run finishes; its run.ended goes to the writer as a fire-and-forget command, which fails (the store is full)
    or never runs (the collector stops with it queued). The state file already says it ended (run_ended). At the next
    start the launcher re-sends each launch record's events (INSERT OR IGNORE makes a resend harmless); a loop run's
    must be re-sent too, or the board row stays "working" for good."""
    h = LH(tmp_path)
    run_id = h.start_loop()
    run = h.run(run_id)
    h.drive(run_id)
    if not run.stopped():
        h.wiring.stop({"run_id": run_id})
    h.drive(run_id, until=lambda: run.stopped() and not run.busy())
    h.wiring.tick()
    assert run.meta.get("run_ended") is True  # the state file holds the end
    reached = [e for e in h.events if not (e["type"] == "run.ended" and e["run_id"] == run_id)]  # its append failed
    h.launcher.close()
    h2 = LH(h.tmp, jobs=h.jobs, clock=h.clock)  # the next start
    h2.wiring.tick()
    row = projections.StatusTracker().feed(reached + h2.events).snapshot().get(run_id)
    assert row is not None and row.status == "ended", f"the board shows the finished loop as {row and row.status}"
    resent = [e for e in h2.events if e["type"] == "run.ended" and e["run_id"] == run_id]
    assert len(resent) == 1, "the end is sent again exactly once"
