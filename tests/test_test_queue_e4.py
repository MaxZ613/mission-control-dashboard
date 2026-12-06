"""5.3 E4 item 3: test runs share the PC's cores (tools/test_queue.py, docs/briefs/s5-3-e4-test-speed.md).

The rules run in this process against a temp queue folder with a fixed budget; the soak at the end starts real processes
(through `children`) of mixed sizes and classes together and checks they end in priority order with no deadlock."""

import json
import os
import sys
import time

import children
import pytest
from helpers import ROOT, wait_until

sys.path.insert(0, str(ROOT / "tools"))
import test_queue as tq  # noqa: E402

TOOLS = ROOT / "tools"
pytestmark = pytest.mark.timeout(150)


@pytest.fixture
def qdir(tmp_path, monkeypatch):
    folder = tmp_path / "queue"
    folder.mkdir()
    monkeypatch.setenv(tq.ENV_DIR, str(folder))
    monkeypatch.delenv(tq.ENV_OFF, raising=False)
    monkeypatch.setenv(tq.ENV_SLOT, "0")
    return folder


@pytest.fixture
def sleepers():
    """Live processes to stand for runs (a holder must be a live process)."""
    made = []

    def make(n):
        for _ in range(n):
            made.append(children.spawn([sys.executable, "-c", "import time; time.sleep(120)"]))
        return [p.pid for p in made[-n:]]

    yield make
    for proc in made:
        children._kill_family(proc)


def take(qdir, pid, cores, cls="builder", light=False, budget=8, now=time.time):
    return tq.try_take(qdir, pid, f"run {pid}", cores, cls, light, budget, now)


def holders(qdir):
    return [h["pid"] for h in tq.read_state(qdir)["holders"]]


# --- cores up to the budget ---------------------------------------------------------------------------------------------

def test_runs_share_the_budget_and_the_one_past_it_waits(qdir, sleepers):
    a, b, c = sleepers(3)
    assert take(qdir, a, 4) is None and take(qdir, b, 4) is None  # 8 of 8
    blocker = take(qdir, c, 2)
    assert blocker is not None and blocker["pid"] == a  # the waiting line names the oldest holder
    assert [w["pid"] for w in tq.read_state(qdir)["waiters"]] == [c]
    tq.release_slot(qdir, b)
    assert take(qdir, c, 2) is None and holders(qdir) == [a, c]
    assert tq.read_state(qdir)["waiters"] == []


def test_a_run_asking_more_than_the_budget_gets_all_of_it_when_alone(qdir, sleepers):
    a, b, c = sleepers(3)
    assert take(qdir, a, 99) is None
    assert tq.read_state(qdir)["holders"][0]["cores"] == 8
    assert take(qdir, c, 1) is not None  # nothing left for a heavy run
    assert take(qdir, b, 1, light=True) is None  # fix round 1: a light run still fits in the 2 extra cores


def test_no_cores_named_is_the_whole_budget_as_the_old_one_slot(qdir, sleepers):
    a, b = sleepers(2)
    assert tq.try_take(qdir, a, "x", budget=8) is None
    assert tq.try_take(qdir, b, "y", 1, budget=8) is not None


def test_the_budget_is_the_variable_or_the_logical_cores():
    assert tq.core_budget({tq.ENV_CORES: "6"}) == 6
    for bad in ("0", "-2", "x", ""):
        assert tq.core_budget({tq.ENV_CORES: bad}) == (os.cpu_count() or 4)


@pytest.mark.parametrize("workers,cores", [(None, 1), (0, 1), ("no", 1), (1, 1), (2, 2), (6, 6), ("6", 6),
                                           ("auto", os.cpu_count() or 4), ("logical", os.cpu_count() or 4)])
def test_the_cores_a_pytest_run_asks_for(workers, cores):
    assert tq.cores_for_workers(workers) == cores


# --- the order ------------------------------------------------------------------------------------------------------------

