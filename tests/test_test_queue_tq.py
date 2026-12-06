"""Stage 5.2 TQ: one heavy test run at a time (tools/test_queue.py, docs/briefs/s5-2-tq-mp-dev-speed.md).

Real processes (started through `children`, so none outlives this run) play the heavy runs; the waiting rules that need no
real time run in this process with fake clocks. The queue's own folder is a temp folder (MC_TEST_QUEUE_DIR) in every test
but the one that checks two worktrees share the git common dir's."""

import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import children
import psutil
import pytest
from helpers import ROOT, wait_until

sys.path.insert(0, str(ROOT / "tools"))
import test_queue as tq  # noqa: E402

TOOLS = ROOT / "tools"

pytestmark = pytest.mark.timeout(150)  # real child processes at below-normal priority can be starved for a while on a busy PC

# A stand-in heavy run: takes the slot (the way mutation_check and pytest do: through acquire, default environment),
# says GOT, then holds until the "release" file appears (or for ever when there is none), and says DONE.
HOLDER = r"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import test_queue
mode, release = sys.argv[2], Path(sys.argv[3])
slot = test_queue.acquire("fake", start=Path.cwd())
print("GOT", flush=True)
if mode == "child":  # a run started by this one: inherits the slot through the environment, must not wait
    import subprocess
    code = "import sys; sys.path.insert(0, sys.argv[1]); import test_queue; print('child-' + repr(test_queue.acquire('kid')))"
    out = subprocess.run([sys.executable, "-c", code, sys.argv[1]], capture_output=True, text=True, timeout=20).stdout
    print(out.strip(), flush=True)
while not release.exists():
    time.sleep(0.05)
if slot is not None:
    slot.release()
