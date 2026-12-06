"""Stage 3, A8 Part E: tools/agents_soak.py, the attach-only soak check. Pure parts directly; the API side against the demo
server (a child process), the collector side against a temporary collector (a child process). Every child goes through
tests/children.py and is stopped by its own handle."""

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import agents_a2_fixtures as a2
import agents_a5_fixtures as a5
import children
from helpers import ROOT, kill_tree, wait_until
from core.agents import api
from tools import agents_soak as soak
from tools import demo_agents as da

PY = sys.executable
TOOL = str(ROOT / "tools" / "agents_soak.py")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# --- the pure parts ---------------------------------------------------------------------------------------------------------
def test_percentiles_use_the_nearest_rank_and_an_empty_list_has_none():
    assert soak.percentiles([]) is None
    assert soak.percentiles([5.0]) == {"n": 1, "p50": 5.0, "p95": 5.0, "max": 5.0}
    values = [float(v) for v in range(1, 101)]  # 1..100
    assert soak.percentiles(values) == {"n": 100, "p50": 50.0, "p95": 95.0, "max": 100.0}
    assert soak.percentiles([3.0, 1.0, 2.0]) == {"n": 3, "p50": 2.0, "p95": 3.0, "max": 3.0}


def test_label_counts_keep_fixed_labels_and_fold_anything_else_into_other():
    raw = {"PreToolUse": 3, "Stop": 1, "C:\\Users\\someone\\secret": 2, "a name with spaces": 4, "bad": "x", "neg": -1,
           "flag": True}
    assert soak.label_counts(raw) == {"PreToolUse": 3, "Stop": 1, "other": 6, "bad": 0, "neg": 0, "flag": 0}
    assert soak.label_counts(None) == {} and soak.label_counts([1, 2]) == {}


def live(*runs, older=()):
    return {"groups": [{"root_run_id": "g", "runs": [{"run_id": r, "status": s, "stale": st} for r, s, st in runs]}],
            "older": [{"run_id": r, "status": s} for r, s in older]}


def attention(*items):
    return {"count": len(items), "items": [{"run_id": r, "reason": why} for r, why in items], "alerts": []}


def test_the_board_signature_changes_with_a_status_or_a_reason_and_holds_no_id():
    base = soak.board_signature(live(("run-a", "working", False)), attention())
    assert base == soak.board_signature(live(("run-a", "working", False)), attention())
    assert base != soak.board_signature(live(("run-a", "idle", False)), attention())
    assert base != soak.board_signature(live(("run-a", "working", False)), attention(("run-a", "failed")))
    assert base != soak.board_signature(live(("run-a", "working", False), older=[("run-b", "idle")]), attention())
    assert "run-a" not in base and len(base) == 64
    assert soak.board_signature(None, attention()) is None and soak.board_signature(live(), None) is None


def test_runs_by_status_counts_visible_runs_and_leaves_stale_parents_out():
    board = live(("a", "working", False), ("b", "working", False), ("c", "waiting_input", False), ("d", "idle", True))
    assert soak.runs_by_status(board) == {"working": 2, "waiting_input": 1}
    assert soak.runs_by_status(None) == {} and soak.runs_by_status({"groups": ["junk", {"runs": "junk"}]}) == {}


def tick(lat, t, signature, ages=None, *, read=True):
    """One soak tick at time t: the board read at t, the collector's answer right after it."""
    lat.observe(t, signature, hooks_at=t if read else None, ages=ages, ingest_read=read)


def test_latency_times_a_status_hook_to_the_next_board_change():
    lat = soak.Latency(settle_s=30)
    tick(lat, 100.0, "s1", {"Stop": 50.0})  # the first reading dates a hook from before the soak: not counted
    assert lat.hooks_seen == 0 and lat.pending == {}
    tick(lat, 102.0, "s1", {"Stop": 52.0})  # the same arrival, two seconds older
    assert lat.hooks_seen == 0
    tick(lat, 104.0, "s1", {"Stop": 0.5})  # a new Stop at 103.5; the board has not changed yet
    assert lat.hooks_seen == 1 and lat.pending == {"Stop": pytest.approx(103.5)}
    tick(lat, 106.0, "s2", {"Stop": 2.5})  # the board changed: 2.5 s after the hook
    assert lat.seconds == [pytest.approx(2.5)] and lat.pending == {}
    summary = lat.summary()
    assert summary["status_hooks_seen"] == 1 and summary["timed"]["n"] == 1 and summary["timed"]["max"] == 2.5