def test_waiting_heavy_runs_go_by_class_then_by_when_they_began_to_wait(qdir, sleepers):
    full, builder, planner, stage_end = sleepers(4)
    clock = {"t": 1000.0}
    now = lambda: clock["t"]  # noqa: E731
    assert take(qdir, full, 8, now=now) is None
    for pid, cls in ((builder, "builder"), (planner, "planner"), (stage_end, "stage-end")):
        clock["t"] += 1
        assert take(qdir, pid, 4, cls, now=now) is not None
    tq.release_slot(qdir, full)
    clock["t"] += 1
    ahead = take(qdir, builder, 4, now=now)  # it fits, but two heavier classes wait before it
    assert ahead is not None and ahead["pid"] == stage_end
    assert take(qdir, planner, 4, "planner", now=now) is not None  # stage-end is still ahead of the planner
    assert take(qdir, stage_end, 4, "stage-end", now=now) is None
    assert take(qdir, planner, 4, "planner", now=now) is None
    assert holders(qdir) == [stage_end, planner]


def test_within_a_class_the_earlier_waiter_goes_first(qdir, sleepers):
    full, first, second = sleepers(3)
    clock = {"t": 50.0}
    now = lambda: clock["t"]  # noqa: E731
    take(qdir, full, 8, now=now)
    take(qdir, first, 6, now=now)
    clock["t"] += 1
    take(qdir, second, 6, now=now)
    tq.release_slot(qdir, full)
    assert take(qdir, second, 6, now=now) is not None
    assert take(qdir, first, 6, now=now) is None


def test_a_light_run_never_waits_behind_the_order_only_for_cores(qdir, sleepers):
    big, heavy, light = sleepers(3)
    take(qdir, big, 6)
    assert take(qdir, heavy, 4, "stage-end") is not None  # waits: 6 + 4 > 8
    assert take(qdir, light, 2, light=True) is None  # fits beside the holder, whatever waits
    tq.release_slot(qdir, light)
    take(qdir, light, 2, light=True)  # 8 of 8
    assert take(qdir, sleepers(1)[0], 2, light=True) is None  # fix round 1: 10 of 8, the 2 extra cores
    assert take(qdir, sleepers(1)[0], 1, light=True) is not None  # past budget + 2: a light run waits too


# --- fix round 1 (planner decision 2 b): light runs go up to the budget plus 2 ----------------------------------------------

def test_light_runs_go_two_cores_past_the_budget_and_no_further(qdir, sleepers):
    verify, one, two, three = sleepers(4)
    assert take(qdir, verify, None) is None  # a Node run naming no cores: the whole budget, as before
    assert take(qdir, one, 1, light=True) is None  # 9 of 8
    assert take(qdir, two, 1, light=True) is None  # 10 of 8
    blocker = take(qdir, three, 1, light=True)
    assert blocker is not None and blocker["pid"] == verify  # 11 would pass budget + 2: it waits, naming the holder
    assert tq.status_lines(qdir, {tq.ENV_CORES: "8"})[-1] == "10 of 8 cores in use (light runs may use 2 more)"
    tq.release_slot(qdir, one)
    assert take(qdir, three, 1, light=True) is None


def test_the_extra_cores_are_for_light_runs_only(qdir, sleepers):
    big, heavy, light = sleepers(3)
    assert take(qdir, big, 7) is None
    assert take(qdir, heavy, 2, "stage-end") is not None  # 9 of 8: a heavy run stops at the budget
    assert take(qdir, light, 2, light=True) is None  # the waiting stage-end run does not hold the light one back
    assert holders(qdir) == [big, light]
    tq.release_slot(qdir, big)
    assert take(qdir, heavy, 2, "stage-end") is None  # 2 + 2 of 8
    assert take(qdir, sleepers(1)[0], 6, "stage-end") is not None  # 10 of 8 for a heavy run: waits


def test_a_waiter_that_stopped_asking_or_died_holds_no_place(qdir, sleepers):
    full, early, late = sleepers(3)
    clock = {"t": 0.0}
    now = lambda: clock["t"]  # noqa: E731
    take(qdir, full, 8, now=now)
    take(qdir, early, 4, "stage-end", now=now)
    tq.release_slot(qdir, full)
    clock["t"] += tq.WAITER_STALE_S + 1  # the stage-end waiter has not polled since
    assert take(qdir, late, 4, now=now) is None


def test_a_dead_waiter_holds_no_place(qdir, sleepers):
    full, late = sleepers(2)
    gone = children.spawn([sys.executable, "-c", "import time; time.sleep(120)"])
    take(qdir, full, 8)
    take(qdir, gone.pid, 4, "stage-end")
    children._kill_family(gone)
    tq.release_slot(qdir, full)
    assert take(qdir, late, 4) is None