print("DONE", flush=True)
"""


@pytest.fixture
def qdir(tmp_path, monkeypatch):
    folder = tmp_path / "queue"
    monkeypatch.setenv(tq.ENV_DIR, str(folder))
    monkeypatch.delenv(tq.ENV_OFF, raising=False)
    monkeypatch.setenv(tq.ENV_SLOT, "0")  # removed again at the end of the test, whatever acquire() sets (no live pid 0)
    return folder


def child_env(folder, **extra):
    env = {k: v for k, v in os.environ.items() if k not in (tq.ENV_OFF, tq.ENV_SLOT)}
    env[tq.ENV_DIR] = str(folder)
    env.update(extra)
    return env


class Fake:
    """A started stand-in run with its stdout lines collected in a file (no pipe to fill, no reader thread)."""

    def __init__(self, tmp_path, folder, name, mode="hold", **extra):
        self.release_file = tmp_path / f"{name}.release"
        self.out_path = tmp_path / f"{name}.out"
        self.err_path = tmp_path / f"{name}.err"
        script = tmp_path / "holder.py"
        script.write_text(HOLDER, encoding="utf-8")
        self.out, self.err = open(self.out_path, "w"), open(self.err_path, "w")
        self.proc = children.spawn([sys.executable, str(script), str(TOOLS), mode, str(self.release_file)],
                                   stdout=self.out, stderr=self.err, env=child_env(folder, **extra), cwd=str(tmp_path))

    def lines(self):
        self.out.flush()
        return self.out_path.read_text().split()

    def stderr(self):
        return self.err_path.read_text()

    def got(self):
        return "GOT" in self.lines()

    def release(self):
        self.release_file.write_text("go")

    def kill(self):
        children._kill_family(self.proc)

    def close(self):
        if self.proc.poll() is None:
            self.kill()
        self.out.close()
        self.err.close()


@pytest.fixture
def fakes():
    made = []
    yield made
    for fake in made:
        fake.close()


def start(fakes, tmp_path, folder, name, mode="hold", **extra):
    fake = Fake(tmp_path, folder, name, mode, **extra)
    fakes.append(fake)
    return fake


# --- two heavy runs in parallel processes ----------------------------------------------------------------------------

def test_the_second_heavy_run_waits_then_runs(tmp_path, qdir, fakes):
    first = start(fakes, tmp_path, qdir, "a")
    wait_until(first.got, timeout=90)
    second = start(fakes, tmp_path, qdir, "b")
    wait_until(lambda: "waiting for another heavy test run" in second.stderr(), timeout=90)
    time.sleep(1.0)
    assert not second.got()  # still waiting: the first holds the slot
    assert "started " in second.stderr()
    first.release()
    wait_until(second.got, timeout=90)  # the slot went to the second as soon as the first ended
    assert first.proc.wait(timeout=90) == 0
    second.release()
    assert second.proc.wait(timeout=90) == 0


def test_the_waiting_line_names_the_holder_and_its_start_time(qdir):
    holder = os.getpid()
    tq.try_take(qdir, holder, "x")
    lines = []
    other = os.getppid()
    ticks = iter(range(100))
    freed = {"n": 0}

    def sleep(_seconds):
        freed["n"] += 1
        if freed["n"] == 3:
            tq.release_slot(qdir, holder)

    slot = tq.acquire("w", owner_pid=other, say=lines.append, poll_s=0.0, clock=lambda: next(ticks) * 10.0, sleep=sleep,
                      env={tq.ENV_DIR: str(qdir)})
    assert slot is not None
    import re

    assert re.fullmatch(rf"waiting for another heavy test run \(pid {holder}, started \d\d:\d\d\)", lines[0]), lines[0]
    tq.release_slot(qdir, other)


def test_a_line_every_minute_not_every_poll(qdir):
    holder = os.getpid()
    tq.try_take(qdir, holder, "x")
    lines, clock = [], {"t": 0.0}

    def sleep(seconds):
        clock["t"] += 20.0  # each poll is 20 fake seconds
        if clock["t"] >= 200.0:
            tq.release_slot(qdir, holder)

    slot = tq.acquire("w", owner_pid=os.getppid(), say=lines.append, poll_s=0.0, announce_every_s=60.0,
                      clock=lambda: clock["t"], sleep=sleep, env={tq.ENV_DIR: str(qdir)})
    assert slot is not None
    assert len(lines) == 4  # at 0, 60, 120 and 180 seconds
    tq.release_slot(qdir, os.getppid())


# --- the slot frees itself ---------------------------------------------------------------------------------------------

def test_a_killed_holder_frees_the_slot(tmp_path, qdir, fakes):
    first = start(fakes, tmp_path, qdir, "a")
    wait_until(first.got, timeout=90)
    second = start(fakes, tmp_path, qdir, "b")
    wait_until(lambda: "waiting" in second.stderr(), timeout=90)
    first.kill()  # no release, no finally: TerminateProcess
    wait_until(second.got, timeout=90)
    second.release()


def test_a_holder_whose_pid_now_belongs_to_a_younger_process_no_longer_holds_it(qdir):
    me = os.getpid()
    tq.try_take(qdir, me, "x")
    state = json.loads((qdir / tq.SLOT_FILE).read_text())  # 5.3 E4: {"holders": [...], "waiters": [...]}
    record = state["holders"][0]
    assert tq.holder_alive(record)
    record["created"] = record["created"] - 3600  # the pid is "reused": started an hour after the recorded holder
    assert not tq.holder_alive(record)
    (qdir / tq.SLOT_FILE).write_text(json.dumps(state))
    assert tq.try_take(qdir, os.getppid(), "y") is None  # taken at once
    tq.release_slot(qdir, os.getppid())


def test_a_missing_garbled_or_pidless_slot_file_is_a_free_slot(qdir):
    assert tq.try_take(qdir, os.getpid(), "x") is None  # none yet
    tq.release_slot(qdir, os.getpid())
    for text in ("not json", "[1, 2]", json.dumps({"pid": "x"}), json.dumps({"pid": -4}), json.dumps({"pid": 0}),  # (pid 0 is the System Idle process: always "alive")
                 json.dumps({})):
        (qdir / tq.SLOT_FILE).write_text(text)
        assert tq.try_take(qdir, os.getpid(), "z") is None, text
        tq.release_slot(qdir, os.getpid())


def test_release_never_frees_someone_elses_slot(qdir):
    tq.try_take(qdir, os.getpid(), "x")
    tq.release_slot(qdir, os.getppid())  # not the holder
    assert tq.read_slot(qdir)["pid"] == os.getpid()
    tq.release_slot(qdir, os.getpid())
    assert tq.read_slot(qdir) is None


def test_a_live_holder_is_not_taken_over(qdir):
    assert tq.try_take(qdir, os.getpid(), "x") is None
    other = tq.try_take(qdir, os.getppid(), "y")
    assert other is not None and other["pid"] == os.getpid()
    assert tq.read_slot(qdir)["pid"] == os.getpid()
    tq.release_slot(qdir, os.getpid())


def test_the_same_owner_may_ask_again(qdir):
    assert tq.try_take(qdir, os.getpid(), "x") is None
    assert tq.try_take(qdir, os.getpid(), "x") is None
    tq.release_slot(qdir, os.getpid())


@pytest.mark.timeout(400)
def test_many_runs_asking_at_once_never_both_get_the_slot(qdir):
    """The guard makes check-and-take one step: of six runs asking together, exactly one gets it, round after round."""
    import threading

    sleepers = [children.spawn([sys.executable, "-c", "import time; time.sleep(120)"]) for _ in range(6)]
    try:
        for _ in range(15):
            barrier, winners = threading.Barrier(len(sleepers)), []

            def ask(pid):
                barrier.wait()
                if tq.try_take(qdir, pid, "x") is None:
                    winners.append(pid)

            threads = [threading.Thread(target=ask, args=(p.pid,)) for p in sleepers]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=90)
            assert len(winners) == 1, winners
            tq.release_slot(qdir, winners[0])
    finally:
        for sleeper in sleepers:
            children._kill_family(sleeper)


# --- children never deadlock ------------------------------------------------------------------------------------------

def test_a_run_started_by_a_heavy_run_inherits_its_slot_and_never_waits(tmp_path, qdir, fakes):
    parent = start(fakes, tmp_path, qdir, "a", mode="child")
    wait_until(lambda: any(line.startswith("child-") for line in parent.lines()), timeout=90)
    assert "child-None" in parent.lines()  # the child's acquire() took nothing and returned at once
    assert tq.holder_alive(tq.read_slot(qdir))  # the parent still holds it
    parent.release()
    assert parent.proc.wait(timeout=90) == 0


def test_a_stale_inherited_pid_does_not_skip_the_queue(qdir):
    """The environment variable names a holder that is gone: the run queues like any other (and here takes the free slot)."""
    gone = psutil.Process().pid + 100000
    env = {tq.ENV_DIR: str(qdir), tq.ENV_SLOT: str(gone)}
    slot = tq.acquire("w", owner_pid=os.getppid(), env=env)
    assert slot is not None
    tq.release_slot(qdir, os.getppid())


def test_an_inherited_pid_whose_holder_died_does_not_skip_the_queue(qdir):
    sleeper = children.spawn([sys.executable, "-c", "import time; time.sleep(120)"])
    tq.try_take(qdir, sleeper.pid, "x")
    env = {tq.ENV_DIR: str(qdir), tq.ENV_SLOT: str(sleeper.pid)}
    assert tq.inherited(env, qdir)
    children._kill_family(sleeper)
    assert not tq.inherited(env, qdir)  # the slot file still names it, but it is gone


def test_an_inherited_pid_of_a_live_process_that_is_not_the_holder_does_not_skip(qdir):
    tq.try_take(qdir, os.getpid(), "x")
    env = {tq.ENV_DIR: str(qdir), tq.ENV_SLOT: str(os.getppid())}  # alive, but it does not hold the slot
    assert not tq.inherited(env, qdir)
    assert tq.inherited({tq.ENV_DIR: str(qdir), tq.ENV_SLOT: str(os.getpid())}, qdir)
    assert not tq.inherited({tq.ENV_DIR: str(qdir), tq.ENV_SLOT: "not a pid"}, qdir)
    assert not tq.inherited({tq.ENV_DIR: str(qdir)}, qdir)
    tq.release_slot(qdir, os.getpid())


def test_acquire_sets_the_variable_children_inherit_and_release_clears_it(qdir, monkeypatch):
    monkeypatch.delenv(tq.ENV_SLOT, raising=False)
    slot = tq.acquire("w", owner_pid=os.getpid())
    assert os.environ[tq.ENV_SLOT] == str(os.getpid())
    slot.release()
    assert tq.ENV_SLOT not in os.environ
    assert tq.read_slot(qdir) is None


# --- the escape hatch and light runs ---------------------------------------------------------------------------------

def test_mc_test_queue_0_skips_the_queue_even_when_the_slot_is_taken(qdir):
    tq.try_take(qdir, os.getpid(), "x")
    lines = []
    slot = tq.acquire("w", owner_pid=os.getppid(), say=lines.append, env={tq.ENV_DIR: str(qdir), tq.ENV_OFF: "0"})
    assert slot is None and lines == []
    assert tq.read_slot(qdir)["pid"] == os.getpid()  # and it took nothing
    tq.release_slot(qdir, os.getpid())


def test_only_the_value_0_turns_the_queue_off(qdir):
    slot = tq.acquire("w", owner_pid=os.getppid(), env={tq.ENV_DIR: str(qdir), tq.ENV_OFF: "1"})
    assert slot is not None
    tq.release_slot(qdir, os.getppid())


@pytest.mark.parametrize("args,keyword,workers,heavy", [
    ([], "", None, True),  # the whole suite
    (["tests"], "", None, True),
    (["tests/"], "", None, True),
    (["tests/test_a.py"], "", None, False),  # one file
    (["tests/test_a.py::test_x"], "", None, False),  # a node id
    (["tests/test_a.py", "tests/test_b.py"], "", None, False),  # files are focused whatever their number
    ([], "slot", None, False),  # -k
    ([], "  ", None, True),  # a blank -k selects nothing
    (["tests/test_a.py"], "", 2, False),
    (["tests/test_a.py"], "", 3, True),  # -n above 2 is heavy even when focused
    (["tests/test_a.py"], "", "8", True),
    (["tests/test_a.py"], "", "auto", True),
    (["tests/test_a.py"], "", "logical", True),
    (["tests/test_a.py"], "", 1, False),
    (["tests/test_a.py"], "", 0, False),
    (["tests/test_a.py"], "", "no", False),
    (["tests/test_a.py"], "", None, False),
    ([], "", 2, True),  # a suite run is heavy at any -n
])
def test_which_pytest_runs_are_heavy(args, keyword, workers, heavy):
    assert tq.is_heavy_pytest(args, keyword, workers) is heavy


def fake_config(tmp_path, args=(), keyword="", workers=None, worker=False, collect_only=False):
    cleanups = []
    config = SimpleNamespace(
        args=list(args), rootpath=tmp_path, option=SimpleNamespace(keyword=keyword, numprocesses=workers, collectonly=collect_only),
        pluginmanager=SimpleNamespace(getplugin=lambda name: None), add_cleanup=cleanups.append, cleanups=cleanups)
    if worker:
        config.workerinput = {}
    return config


def never_queue(monkeypatch):
    """A recorder in place of acquire(): a run that must not queue fails at once instead of hanging in the wait."""
    def boom(*args, **kwargs):
        raise AssertionError("this run must not queue")

    monkeypatch.setattr(tq, "acquire", boom)


def test_a_light_pytest_run_does_not_wait_while_a_heavy_run_leaves_room(tmp_path, qdir, monkeypatch):
    """5.3 E4: a light run asks for 1 or 2 cores outside the order (it used to take nothing); beside a heavy run that
    leaves room it takes them at once, and frees them at cleanup."""
    monkeypatch.setenv(tq.ENV_CORES, "8")
    sleeper = children.spawn([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        assert tq.try_take(qdir, sleeper.pid, "heavy", 6, "stage-end", budget=8) is None
        for config in (fake_config(tmp_path, ["tests/test_a.py"]), fake_config(tmp_path, [], keyword="x"),
                       fake_config(tmp_path, ["tests/test_a.py"], workers=2)):
            tq.pytest_configure(config)  # would block (and time out) if it waited
            assert len(config.cleanups) == 1
            config.cleanups[0]()
        assert [h["pid"] for h in tq.read_state(qdir)["holders"]] == [sleeper.pid]
    finally:
        children._kill_family(sleeper)


def test_a_worker_and_a_collect_only_run_never_queue(tmp_path, qdir, monkeypatch):
    never_queue(monkeypatch)
    tq.pytest_configure(fake_config(tmp_path, [], worker=True))
    tq.pytest_configure(fake_config(tmp_path, [], collect_only=True))


def test_a_heavy_pytest_run_waits_with_pytests_output_capture_off(tmp_path, qdir):
    """The waiting line must reach the terminal: pytest's capture is suspended around it (and only around it)."""
    import threading
    from contextlib import contextmanager

    events = []

    @contextmanager
    def disabled():
        events.append("capture off")
        yield
        events.append("capture on")

    tq.try_take(qdir, os.getppid(), "someone else's run")
    config = fake_config(tmp_path, [], workers=6)
    config.pluginmanager = SimpleNamespace(getplugin=lambda name: SimpleNamespace(global_and_fixture_disabled=disabled))
    threading.Timer(1.5, tq.release_slot, (qdir, os.getppid())).start()
    tq.pytest_configure(config)
    assert events == ["capture off", "capture on"]  # one waiting line, written with capture off
    config.cleanups[0]()