def test_tool_hooks_streaming_before_a_stop_do_not_stretch_the_latency():
    """Review M3: PostToolUse every 2 s from t=1 to 19, a Stop at 21, the board changes by the read at 22: 1 s, not 21."""
    lat = soak.Latency(settle_s=10)
    tick(lat, 0.0, "s1")  # read, no hook yet
    for t in range(2, 21, 2):
        tick(lat, float(t), "s1", {"PostToolUse": 1.0})  # a PostToolUse one second before each read
    tick(lat, 22.0, "s2", {"PostToolUse": 3.0, "Stop": 1.0})
    assert lat.seconds == [pytest.approx(1.0)]
    assert lat.no_visible_change == 0 and lat.hooks_seen == 11 and lat.timed_hooks_seen == 1  # tool hooks: never timed


def test_latency_counts_a_status_hook_with_no_visible_change_and_a_change_with_no_hook():
    lat = soak.Latency(settle_s=10)
    tick(lat, 0.0, "s1", {"Stop": 100.0})
    tick(lat, 2.0, "s1", {"Stop": 0.0})  # a Stop at 2.0
    tick(lat, 8.0, "s1", {"Stop": 6.0})
    assert lat.no_visible_change == 0
    tick(lat, 13.0, "s1", {"Stop": 11.0})  # more than 10 s with no change (a Stop on a run already idle)
    assert lat.no_visible_change == 1 and lat.pending == {}
    tick(lat, 15.0, "s2", {"Stop": 13.0})  # a change, no new hook (a transcript-driven one)
    assert lat.changes_without_hook == 1 and lat.seconds == []
    lat.observe(17.0, None, ingest_read=False)  # an unanswered tick changes nothing
    assert lat.signature == "s2"


def test_latency_times_the_first_hook_when_an_earlier_reading_saw_none():
    lat = soak.Latency(settle_s=30)
    tick(lat, 0.0, None, read=False)  # the collector did not answer: nothing known yet
    tick(lat, 1.0, "s1")  # read, no hook yet
    tick(lat, 3.0, "s1", {"SessionStart": 0.5})  # the first hook ever, at 2.5: new, so timed
    tick(lat, 4.0, "s2", {"SessionStart": 1.5})
    assert lat.hooks_seen == 1 and lat.seconds == [pytest.approx(1.5)]


def test_a_change_is_matched_to_the_latest_status_hook_before_the_board_read_and_never_to_a_later_one():
    lat = soak.Latency(settle_s=30)
    tick(lat, 0.0, "s1")
    tick(lat, 6.0, "s1", {"Notification": 3.0, "Stop": 1.0})  # a Notification at 3, a Stop at 5
    tick(lat, 7.0, "s2", {"Notification": 4.0, "Stop": 2.0})
    assert lat.seconds == [pytest.approx(2.0)] and lat.pending == {}  # from the Stop (the latest), both cleared
    # a hook that arrives AFTER this tick's board read cannot be the cause of the change that read shows
    lat.observe(10.0, "s3", hooks_at=10.5, ages={"PermissionRequest": 0.2})  # arrives at 10.3, board read at 10.0
    assert lat.changes_without_hook == 1 and lat.pending == {"PermissionRequest": pytest.approx(10.3)}
    tick(lat, 12.0, "s4", {"PermissionRequest": 1.7})
    assert lat.seconds[-1] == pytest.approx(1.7)


def test_latency_ignores_odd_ages_and_folds_odd_kinds():
    lat = soak.Latency(settle_s=30)
    tick(lat, 0.0, "s1")
    tick(lat, 2.0, "s1", {"Stop": -1, "Notification": True, "SessionEnd": "1", "C:\\Users\\someone": 0.5})
    assert lat.hooks_seen == 1 and lat.pending == {} and "other" in lat.last_arrival  # the path-like kind: "other", untimed