def test_an_interrupted_wait_leaves_the_waiters(qdir, sleepers):
    full = sleepers(1)[0]
    take(qdir, full, 8)

    def stop(_seconds):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        tq.acquire("w", owner_pid=os.getpid(), say=lambda line: None, sleep=stop, cores=2, cls="planner",
                   env={tq.ENV_DIR: str(qdir), tq.ENV_CORES: "8"})
    assert tq.read_state(qdir)["waiters"] == []


# --- the class -------------------------------------------------------------------------------------------------------------

def git(cwd, *args):
    done = children.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=str(cwd),
                        capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_the_class_is_the_variable_else_planner_in_the_main_checkout_and_builder_in_a_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "-q")
    (main / "f.txt").write_text("x")
    git(main, "add", "f.txt")
    git(main, "commit", "-q", "-m", "x")
    other = tmp_path / "wt"
    git(main, "worktree", "add", "-q", str(other), "-b", "side")
    assert tq.run_class(main, {}) == "planner"
    assert tq.run_class(other, {}) == "builder"
    assert tq.run_class(other, {tq.ENV_CLASS: "Stage-End"}) == "stage-end"
    assert tq.run_class(main, {tq.ENV_CLASS: "boss"}) == "planner"  # an unknown class is ignored
    plain = tmp_path / "plain"
    plain.mkdir()
    assert tq.run_class(plain, {}) == "builder"


# --- an older tool's record, inheritance, status --------------------------------------------------------------------------

def test_an_older_tools_single_holder_holds_all_but_two_cores(qdir, sleepers):
    old, heavy, light = sleepers(3)
    (qdir / tq.SLOT_FILE).write_text(json.dumps({"pid": old, "created": tq.process_created(old), "started": 1.0,
                                                 "label": "mutation_check"}))
    assert take(qdir, heavy, 3) is not None  # 6 + 3 > 8
    assert take(qdir, light, 2, light=True) is None  # 6 + 2
    # fix round 1: a second light run fits in the extra 2 (6 + 2 + 2 = 10); were the older holder counted as all 8
    # cores, it would wait (12 > 10)
    assert take(qdir, sleepers(1)[0], 2, light=True) is None
    assert tq.inherited({tq.ENV_DIR: str(qdir), tq.ENV_SLOT: str(old)}, qdir)  # its children still never wait


OLD_TOOL = "ea0ef73"  # the last commit before 5.3 E4: the queue every older checkout and copy still runs


OLD_TOOL_COPY = ROOT / "tests" / "fixtures" / f"old_test_queue_{OLD_TOOL}.py.txt"  # E4 fix 1: a planted-bug copy has no git


def test_the_kept_copy_of_the_older_tool_is_its_commit():
    if not (ROOT / ".git").exists():
        pytest.skip("no git history here (a planted-bug copy): the kept copy is checked in the checkout")
    assert OLD_TOOL_COPY.read_text(encoding="utf-8") == git(ROOT, "show", f"{OLD_TOOL}:tools/test_queue.py")