def test_a_heavy_pytest_run_takes_the_slot_and_frees_it_at_cleanup(tmp_path, qdir):
    config = fake_config(tmp_path, [], workers=6)
    tq.pytest_configure(config)
    assert tq.read_slot(qdir)["pid"] == os.getpid()
    assert os.environ[tq.ENV_SLOT] == str(os.getpid())
    assert len(config.cleanups) == 1
    config.cleanups[0]()
    assert tq.read_slot(qdir) is None


def test_the_pytest_hook_runs_before_the_record_plugins():
    marker = getattr(tq.pytest_configure, "pytest_impl", None)
    assert marker is not None and marker.get("tryfirst") is True


def test_the_conftest_loads_the_plugin_and_turns_the_queue_off_inside_tests():
    text = (ROOT / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert '"tools.test_queue"' in text
    assert os.environ.get("MC_TEST_QUEUE") == "0"  # the autouse fixture: a child run a test starts never waits


# --- the command line (the Node side) ---------------------------------------------------------------------------------

def run_cli(folder, *args, **extra):
    done = children.run([sys.executable, str(TOOLS / "test_queue.py"), *args], capture_output=True, text=True, timeout=120,
                        env=child_env(folder, **extra))
    return done


def test_cli_acquire_status_release(tmp_path, qdir):
    sleeper = children.spawn([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        done = run_cli(qdir, "acquire", "--owner-pid", str(sleeper.pid), "--label", "pnpm verify")
        assert done.returncode == 0 and done.stdout.strip() == "taken"
        assert tq.read_slot(qdir)["pid"] == sleeper.pid
        status = run_cli(qdir, "status")
        assert f"held by pid {sleeper.pid}" in status.stdout and "pnpm verify" in status.stdout
        run_cli(qdir, "release", "--owner-pid", str(sleeper.pid))
        assert tq.read_slot(qdir) is None
        assert run_cli(qdir, "status").stdout.strip() == "free"
    finally:
        children._kill_family(sleeper)


def test_cli_acquire_skips_when_the_queue_is_off_or_inherited(tmp_path, qdir):
    sleeper = children.spawn([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        off = run_cli(qdir, "acquire", "--owner-pid", str(sleeper.pid), **{tq.ENV_OFF: "0"})
        assert off.stdout.strip() == "skipped" and tq.read_slot(qdir) is None
        tq.try_take(qdir, sleeper.pid, "x")
        inherited = run_cli(qdir, "acquire", "--owner-pid", str(os.getpid()), **{tq.ENV_SLOT: str(sleeper.pid)})
        assert inherited.stdout.strip() == "skipped" and tq.read_slot(qdir)["pid"] == sleeper.pid
    finally:
        children._kill_family(sleeper)


def test_a_status_of_a_dead_holder_is_free(qdir):
    sleeper = children.spawn([sys.executable, "-c", "import time; time.sleep(120)"])
    tq.try_take(qdir, sleeper.pid, "x")
    children._kill_family(sleeper)
    assert run_cli(qdir, "status").stdout.strip() == "free"


# --- two worktrees share one queue -------------------------------------------------------------------------------------

def git(cwd, *args):
    done = children.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=str(cwd),
                        capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_two_worktrees_share_one_queue_in_the_git_common_dir(tmp_path, monkeypatch):
    monkeypatch.delenv(tq.ENV_DIR, raising=False)
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "-q")
    (main / "f.txt").write_text("x")
    git(main, "add", "f.txt")
    git(main, "commit", "-q", "-m", "x")
    other = tmp_path / "wt"
    git(main, "worktree", "add", "-q", str(other), "-b", "side")
    a, b = tq.queue_dir(main), tq.queue_dir(other)
    assert a == b and a.parent.name == ".git" and a.name == tq.DIR_NAME
    assert tq.try_take(a, os.getpid(), "main's run") is None
    held = tq.try_take(b, os.getppid(), "the worktree's run")  # the worktree sees the main checkout's holder
    assert held is not None and held["pid"] == os.getpid()
    tq.release_slot(a, os.getpid())


def test_outside_git_the_queue_lives_under_the_folders_own_mc(tmp_path, monkeypatch):
    monkeypatch.delenv(tq.ENV_DIR, raising=False)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    plain = tmp_path / "plain"
    plain.mkdir()
    assert tq.queue_dir(plain) == plain / ".mc" / tq.DIR_NAME


def test_the_override_folder_wins(tmp_path):
    assert tq.queue_dir(tmp_path, {tq.ENV_DIR: str(tmp_path / "elsewhere")}) == tmp_path / "elsewhere"


# --- mutation_check holds the slot for its whole run --------------------------------------------------------------------

def test_mutation_check_takes_the_slot_before_it_prepares_anything():
    text = (ROOT / "tools" / "mutation_check.py").read_text(encoding="utf-8")
    take = text.index('test_queue.acquire("mutation_check"')
    assert take < text.index("    prepare(scratch)\n")  # waiting is not part of the run's work
    assert take > text.index('parser.error("a scratch directory is required")')  # --list, --check, --merge never wait


def test_the_frontend_wiring_is_in_place():
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))["scripts"]
    assert package["verify"].startswith("node scripts/queued.mjs ")
    assert "pnpm coverage" in package["verify:steps"] and "pnpm typecheck" in package["verify:steps"]
    config = (ROOT / "frontend" / "playwright.config.ts").read_text(encoding="utf-8")
    # 5.3 E4 fix 1: the pass names its cores (its workers plus the servers), pnpm verify its 4
    assert "if (isHeavyPlaywright(process.argv)) takeSlot(\"playwright\", { cores: playwrightCores(process.argv) });" in config
    assert package["verify"].startswith("node scripts/queued.mjs --cores 4 ")
    assert config.index("takeSlot(") < config.index("defineConfig({")


# --- mutation_check refuses a run with no test files (the slip made four times on 2026-12-02) ----------------------------

def load_mutation_check():
    import importlib.util

    spec = importlib.util.spec_from_file_location("mutation_check_tq", ROOT / "tools" / "mutation_check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("argv,refused", [
    (["scratch"], True),
    (["scratch", "--prefix", "tq:", "--jobs", "4"], True),
    (["scratch", "--prefix", "tq:", "--", "tests/test_x.py"], False),
    (["scratch", "--full"], False),
])
def test_mutation_check_refuses_a_run_without_test_files(argv, refused, monkeypatch, tmp_path, capsys):
    mc = load_mutation_check()
    monkeypatch.setattr(mc, "prepare", lambda scratch: (_ for _ in ()).throw(RuntimeError("past the refusal")))
    monkeypatch.setattr(mc, "MUTANTS", [])
    monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / argv[0]), *argv[1:]])
    if refused:
        with pytest.raises(SystemExit) as stop:
            mc.main()
        assert stop.value.code == 2
        err = capsys.readouterr().err
        line = err.strip().splitlines()[-1]  # argparse's usage block, then the one error line
        assert line.startswith("mutation_check.py: error: no test files given") and "-- tests/test_x.py" in line
    else:
        with pytest.raises(RuntimeError, match="past the refusal"):  # went on to prepare()
            mc.main()