def test_counters_sum_reading_to_reading_and_start_again_after_a_restart():
    c = soak.Counters()
    c.read({"accepted": {"Stop": 5}})
    c.read({"accepted": {"Stop": 8, "PreToolUse": 2}})  # +3 Stop, +2 PreToolUse
    c.read({"accepted": {"Stop": 1}})  # went down: the collector restarted (its counters began again): +1
    c.read({"accepted": {"Stop": 4}}, restarted=True)  # another pid: the whole reading is new, +4
    assert c.during("accepted") == {"PreToolUse": 2, "Stop": 8} and c.during("rejected") == {}


def test_a_tick_with_fake_answers_summarises_counts_only(monkeypatch):
    secret_words = ["DemoProject Orion", "Refactor the demo parser", "C:\\Users\\someone"]
    board = {"groups": [{"root_run_id": "r1", "runs": [{"run_id": "11111111-aaaa", "status": "working", "stale": False,
                                                         "project": secret_words[0], "title": secret_words[1]}]}], "older": []}
    answers = {"/api/agents/health": {"collector": "running", "store": {"events": 40}},
               "/api/agents/live": board,
               "/api/agents/attention": {"count": 1, "items": [{"run_id": "11111111-aaaa", "reason": "waiting_input",
                                                                 "title": secret_words[1]}], "alerts": [{"title": "x"}]},
               "/api/agents/usage": {"windows": {}},
               "/api/agents/launches": {"launches": [{"status": "running", "repo": secret_words[0]}], "requests": []}}
    asked = []

    def fake_get(base, key, path):
        asked.append(path)
        return "ok", answers[path.split("?")[0]], 12.0

    monkeypatch.setattr(soak, "api_get", fake_get)
    ingest = {"accepted": {"PreToolUse": 1}, "rejected": {}, "claims": {"unknown": 1}, "last_age_s": {"Stop": 30.0}}
    monkeypatch.setattr(soak, "collector_health", lambda key, port: ("ok", {"pid": None, "ingest": ingest}))
    run = soak.Soak(base="http://127.0.0.1:1", key=b"k" * 32, collector_port=1, pid=None, settle_s=30)
    run.tick()
    ingest["accepted"] = {"PreToolUse": 3, secret_words[2]: 1}
    ingest["rejected"] = {"bad_auth": 2}
    ingest["last_age_s"] = {"Stop": 5.0}  # a Stop 5 s before this answer, so before the board read too: timed
    board["groups"][0]["runs"][0]["status"] = "idle"
    run.tick()
    out = run.summary(0.1, 2.0)
    text = json.dumps(out)
    assert not any(word in text for word in secret_words) and "11111111" not in text and "r1" not in text
    assert out["ticks"] == 2 and out["answers"]["live"]["ok"] == 2 and out["answers"]["live"]["ms"]["p50"] == 12.0
    assert out["runs_by_status"] == {"last": {"idle": 1}, "max": {"idle": 1, "working": 1}}
    assert out["attention_items"] == {"last": 1, "max": 1} and out["open_alerts"] == {"last": 1, "max": 1}
    assert out["ingest_during_soak"] == {"accepted": {"PreToolUse": 2, "other": 1}, "rejected": {"bad_auth": 2}, "claims": {},
                                         "rejected_total_at_end": 2}
    assert out["status_change_after_hook_s"]["hooks_seen"] == 1 and out["status_change_after_hook_s"]["timed"]["n"] == 1
    assert out["store_events"] == {"first": 40, "last": 40}
    assert out["checks"]["every_answer_verified_and_ok"] and out["checks"]["collector_answered_every_tick"]
    assert not out["checks"]["ram_under_budget"] and not out["passed"]  # no pid: no RAM figure, so no pass
    assert "agents soak: 2 ticks" in soak.render(out)
    assert asked and all(path.endswith("?privacy=full") for path in asked)  # the strictest view: the soak needs no name
    assert asked.count("/api/agents/launches?privacy=full") == 2  # launches_every 1 (the default in the class)
    assert out["stage4"]["launches"]["by_status"] == {"last": {"running": 1}, "max": {"running": 1}}


