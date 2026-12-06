"""5.2 RW: one live-progress contract and one writer (tools/run_progress.py) for every long run.

Pinned here: the contract's reader accepts exactly what the three writers write (the pytest recorder, the planted-bug
tool, the spare-PC mirror) and refuses anything else (an unknown key, suite, state or host; the recorder's own keys
on another suite); the shared writer writes atomically, keeps the fields to the contract, heartbeats, removes its file
at the end (or keeps it when told), sweeps leftovers at the start and warns once; the recorder calls the shared writer;
the name, size bound and version match the Agents page's reader (core/agents/eta.py), which ignores the other suites
safely: a planted-bug file beside a test run's never changes its estimate. The planted-bug tool's own file (in the
checkout's .mc, suite "mutants", removed at the end) is pinned in tests/test_mutation_early_stop_sx.py."""

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import test_eta as te

from core.agents import eta
from tools import run_progress as rp
from tools import test_record_pytest as plugin

T = te.T
RUN = "0a1b2c3d-0000-4000-8000-0000000000aa"


def ts(seconds_ago=0.0) -> str:
    return rp.utc_iso_ms(T - timedelta(seconds=seconds_ago))


def mutants_body(**over):
    body = {"v": 1, "suite": "mutants", "run": RUN, "pid": 4321, "started": ts(600), "updated": ts(5), "total": 40,
            "done": 12, "failed": 1, "caught": 11, "survived": 1, "timed_out": 0, "minutes_left": 18.5}
    body.update(over)
    return body


def raw(body) -> bytes:
    return json.dumps(body).encode("ascii")


# --- the contract's reader -------------------------------------------------------------------------------------------
def test_the_recorders_own_body_keeps_the_contract(tmp_path):
    p = plugin.Progress(tmp_path, "suite", write=lambda path, b: None)
    p.started = ts(30)
    assert rp.read_body(raw(p.body())) is not None


def test_a_planted_bug_and_a_mirrored_remote_body_keep_the_contract():
    assert rp.read_body(raw(mutants_body())) is not None
    remote = {"v": 1, "suite": "remote", "run": RUN, "pid": 7, "started": ts(60), "updated": ts(1), "total": None,
              "done": 0, "failed": 0, "host": "spare", "state": "error"}
    assert rp.read_body(raw(remote)) == remote


@pytest.mark.parametrize("change", [
    {"suite": "playwright"},  # no new suite without the contract saying so
    {"v": 2},
    {"note": "free text"},  # an unknown key: no second format sneaks in
    {"scope": "suite"},  # the recorder's own keys are the recorder's
    {"state": "paused"},
    {"host": "laptop"},
    {"pid": 0}, {"pid": "4321"},
    {"done": -1}, {"total": 1.5}, {"caught": "3"},
    {"minutes_left": "soon"}, {"minutes_left": -1},
    {"updated": "yesterday"},
    {"run": 5},
])
def test_anything_outside_the_contract_is_refused(change):
    assert rp.read_body(raw(mutants_body(**change))) is None


@pytest.mark.parametrize("data", [b"", b"[]", b"\xff\xfe", b"{" + b" " * rp.MAX_BYTES + b"}"])
def test_garbage_and_oversized_files_are_refused(data):
    assert rp.read_body(data) is None


def test_a_missing_required_key_is_refused():
    body = mutants_body()
    del body["failed"]
    assert rp.read_body(raw(body)) is None


# --- one contract with the Agents page's reader ----------------------------------------------------------------------
def test_the_name_size_and_version_are_the_readers():
    assert eta.PROGRESS_NAME_RX.fullmatch(rp.progress_path(Path("x"), RUN).name)
    assert eta.PROGRESS_NAME_RX.fullmatch(rp.RunFile(Path("x"), "mutants").path.name)  # a fresh uuid name
    assert (rp.MAX_BYTES, rp.VERSION, rp.RECORD_DIR) == (eta.MAX_PROGRESS_BYTES, eta.PROGRESS_VERSION, eta.PROGRESS_DIR)
    assert (plugin.PROGRESS_PREFIX, plugin.PROGRESS_VERSION, plugin.LEFTOVER_S) == (rp.PREFIX, rp.VERSION, rp.LEFTOVER_S)