@pytest.mark.parametrize("flag", ["--list", "--check"])
def test_list_and_check_need_no_test_files(flag, monkeypatch, tmp_path, capsys):
    mc = load_mutation_check()
    monkeypatch.setattr(mc, "MUTANTS", [])
    monkeypatch.setattr("sys.argv", ["mutation_check.py", flag])
    assert mc.main() == 0


# --- review fixes ----------------------------------------------------------------------------------------------------

def test_a_run_that_only_prints_help_or_fixtures_never_queues(tmp_path, qdir, monkeypatch):
    never_queue(monkeypatch)
    for name in ("help", "showfixtures", "markers"):
        config = fake_config(tmp_path, [])
        setattr(config.option, name, True)
        tq.pytest_configure(config)


def test_a_holder_that_cannot_be_looked_at_still_holds_the_slot(monkeypatch):
    def denied(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, "Process", denied)
    assert tq.pid_alive(os.getpid()) is True


def test_a_replace_the_os_refuses_for_a_moment_is_retried(qdir, monkeypatch):
    real, calls = os.replace, {"n": 0}

    def flaky(a, b):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("a reader has it open")
        return real(a, b)

    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr(tq, "REPLACE_PAUSE_S", 0.0)
    assert tq.try_take(qdir, os.getpid(), "x") is None and calls["n"] == 3
    tq.release_slot(qdir, os.getpid())