def test_a_new_collector_pid_counts_a_restart_and_its_counts_start_again(monkeypatch):
    monkeypatch.setattr(soak, "api_get", lambda base, key, path: ("ok", {}, 1.0))
    readings = iter([(10, 5), (10, 8), (11, 2)])  # (pid, accepted Stop): +3, then a restart whose 2 are all new

    def fake_health(key, port):
        pid, stops = next(readings)
        return "ok", {"pid": pid, "ingest": {"accepted": {"Stop": stops}}, "channel": {"auth_failures": 0}}

    monkeypatch.setattr(soak, "collector_health", fake_health)
    monkeypatch.setattr(soak.Soak, "_sample", lambda self, pid: None)
    run = soak.Soak(base="http://127.0.0.1:1", key=b"k" * 32, collector_port=1, pid=None, settle_s=30)
    for _ in range(3):
        run.tick()
    out = run.summary(0.1, 2.0)
    assert out["collector"]["restarts"] == 1 and out["ingest_during_soak"]["accepted"] == {"Stop": 5}



@pytest.mark.parametrize("missing", [None, "10", True, 0, -3])
def test_an_answer_without_a_pid_is_unknown_not_a_restart(monkeypatch, missing):
    """(fix round) a health answer with no usable pid must not count a restart, nor re-add the counters' totals."""
    monkeypatch.setattr(soak, "api_get", lambda base, key, path: ("ok", {}, 1.0))
    readings = iter([(10, 5), (missing, 8), (10, 9), (missing, 9), (11, 2)])  # +3, +1, +0, then a real restart: +2

    def fake_health(key, port):
        pid, stops = next(readings)
        body = {"ingest": {"accepted": {"Stop": stops}}, "channel": {"auth_failures": 0}}
        if pid is not None:
            body["pid"] = pid
        return "ok", body

    monkeypatch.setattr(soak, "collector_health", fake_health)
    sampled = []
    monkeypatch.setattr(soak.Soak, "_sample", lambda self, pid: sampled.append(pid))
    run = soak.Soak(base="http://127.0.0.1:1", key=b"k" * 32, collector_port=1, pid=None, settle_s=30)
    for _ in range(5):
        run.tick()
    out = run.summary(0.1, 2.0)
    assert out["collector"]["restarts"] == 1 and out["ingest_during_soak"]["accepted"] == {"Stop": 6}
    assert run.collector_pid == 11 and sampled == [10, 10, 10, 10, 11]  # the meter follows the last known pid

def test_slow_ticks_skip_the_slots_they_ran_over_and_are_counted(monkeypatch, capsys):
    """Review L2: a 5 s tick on a 2 s interval never fires the missed ticks back to back; it skips them and counts them."""
    clock = [1000.0]
    ticks = []

    class FakeTime:
        @staticmethod
        def monotonic():
            return clock[0]

        @staticmethod
        def sleep(seconds):
            clock[0] += seconds

    def slow_tick(self):
        ticks.append(clock[0])
        self.ticks += 1
        clock[0] += 5.0

    monkeypatch.setattr(soak, "time", FakeTime)
    monkeypatch.setattr(soak.Soak, "tick", slow_tick)
    monkeypatch.setattr(soak.Soak, "close", lambda self: None)
    captured = {}
    real_summary = soak.Soak.summary
    monkeypatch.setattr(soak.Soak, "summary", lambda self, *a: captured.setdefault("out", real_summary(self, *a)))
    assert soak.main(["--demo", "--minutes", "0.5", "--interval", "2", "--api", "http://127.0.0.1:1"]) == 1
    # ticks at 0, 6, 12, ... (each 5 s tick runs over the 2 s slot, so the next starts at the next free slot)
    assert [t - 1000.0 for t in ticks] == [0.0, 6.0, 12.0, 18.0, 24.0]
    assert captured["out"]["missed_ticks"] == 10  # two slots skipped after each of the five ticks
    capsys.readouterr()