@pytest.fixture
def old_tq(tmp_path):
    """The real older tool, as a module of its own (the kept copy of its commit, checked against git above)."""
    import importlib.util

    path = tmp_path / "old_test_queue.py"
    path.write_text(OLD_TOOL_COPY.read_text(encoding="utf-8"), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("old_test_queue_e4", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_an_older_tool_waits_while_a_heavy_run_holds_cores_and_its_children_inherit(qdir, sleepers, old_tq):
    """Review 2: the new file keeps a top-level record for older readers: the oldest heavy holder, never a light one."""
    light, heavy, old = sleepers(3)
    assert take(qdir, light, 2, light=True) is None
    assert old_tq.read_slot(qdir).get("pid") is None  # only a light run: the older tool may start (it never saw them)
    assert take(qdir, heavy, 4) is None
    assert old_tq.try_take(qdir, old, "old mutation_check")["pid"] == heavy  # it waits, and its file is left alone
    assert holders(qdir) == [light, heavy]
    assert old_tq.inherited({old_tq.ENV_SLOT: str(heavy)}, qdir)
    tq.release_slot(qdir, heavy)
    assert old_tq.try_take(qdir, old, "old mutation_check") is None  # now it holds the old single record
    assert tq.read_state(qdir)["holders"][0]["legacy"] is True
    other = sleepers(1)[0]
    assert take(qdir, other, 2, light=True) is None  # a light run next to it: the older tool's record is mirrored
    assert old_tq.inherited({old_tq.ENV_SLOT: str(old)}, qdir) and old_tq.read_slot(qdir)["pid"] == old


def test_a_shared_file_that_stays_busy_is_retried_then_given_up(qdir, monkeypatch):
    """Review 9: a write the OS refuses (a reader has the file open) is tried again at the next poll, not a crash."""
    calls, slept = [], []
    real = tq.try_take

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        return real(*args, **kwargs)

    monkeypatch.setattr(tq, "try_take", flaky)
    env = {tq.ENV_DIR: str(qdir), tq.ENV_CORES: "8"}
    slot = tq.acquire("w", owner_pid=os.getpid(), say=lambda line: None, sleep=slept.append, cores=2, env=env)
    assert slot is not None and len(calls) == 3 and len(slept) == 2
    slot.release()
    monkeypatch.setattr(tq, "try_take", lambda *a, **k: (_ for _ in ()).throw(PermissionError("in use")))
    with pytest.raises(PermissionError):
        tq.acquire("w", owner_pid=os.getpid(), say=lambda line: None, sleep=lambda s: None, cores=2, env=env)
    assert tq.read_state(qdir)["waiters"] == []


def test_every_live_holder_passes_its_slot_down(qdir, sleepers):
    a, b = sleepers(2)
    take(qdir, a, 2)
    take(qdir, b, 2)
    for pid in (a, b):
        assert tq.inherited({tq.ENV_DIR: str(qdir), tq.ENV_SLOT: str(pid)}, qdir)
    tq.release_slot(qdir, a)
    assert not tq.inherited({tq.ENV_DIR: str(qdir), tq.ENV_SLOT: str(a)}, qdir)


def test_status_lists_holders_cores_and_waiters(qdir, sleepers):
    a, b, c = sleepers(3)
    take(qdir, a, 6, "stage-end")
    take(qdir, b, 4, "builder")
    take(qdir, c, 1, light=True)
    lines = tq.status_lines(qdir, {tq.ENV_CORES: "8"})
    assert lines[0] == f"held by pid {a} (run {a}): 6 of 8 cores, stage-end"
    assert lines[1] == f"held by pid {c} (run {c}): 1 of 8 cores, builder"
    assert lines[2] == f"waiting: pid {b} (run {b}): 4 cores, builder"
    assert lines[-1] == "7 of 8 cores in use"
    for pid in (a, b, c):
        tq.release_slot(qdir, pid)
    assert tq.status_lines(qdir) == ["free"]
    assert not (qdir / tq.SLOT_FILE).exists()  # an empty queue leaves no file


def test_the_command_line_takes_cores_and_a_class(qdir, sleepers):
    pid = sleepers(1)[0]
    env = {k: v for k, v in os.environ.items() if k not in (tq.ENV_OFF, tq.ENV_SLOT)}
    env.update({tq.ENV_DIR: str(qdir), tq.ENV_CORES: "8"})
    done = children.run([sys.executable, str(TOOLS / "test_queue.py"), "acquire", "--owner-pid", str(pid), "--cores", "3",
                         "--class", "stage-end", "--label", "playwright"], capture_output=True, text=True, timeout=120,
                        env=env)
    assert done.stdout.strip() == "taken", done.stderr
    held = tq.read_state(qdir)["holders"][0]
    assert (held["pid"], held["cores"], held["class"]) == (pid, 3, "stage-end")
    status = children.run([sys.executable, str(TOOLS / "test_queue.py"), "status"], capture_output=True, text=True,
                          timeout=120, env=env)
    assert f"held by pid {pid} (playwright): 3 of 8 cores, stage-end" in status.stdout


def test_a_light_pytest_run_asks_for_one_or_two_cores_outside_the_order(tmp_path, qdir, monkeypatch):
    from types import SimpleNamespace

    asked = []
    monkeypatch.setattr(tq, "acquire", lambda label, **kw: asked.append((label, kw["cores"], kw["light"])))
    for workers in (None, 2):
        config = SimpleNamespace(args=["tests/test_a.py"], rootpath=tmp_path, add_cleanup=lambda f: None,
                                 option=SimpleNamespace(keyword="", numprocesses=workers, collectonly=False),
                                 pluginmanager=SimpleNamespace(getplugin=lambda name: None))
        tq.pytest_configure(config)
    config.args, config.option.numprocesses = [], 6
    tq.pytest_configure(config)
    assert asked == [("pytest (light)", 1, True), ("pytest (light)", 2, True), ("pytest", 6, False)]


def test_a_waiter_keeps_its_place_while_it_polls(qdir, sleepers):
    full, first, second = sleepers(3)
    clock = {"t": 50.0}
    now = lambda: clock["t"]  # noqa: E731
    take(qdir, full, 8, now=now)
    take(qdir, first, 6, now=now)
    clock["t"] = 51.0
    take(qdir, second, 6, now=now)
    clock["t"] = 52.0
    take(qdir, first, 6, now=now)  # the earlier waiter polls again: it is still the earlier one
    tq.release_slot(qdir, full)
    assert take(qdir, second, 6, now=now)["pid"] == first


def test_a_holder_recorded_with_more_cores_than_the_budget_counts_as_the_budget(qdir, sleepers):
    pid = sleepers(1)[0]
    tq.write_state(qdir, {"holders": [{"pid": pid, "created": tq.process_created(pid), "label": "x", "cores": 99,
                                       "class": "builder", "started": 1.0}], "waiters": []})
    assert tq.status_lines(qdir, {tq.ENV_CORES: "8"})[0] == f"held by pid {pid} (x): 8 of 8 cores, builder"


# --- the soak: three runs of mixed sizes started together ------------------------------------------------------------------

RUN = r"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import test_queue
cores, hold, log = int(sys.argv[2]), float(sys.argv[3]), Path(sys.argv[4])
slot = test_queue.acquire(os.environ["MC_TEST_QUEUE_CLASS"], start=Path.cwd(), cores=cores, poll_s=0.05)
with open(log, "a") as f:
    f.write(f"got {os.environ['MC_TEST_QUEUE_CLASS']}\n")
time.sleep(hold)
with open(log, "a") as f:
    f.write(f"end {os.environ['MC_TEST_QUEUE_CLASS']}\n")
slot.release()
"""


@pytest.mark.timeout(300)
def test_soak_three_runs_of_mixed_sizes_end_in_priority_order_with_no_deadlock(tmp_path, qdir, sleepers):
    """Budget 4, all held at first. A builder (2 cores), a planner (4) and a stage-end run (3) start together and wait.
    Freed, the stage-end run goes first; the planner's 4 do not fit beside its 3, and the builder waits behind the
    planner; then the planner; then the builder. Every run ends."""
    script, log = tmp_path / "run.py", tmp_path / "order.log"
    script.write_text(RUN, encoding="utf-8")
    blocker = sleepers(1)[0]
    take(qdir, blocker, 4, budget=4)
    procs, errs = [], []
    try:
        for cls, cores in (("builder", 2), ("planner", 4), ("stage-end", 3)):
            env = {k: v for k, v in os.environ.items() if k not in (tq.ENV_OFF, tq.ENV_SLOT)}
            env.update({tq.ENV_DIR: str(qdir), tq.ENV_CORES: "4", tq.ENV_CLASS: cls})
            errs.append(open(tmp_path / f"{cls}.err", "w"))
            procs.append(children.spawn([sys.executable, str(script), str(TOOLS), str(cores), "1.0", str(log)],
                                        env=env, cwd=str(tmp_path), stderr=errs[-1]))
        assert wait_until(lambda: len(tq.read_state(qdir)["waiters"]) == 3, timeout=120)
        tq.release_slot(qdir, blocker)
        for proc in procs:
            assert proc.wait(timeout=200) == 0, (tmp_path / "builder.err").read_text()
    finally:
        for proc in procs:
            if proc.poll() is None:
                children._kill_family(proc)
        for err in errs:
            err.close()
    lines = log.read_text().split("\n")
    assert [x for x in lines if x] == ["got stage-end", "end stage-end", "got planner", "end planner", "got builder",
                                       "end builder"]
    assert tq.status_lines(qdir) == ["free"]