def test_a_child_in_another_folder_finds_the_parents_queue_through_the_environment(tmp_path, monkeypatch):
    """mutation_check's scratch copy is outside the repo: git there names no queue, so the folder travels in the environment."""
    monkeypatch.delenv(tq.ENV_DIR, raising=False)
    monkeypatch.delenv(tq.ENV_OFF, raising=False)
    monkeypatch.setenv(tq.ENV_SLOT, "0")
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "-q")
    slot = tq.acquire("w", owner_pid=os.getpid(), start=main)
    try:
        assert os.environ[tq.ENV_DIR] == str(tq.queue_dir(main))
        elsewhere = tmp_path / "scratch"
        elsewhere.mkdir()
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import test_queue; print(test_queue.acquire('kid'))")
        done = children.run([sys.executable, "-c", code, str(TOOLS)], cwd=str(elsewhere), capture_output=True, text=True,
                            timeout=120, env={k: v for k, v in os.environ.items() if k != tq.ENV_OFF})
        assert done.stdout.strip() == "None", done.stderr  # inherited: took nothing, waited for nothing
    finally:
        slot.release()
    assert tq.ENV_DIR not in os.environ  # only what acquire set is taken back


# --- below-normal priority (the user's own apps go first) ------------------------------------------------------------------

PRIORITY_PROBE = r"""
import os, subprocess, sys
sys.path.insert(0, sys.argv[1])
import psutil, test_queue
before = psutil.Process().nice()
lowered = test_queue.lower_priority()
kid = subprocess.run([sys.executable, "-c", "import psutil; print(psutil.Process().nice())"], capture_output=True, text=True).stdout
print(before, lowered, psutil.Process().nice(), kid.strip())
"""