def test_the_meter_reads_cpu_and_ram_of_a_child_by_pid_and_none_once_it_is_gone():
    if os.name != "nt":
        pytest.skip("the meter is Windows only")
    # the child prints its own pid: the venv's python.exe is a launcher that runs the interpreter as ITS child
    code = "import os, time\nx = b'x' * (30 * 1024 * 1024)\nprint(os.getpid(), flush=True)\nwhile True: sum(range(10000)); time.sleep(0.001)"
    proc = children.spawn([PY, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        meter = soak.open_meter(int(proc.stdout.readline()))
        assert meter is not None
        assert wait_until(lambda: (meter.sample() or (0, 0))[1] > 25, timeout=20)
        first = meter.sample()
        time.sleep(0.5)
        second = meter.sample()
        assert second[0] >= first[0] and second[1] > 25
        kill_tree(proc)
        proc.wait(timeout=10)
        assert meter.sample() is None
        meter.close()
    finally:
        kill_tree(proc)
        proc.stdout.close()
    assert soak.open_meter(None) is None and soak.open_meter(True) is None and soak.open_meter(-5) is None


def test_the_command_line_refuses_a_non_loopback_api_and_a_missing_secret(tmp_path):
    result = children.run([PY, TOOL, "--api", "http://192.0.2.1:8000", "--minutes", "0.01"], capture_output=True, text=True, timeout=60)
    assert result.returncode == 2 and "--api must be" in result.stderr
    result = children.run([PY, TOOL, "--secret-dir", str(tmp_path / "none"), "--minutes", "0.01"], capture_output=True, text=True,
                          timeout=60)
    assert result.returncode == 2 and "no app secret" in result.stderr and str(tmp_path) not in result.stderr


@pytest.fixture
def impostor():
    """A listener that answers every request at once without a proof (a refused connect takes ~2 s on Windows, which
    would leave too few ticks in a short run): its answers must count as unverified, never as data."""
    class Quiet(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


# --- the API side, on the demo server ---------------------------------------------------------------------------------------
@pytest.fixture
def demo_server(tmp_path):
    temp = tmp_path / "temp"
    temp.mkdir()
    port = free_port()
    env = {**os.environ, "DASHBOARD_PORT": str(port), "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
    env.pop("DEMO_SCENARIO", None)
    err = open(tmp_path / "demo-err.txt", "wb")
    proc = children.spawn([PY, str(ROOT / "tools" / "demo_server.py"), "--exit-on-stdin-eof"], cwd=tmp_path, env=env,
                          stdin=subprocess.PIPE, stdout=err, stderr=err,
                          creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))

    def answering():
        state, _, _ = soak.api_get(f"http://127.0.0.1:{port}", api.DEMO_KEY, "/api/agents/health")
        return state == "ok"

    try:
        assert wait_until(answering, timeout=60, interval=0.2), (tmp_path / "demo-err.txt").read_text(errors="replace")[-400:]
        yield port
    finally:
        try:
            proc.stdin.close()
            proc.wait(timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            pass
        kill_tree(proc)
        err.close()


def test_on_the_demo_server_every_answer_is_verified_and_the_output_holds_no_name_title_or_id(demo_server, impostor, tmp_path):
    base = f"http://127.0.0.1:{demo_server}"
    out = tmp_path / "soak.json"
    result = children.run([PY, TOOL, "--demo", "--api", base, "--collector-port", str(impostor), "--minutes", "0.1",
                           "--interval", "1", "--out", str(out)], capture_output=True, text=True, timeout=120)
    summary = json.loads(out.read_text(encoding="utf-8"))
    assert result.returncode == 1  # the demo runs no collector (a stand-in answers without a proof): that check fails
    ticks = summary["ticks"]
    assert ticks >= 5
    for name in ("health", "live", "attention", "usage"):
        assert summary["answers"][name]["ok"] == ticks, summary["answers"][name]
    assert summary["checks"] == {"every_answer_verified_and_ok": True, "collector_answered_every_tick": False,
                                 "ram_under_budget": False}
    assert summary["collector"]["signed_health"] == {"unverified": ticks} and not summary["collector"]["pid_sampled"]
    assert summary["ingest_during_soak"] is None and summary["channel_during_soak"] is None
    assert sum(summary["runs_by_status"]["max"].values()) > 0  # the demo board has runs
    assert summary["attention_items"]["max"] >= 1
    # B9a Part E: the stage 4 counts on the demo (its pipelines and family make a tree; launches read on tick 1 at least)
    s4 = summary["stage4"]
    assert s4["launches"]["answers"]["ok"] >= 1 and s4["launches"]["answers"]["ok"] < ticks  # less often than the rest
    assert s4["launches"]["by_status"] is not None and s4["launches"]["requests_open"] is not None
    assert s4["tree"]["nodes"]["max"] > 0 and s4["tree"]["edges"]["max"] > 0 and s4["tree"]["pipelines"]["max"] >= 1
    assert s4["health"]["shadow_errors"] is not None and s4["health"]["catch_up_give_ups"] is not None
    # nothing private: no demo project name, title or label hash, and no run id the demo serves
    _, board, _ = soak.api_get(base, api.DEMO_KEY, "/api/agents/live?privacy=off")
    ids = {run["run_id"] for group in board["groups"] for run in group["runs"]} | {r["run_id"] for r in board["older"]}
    text = result.stdout + result.stderr + out.read_text(encoding="utf-8")
    forbidden = [*da.DEMO_PROJECTS, *da.DEMO_TITLES, *da.DEMO_HASHES, *ids]
    assert ids and not [word for word in forbidden if word in text]


def test_a_wrong_key_on_the_demo_server_is_counted_as_unverified_or_refused_never_as_data(demo_server, tmp_path):
    base = f"http://127.0.0.1:{demo_server}"
    run = soak.Soak(base=base, key=bytes(32), collector_port=free_port(), pid=None, settle_s=30)
    run.tick()
    summary = run.summary(0.01, 1.0)
    for name in ("health", "live", "attention", "usage"):
        assert summary["answers"][name]["ok"] == 0 and summary["answers"][name]["unverified"] == 1
    assert summary["runs_by_status"] == {"last": {}, "max": {}} and summary["attention_items"] is None


# --- the collector side, on a temporary collector ---------------------------------------------------------------------------
def test_on_a_temporary_collector_the_pid_is_sampled_and_hook_counts_are_reported(tmp_path, impostor):
    port = free_port()
    proc = a2.start_collector(tmp_path, port=port)
    try:
        secret, token = tmp_path / "mc" / "app-secret", tmp_path / "mc" / "ingest-token"
        assert a2.wait_for(lambda: secret.exists() and token.exists(), timeout=30)
        app_key = bytes.fromhex(secret.read_text(encoding="ascii").strip())
        ingest_key = bytes.fromhex(token.read_text(encoding="ascii").strip())
        assert a2.wait_for(lambda: soak.collector_health(app_key, port)[0] == "ok", timeout=30)
        out = tmp_path / "soak.json"
        # server.py is not running here: the stand-in listener answers in its place
        tool = children.spawn([PY, TOOL, "--secret-dir", str(tmp_path / "mc"), "--collector-port", str(port), "--api",
                               f"http://127.0.0.1:{impostor}", "--minutes", "0.12", "--interval", "1",
                               "--out", str(out)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            time.sleep(2.5)
            for event in ("SessionStart", "PreToolUse", "PostToolUse"):
                assert a5.post_ingest(port, a5.payload(event, a5.SESSION_UNKNOWN), key=ingest_key)[0] == 200
            a5.post_ingest(port, a5.payload("Stop", a5.SESSION_UNKNOWN), key=bytes(32))  # a bad signature: rejected
            printed, _ = tool.communicate(timeout=90)
        finally:
            kill_tree(tool)
        summary = json.loads(out.read_text(encoding="utf-8"))
        ticks = summary["ticks"]
        assert tool.returncode == 1  # the stand-in's answers carry no proof: unverified, never data
        assert summary["collector"]["signed_health"] == {"ok": ticks} and summary["checks"]["collector_answered_every_tick"]
        assert summary["collector"]["pid_sampled"] and summary["collector"]["pid_changes"] == 0
        assert 5 < summary["collector"]["ram_mb"]["max"] < soak.RAM_BUDGET_MB and summary["checks"]["ram_under_budget"]
        assert summary["collector"]["cpu_pct_one_core"]["avg"] is not None
        assert all(summary["answers"][name]["unverified"] == ticks for name in ("health", "live", "attention", "usage"))
        assert summary["runs_by_status"] == {"last": {}, "max": {}} and summary["attention_items"] is None
        ingest = summary["ingest_during_soak"]
        assert ingest["accepted"] == {"PostToolUse": 1, "PreToolUse": 1, "SessionStart": 1}
        assert ingest["rejected"] == {} and sum(ingest["claims"].values()) == 3
        assert summary["channel_during_soak"]["auth_failures"] == 1  # the bad signature, refused by the channel
        assert summary["status_change_after_hook_s"]["hooks_seen"] >= 1
        assert a5.SESSION_UNKNOWN not in printed + out.read_text(encoding="utf-8")
        assert a5.CANARY_WORD not in printed + out.read_text(encoding="utf-8")
    finally:
        a2.stop(proc)


# --- stage 4 (B9a Part E): launches, requests, the tree and the view's counts; informational only --------------------------
def test_the_stage_4_helpers_count_and_fold_odd_labels():
    launches = {"launches": [{"status": "running"}, {"status": "ended"}, {"status": "ended"}, {"status": "a path/x"}, "junk"],
                "requests": [{"id": "a"}, {"id": "b"}]}
    assert soak.launches_by_status(launches) == {"running": 1, "ended": 2, "other": 1}
    assert soak.launches_by_status(None) == {} and soak.launches_by_status({"launches": None}) == {}
    assert soak.requests_open(launches) == 2 and soak.requests_open({}) is None and soak.requests_open(None) is None
    tree = {"nodes": [{"run_id": "x"}, {"run_id": "y"}, {"run_id": "z"}, "junk"],
            "edges": [{"kind": "subagent"}, {"kind": "pipeline_next"}, {"kind": "pipeline_next"}, {"kind": "Proj Orion!"}],
            "pipelines": [{"id": "p"}], "cut": {"left_out": 4, "cycles": True}}
    assert soak.tree_counts({"tree": tree}) == {"nodes": 3, "edges": 4, "pipelines": 1, "left_out": 4, "cycles": 0,
                                                "edges_by_kind": {"subagent": 1, "pipeline_next": 2, "other": 1}}
    assert soak.tree_counts({}) is None and soak.tree_counts(None) is None and soak.tree_counts({"tree": []}) is None
    gauge = soak.Gauge()
    for value in (3, -1, "4", 7, 10 ** 13, 2, True):  # (the bool last: it must not become the last value)
        gauge.add(value)
    assert gauge.summary() == {"first": 3, "last": 2, "max": 7} and soak.Gauge().summary() is None


def test_launches_are_read_every_nth_tick_and_the_stage_4_fields_never_change_the_checks(monkeypatch):
    secret = "DemoProject Orion"
    run_id = "0a1b2c3d-0000-4000-8000-0000000000aa"
    answers = {
        "/api/agents/health": {"collector": "running", "shadow_errors": 0, "catch_up_give_ups": 1},
        "/api/agents/live": {"groups": [], "older": [], "tree": {
            "nodes": [{"run_id": run_id, "project": secret}], "edges": [{"from": run_id, "to": run_id, "kind": "resume"}],
            "pipelines": [], "cut": {"left_out": 0, "cycles": 1}}},
        "/api/agents/attention": {"count": 0, "items": [], "alerts": []},
        "/api/agents/usage": {},
    }
    asked = []

    def fake_get(base, key, path):
        asked.append(path.split("?")[0])
        if path.startswith(soak.LAUNCHES):
            return "down", None, 30.0  # informational: a launches read that fails never fails the soak
        return "ok", answers[path.split("?")[0]], 5.0

    monkeypatch.setattr(soak, "api_get", fake_get)
    monkeypatch.setattr(soak, "collector_health",
                        lambda key, port: (asked.append("collector"), ("ok", {"pid": 4, "ingest": {}}))[1])
    monkeypatch.setattr(soak.Soak, "_sample", lambda self, pid: self.ram_mb.append(10.0))
    run = soak.Soak(base="http://127.0.0.1:1", key=b"k" * 32, collector_port=1, pid=None, settle_s=30, launches_every=3)
    run.tick()
    # (B9a fix round L1) the launches read comes last: never between the board read and the collector's (hook timing)
    assert asked[-1] == soak.LAUNCHES and asked.index("collector") < asked.index(soak.LAUNCHES)
    for _ in range(6):
        run.tick()
    out = run.summary(0.1, 2.0)
    assert asked.count(soak.LAUNCHES) == 3  # ticks 1, 4 and 7
    assert out["stage4"]["launches"]["answers"]["down"] == 3 and out["stage4"]["launches"]["answers"]["ms"]["n"] == 3
    assert out["stage4"]["launches"]["by_status"] is None and out["stage4"]["launches"]["requests_open"] is None
    assert out["stage4"]["tree"]["nodes"] == {"first": 1, "last": 1, "max": 1}
    assert out["stage4"]["tree"]["cycles"]["last"] == 1 and out["stage4"]["tree"]["edges_by_kind"]["last"] == {"resume": 1}
    assert out["stage4"]["health"] == {"shadow_errors": {"first": 0, "last": 0, "max": 0},
                                       "catch_up_give_ups": {"first": 1, "last": 1, "max": 1}}
    assert out["passed"] and set(out["checks"]) == {"every_answer_verified_and_ok", "collector_answered_every_tick",
                                                    "ram_under_budget"}
    text = json.dumps(out) + soak.render(out)
    assert secret not in text and run_id not in text and "launches   ok 0" in text


def test_the_launches_interval_comes_from_seconds_and_is_at_least_every_tick(monkeypatch):
    made = []

    def no_soak(**kw):
        made.append(kw)
        raise SystemExit(0)  # stop before any tick

    monkeypatch.setattr(soak, "Soak", no_soak)
    for argv, every in ((["--interval", "2"], 8), (["--interval", "2", "--launches-every-s", "1"], 1),
                        (["--interval", "5", "--launches-every-s", "60"], 12)):
        with pytest.raises(SystemExit):
            soak.main(["--demo", "--api", "http://127.0.0.1:1", *argv])
        assert made[-1]["launches_every"] == every
    with pytest.raises(SystemExit) as refused:
        soak.main(["--demo", "--api", "http://127.0.0.1:1", "--launches-every-s", "0"])
    assert refused.value.code == 2 and len(made) == 3


def test_a_ctrl_c_mid_tick_is_judged_by_what_it_recorded_and_a_real_failure_still_fails(monkeypatch):
    """The user's stage 4 soak stopped with Ctrl+C: 1125 ticks, 1124 ok, and both checks said FAIL only because the cut
    tick recorded nothing after the cut. A cut tick is now 'partial'; a down answer in any tick still fails."""
    answers = {"/api/agents/health": {"collector": "running"}, "/api/agents/live": {"groups": [], "older": []},
               "/api/agents/attention": {"count": 0, "alerts": []}, "/api/agents/usage": {"windows": {}},
               "/api/agents/launches": {"launches": [], "requests": []}}
    state = {"cut_after": None, "calls": 0, "down": False}

    def fake_get(base, key, path):
        state["calls"] += 1
        if state["cut_after"] is not None and state["calls"] > state["cut_after"]:
            raise KeyboardInterrupt
        return ("down", None, 2000.0) if state["down"] else ("ok", answers[path.split("?")[0]], 10.0)

    monkeypatch.setattr(soak, "api_get", fake_get)
    monkeypatch.setattr(soak, "collector_health", lambda key, port: ("ok", {"pid": None}))
    run = soak.Soak(base="http://127.0.0.1:1", key=b"k" * 32, collector_port=1, pid=None, settle_s=30)
    run.tick()
    run.tick()
    state["cut_after"], state["calls"] = 2, 0  # the third tick: two answers, then Ctrl+C
    with pytest.raises(KeyboardInterrupt):
        run.tick()
    out = run.summary(0.1, 2.0)
    assert out["ticks"] == 3 and out["partial_ticks"] == 1
    assert out["checks"]["every_answer_verified_and_ok"] and out["checks"]["collector_answered_every_tick"]

    state["cut_after"], state["down"] = None, True  # a real failure in a finished tick
    run.tick()
    out = run.summary(0.1, 2.0)
    assert out["partial_ticks"] == 1 and not out["checks"]["every_answer_verified_and_ok"]