def test_the_recorder_writes_through_the_shared_writer(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(rp.os, "replace", lambda a, b: calls.append(Path(b).name) or os.rename(a, b))
    p = plugin.Progress(tmp_path, "suite", every_s=0)
    p.flush(force=True)
    assert plugin.write_progress is rp.write_atomic and calls == [p.path.name]
    assert p.path == rp.progress_path(tmp_path, p.run)


def put(folder: Path, body: dict, name=RUN) -> Path:
    path = folder / ".mc" / f"test-progress-{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw(body))
    return path


def pytest_body():
    return {"v": 1, "suite": "pytest", "run": "0a1b2c3d-0000-4000-8000-000000000001", "pid": 4321, "started": ts(297),
            "tested": ts(297), "moved": ts(2), "updated": ts(2), "scope": "suite", "total": 5500, "done": 3410,
            "failed": 0}


def estimate(tmp_path):
    rd = eta.ProgressReader([tmp_path], clock=lambda: T.timestamp(), alive=lambda pid: True)
    t = te.tracker(te.open_run(300) + te.past(5000, [600, 660, 720]))
    return eta.run_eta(t.snapshot(T)[te.RUN], t, progress=rd), rd


def test_a_planted_bug_file_beside_a_test_run_never_changes_its_estimate(tmp_path):
    put(tmp_path, pytest_body(), name="0a1b2c3d-0000-4000-8000-000000000001")
    alone, _ = estimate(tmp_path)
    put(tmp_path, mutants_body(started=ts(298), updated=ts(1)))  # same moment, the same checkout
    put(tmp_path, {**mutants_body(suite="remote", run="0a1b2c3d-0000-4000-8000-0000000000bb"),
                   "host": "spare", "state": "running"}, name="0a1b2c3d-0000-4000-8000-0000000000bb")
    beside, rd = estimate(tmp_path)
    assert beside == alone and beside["progress"]["done"] == 3410
    assert rd.stats["refused"] == 2  # read, refused (not the recorder's), never matched


def test_a_planted_bug_file_alone_gives_a_test_run_no_progress(tmp_path):
    put(tmp_path, mutants_body(started=ts(298), updated=ts(1)))
    found, _ = estimate(tmp_path)
    assert found["progress"] is None


# --- the shared writer ------------------------------------------------------------------------------------------------
class Now:
    def __init__(self):
        self.at = T

    def __call__(self):
        return self.at


def test_a_run_file_starts_updates_and_is_removed_at_the_end(tmp_path):
    now = Now()
    f = rp.RunFile(tmp_path, "mutants", total=4, beat_s=None, now=now)
    f.start(done=0, minutes_left=None)
    first = json.loads(f.path.read_text())
    assert first == {"v": 1, "suite": "mutants", "run": f.run, "pid": os.getpid(), "started": ts(), "updated": ts(),
                     "total": 4, "done": 0, "failed": 0, "minutes_left": None}
    now.at = T + timedelta(seconds=90)
    f.update(done=3, caught=3)
    later = json.loads(f.path.read_text())
    assert (later["done"], later["caught"], later["started"], later["updated"]) == (3, 3, ts(), ts(-90))
    assert rp.read_body(f.path.read_bytes()) is not None
    f.close()
    assert not f.path.exists()
    f.update(done=4)  # after the end: nothing comes back
    assert not f.path.exists()


def test_a_kept_file_stays_after_the_end(tmp_path):
    f = rp.RunFile(tmp_path, "remote", beat_s=None)
    f.start(host="spare", state="error")
    f.close(keep=True)
    assert json.loads(f.path.read_text())["state"] == "error"


def test_fields_outside_the_contract_raise(tmp_path):
    f = rp.RunFile(tmp_path, "mutants", beat_s=None)
    with pytest.raises(ValueError):
        f.update(note="no")
    with pytest.raises(ValueError):
        rp.RunFile(tmp_path, "playwright")


def test_the_heartbeat_keeps_updated_fresh_while_nothing_moves(tmp_path):
    seen = []
    ticked = threading.Event()

    def write(path, body):
        seen.append(body["updated"])
        if len(seen) >= 3:
            ticked.set()
    f = rp.RunFile(tmp_path, "mutants", beat_s=0.01, write=write)
    f.start()
    assert ticked.wait(5)
    f.close()
    count = len(seen)
    time.sleep(0.05)
    assert len(seen) == count  # the heartbeat stopped with the run


def test_a_failed_write_warns_once_and_never_raises(tmp_path, capsys):
    def boom(path, body):
        raise PermissionError(str(tmp_path))
    f = rp.RunFile(tmp_path, "mutants", beat_s=None, write=boom, label="planted-bug progress")
    f.start()
    f.update(done=1)
    err = capsys.readouterr().err
    assert err == "planted-bug progress: not written (PermissionError)\n" and str(tmp_path) not in err


def test_the_start_sweeps_this_checkouts_leftovers_only(tmp_path):
    old, recent = put(tmp_path, mutants_body(), name="old"), put(tmp_path, mutants_body(), name="recent")
    record = tmp_path / ".mc" / "test-runs.jsonl"
    record.write_text("{}\n")
    long_ago = time.time() - rp.LEFTOVER_S - 60
    os.utime(old, (long_ago, long_ago))
    os.utime(record, (long_ago, long_ago))
    f = rp.RunFile(tmp_path, "mutants", beat_s=None)
    f.start()
    assert sorted(p.name for p in (tmp_path / ".mc").iterdir()) == sorted([recent.name, record.name, f.path.name])


def test_the_removal_is_tried_again_and_returns_the_last_error(tmp_path, monkeypatch):
    path = put(tmp_path, mutants_body())
    tries = []
    monkeypatch.setattr(rp.time, "sleep", lambda s: None)
    monkeypatch.setattr(Path, "unlink", lambda self, *a, **k: tries.append(1) or (_ for _ in ()).throw(PermissionError()))
    error = rp.remove(path)
    assert isinstance(error, PermissionError) and len(tries) == rp.UNLINK_TRIES


def test_a_missing_file_is_removed_without_error(tmp_path):
    assert rp.remove(tmp_path / "gone.json") is None


def test_list_files_keeps_contract_files_whose_name_is_their_run(tmp_path):
    good = put(tmp_path, mutants_body())
    put(tmp_path, mutants_body(), name="0a1b2c3d-0000-4000-8000-0000000000cc")  # named for another run
    put(tmp_path, {"v": 1}, name="0a1b2c3d-0000-4000-8000-0000000000dd")
    (tmp_path / ".mc" / "notes.json").write_text("{}")
    assert [(p, b["run"]) for p, _m, b in rp.list_files(tmp_path / ".mc")] == [(good, RUN)]
    assert rp.list_files(tmp_path / "nowhere") == []


def test_timestamps_round_trip():
    moment = datetime(2026, 12, 3, 16, 5, 7, 123456, tzinfo=timezone.utc)
    assert rp.parse_ts(rp.utc_iso_ms(moment)) == pytest.approx(moment.timestamp(), abs=0.001)


def test_a_refused_write_is_tried_again(tmp_path, monkeypatch):
    tries = []

    def held_once(path, body):
        tries.append(1)
        if len(tries) == 1:
            raise PermissionError("a reader holds it")
        rp.write_atomic(path, body)
    monkeypatch.setattr(rp.time, "sleep", lambda s: None)
    f = rp.RunFile(tmp_path, "remote", beat_s=None, write=held_once)
    f.start(host="spare", state="error")
    assert len(tries) == 2 and json.loads(f.path.read_text())["state"] == "error"


def fake_tool(monkeypatch):
    """tools/mutation_check.py, loaded by path, on an empty copy with one planted bug."""
    import importlib.util

    from helpers import ROOT
    spec = importlib.util.spec_from_file_location("mutation_check_rw", ROOT / "tools" / "mutation_check.py")
    mc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mc)
    for name, value in (("COPY_DIRS", []), ("COPY_FILES", []), ("REQUIRE_TEST_FILES", False),
                        ("MUTANTS", [("x.py", "a", "b", "rw: probe")]), ("REPO", mc.REPO), ("PYTEST", mc.PYTEST)):
        monkeypatch.setattr(mc, name, value)
    return mc