def run_probe(script=PRIORITY_PROBE, **extra):
    env = {k: v for k, v in os.environ.items() if k != tq.ENV_PRIORITY}
    env.update(extra)
    # this pytest run is itself at below-normal priority (the hook), so the probe is started at NORMAL on Windows
    flags = 0x00000020 if os.name == "nt" else 0  # NORMAL_PRIORITY_CLASS
    done = children.run([sys.executable, "-c", script, str(TOOLS)], capture_output=True, text=True, timeout=120, env=env,
                        creationflags=flags)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip().splitlines()


def test_a_run_lowers_its_priority_and_its_children_inherit_it():
    before, lowered, after, kid = run_probe()[0].split()
    assert lowered == "True" and after != before
    assert kid == after  # a process the run starts (a worker, a browser, a test-started run) is as low
    if os.name == "nt":
        assert int(after) == psutil.BELOW_NORMAL_PRIORITY_CLASS


def test_mc_test_priority_normal_keeps_the_priority():
    before, lowered, after, kid = run_probe(**{tq.ENV_PRIORITY: "normal"})[0].split()
    assert lowered == "False" and after == before == kid


def test_lowering_twice_changes_nothing_more():
    first, second = run_probe(PRIORITY_PROBE + "\nprint(test_queue.lower_priority(), psutil.Process().nice())\n")
    assert second.split()[0] == "False" and second.split()[1] == first.split()[2]


def test_the_pytest_hook_lowers_the_priority_for_light_runs_and_workers_too(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(tq, "lower_priority", lambda *a, **k: seen.append(1))
    monkeypatch.setattr(tq, "acquire", lambda *a, **k: None)  # 5.3 E4: a light run asks for its cores (not tested here)
    tq.pytest_configure(fake_config(tmp_path, ["tests/test_a.py"]))  # light
    tq.pytest_configure(fake_config(tmp_path, [], worker=True))
    assert len(seen) == 2


def test_mutation_check_lowers_its_priority_before_it_takes_the_slot():
    text = (ROOT / "tools" / "mutation_check.py").read_text(encoding="utf-8")
    assert text.index("test_queue.lower_priority()") < text.index('test_queue.acquire("mutation_check"')