def test_a_failing_unmutated_copy_leaves_no_progress_file(tmp_path, monkeypatch):
    mc = fake_tool(monkeypatch)
    monkeypatch.setattr(mc, "run_pytest", lambda *a, **k: ("caught", "1 failed", 0))
    root = tmp_path / "checkout"
    monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / "scratch"), "--jobs", "1", "--full",
                                     "--progress-root", str(root)])
    assert mc.main() == 2
    assert (root / ".mc").is_dir() and not list((root / ".mc").glob("test-progress-*.json"))


def test_an_in_process_planted_bug_run_under_pytest_never_writes_into_the_real_checkout(tmp_path, monkeypatch):
    from helpers import ROOT
    mc = fake_tool(monkeypatch)
    seen = []
    monkeypatch.setattr(mc, "run_pytest", lambda *a, **k: ("survived", "1 passed", 0))
    monkeypatch.setattr(mc, "run_mutant", lambda workdir, mutant, *rest: seen.append(
        sorted(p.parent.parent for p in tmp_path.rglob("test-progress-*.json"))) or {
        "label": mutant[3], "file": mutant[0], "outcome": "caught", "detail": "d", "seconds": 1})
    runs = []
    real_start = mc.Progress.start
    monkeypatch.setattr(mc.Progress, "start", lambda self: runs.append(self.path) or real_start(self))
    monkeypatch.setattr("sys.argv", ["mutation_check.py", str(tmp_path / "scratch"), "--jobs", "1", "--full"])
    assert mc.main() == 0
    assert seen == [[tmp_path]]  # beside the scratch folder while it ran
    # this run's own file (its uuid) was never in the real checkout, and is gone
    assert len(runs) == 1 and runs[0].parent == tmp_path / ".mc" and ROOT not in runs[0].parents
    assert not runs[0].exists() and not (ROOT / ".mc" / runs[0].name).exists()



def test_the_write_is_a_temp_file_then_one_replace(tmp_path, monkeypatch):
    path = tmp_path / ".mc" / f"test-progress-{RUN}.json"
    path.parent.mkdir()
    path.write_text("old")
    seen = []
    real = os.replace

    def replace(a, b):
        seen.append((Path(a).name, Path(b).name, Path(b).read_text()))  # the target still holds the old text
        real(a, b)
    monkeypatch.setattr(rp.os, "replace", replace)
    rp.write_atomic(path, {"a": 1})
    assert seen == [(f"{path.name}.{os.getpid()}.tmp", path.name, "old")]
    assert json.loads(path.read_text()) == {"a": 1}


@pytest.mark.parametrize("done, total, run_s, left", [(50, 100, 600, 600.0), (1, 100, 600, None),
                                                       (50, 100, 10, None), (50, None, 600, None), (0, 100, 600, None)])
def test_the_pace_estimate_follows_the_pages_rule(done, total, run_s, left):
    assert eta.pace_left_s(done, total, run_s) == left
