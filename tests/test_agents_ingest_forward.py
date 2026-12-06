"""Stage 3 A5: the hook forwarder (hook_forward.py) as Claude Code runs it (a subprocess with a payload on stdin): it fails open and fast,
prints nothing, never exits non-zero, and sends only allowlisted metadata. Plus the collector end to end with the ingest
route, on synthetic payloads and temp folders only (stopped by its own pid)."""

import json
import os
import socket
import subprocess

import children
import sys
import time

import agents_a2_fixtures as a2
import agents_a5_fixtures as a5
import pytest

from core.agents import channel, hook_forward, hook_ingest
from core.agents.store import StoreReader

PY = a2.PY  # the base interpreter: what the installed hook command runs
DOWN_BOUND_S = 1.5  # collector down: the whole hook process, Python start-up included
HUNG_BOUND_S = 2.0  # a listener that never answers: the watchdog (1.2 s) plus start-up; below the entry's 2 s timeout


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run_hook(forwarder, stdin: bytes, port: int, *, timeout=10):
    started = time.monotonic()
    result = children.run([PY, "-I", "-S", str(forwarder), hook_forward.MARKER, "--port", str(port)], input=stdin,
                            capture_output=True, timeout=timeout)
    return result, time.monotonic() - started


def test_collector_down_the_hook_exits_0_fast_and_silent(tmp_path):
    forwarder = a5.install_forwarder(tmp_path / "mc")
    port = free_port()  # nothing listens
    for event in ("SessionStart", "PreToolUse", "PermissionRequest", "Stop"):
        result, elapsed = run_hook(forwarder, json.dumps(a5.payload(event)).encode(), port)
        assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
        assert elapsed < DOWN_BOUND_S, f"{event}: {elapsed:.2f} s"


def test_a_listener_that_never_answers_can_not_hold_the_hook(tmp_path):
    forwarder = a5.install_forwarder(tmp_path / "mc")
    with socket.socket() as squat:  # accepts connections (backlog) and never reads or answers
        squat.bind(("127.0.0.1", 0))
        squat.listen(8)
        result, elapsed = run_hook(forwarder, json.dumps(a5.payload("PreToolUse")).encode(), squat.getsockname()[1])
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
    assert elapsed < HUNG_BOUND_S, f"{elapsed:.2f} s"


def test_a_stdin_that_never_closes_is_cut_by_the_watchdog(tmp_path):
    forwarder = a5.install_forwarder(tmp_path / "mc")
    started = time.monotonic()
    proc = children.spawn([PY, "-I", "-S", str(forwarder), hook_forward.MARKER, "--port", str(free_port())],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        proc.stdin.write(b'{"hook_event_name": "Stop"')  # never finished, never closed
        proc.stdin.flush()
        code = proc.wait(timeout=10)
        elapsed = time.monotonic() - started
    finally:
        if proc.poll() is None:
            children.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
    assert code == 0 and elapsed < HUNG_BOUND_S, f"{elapsed:.2f} s"


@pytest.mark.parametrize("stdin", [b"", b"not json", b"[1,2]", json.dumps({"hook_event_name": "UserPromptSubmit",
                                                                            "prompt": "CANARY"}).encode(),
                                   b"\xff\xfe\x00garbage"])
def test_garbage_or_unlisted_input_exits_0_silently(tmp_path, stdin):
    forwarder = a5.install_forwarder(tmp_path / "mc")
    result, elapsed = run_hook(forwarder, stdin, free_port())
    assert result.returncode == 0 and result.stdout == b"" and result.stderr == b"" and elapsed < DOWN_BOUND_S


def test_no_token_file_exits_0_and_sends_nothing(tmp_path):
    h = a5.Harness(tmp_path / "h")
    try:
        forwarder = a5.install_forwarder(tmp_path / "mc", key=None)
        result, _ = run_hook(forwarder, json.dumps(a5.payload("Stop")).encode(), h.port)
        assert result.returncode == 0
        assert h.server.counters.snapshot()["requests"] == 0
    finally:
        h.close()


def test_through_the_forwarder_only_metadata_arrives(tmp_path):
    h = a5.Harness(tmp_path / "h")
    try:
        forwarder = a5.install_forwarder(tmp_path / "mc")
        huge = a5.payload("PostToolUse", tool_response={"stdout": "CANARY-HUGE " * 400_000})  # about 5 MB on stdin
        for body in [a5.payload(e) for e in hook_ingest.HOOK_EVENTS] + [huge]:
            result, elapsed = run_hook(forwarder, json.dumps(body).encode(), h.port)
            assert result.returncode == 0 and result.stdout == b"" and elapsed < DOWN_BOUND_S + 1.0
        h.pump()
        assert sum(h.collector.ingest.accepted.values()) == len(hook_ingest.HOOK_EVENTS) + 1
        assert a5.CANARY_WORD not in a5.raw_store_text(tmp_path / "h") + json.dumps(h.collector.health())
        assert {e["type"] for e in h.hook_events()} >= {"tool.started", "tool.ended", "run.status", "run.ended",
                                                         "error", "run.started"}
        assert h.collector.ingest.dropped_fields > 0  # counted by the forwarder (mc_dropped), added up here
    finally:
        h.close()


def test_the_port_comes_only_from_the_installed_command():
    assert hook_forward.port_from(["f", hook_forward.MARKER]) == 8766
    assert hook_forward.port_from(["f", hook_forward.MARKER, "--port", "9100"]) == 9100
    assert hook_forward.port_from(["f", "--port", "80"]) == 8766  # out of range: the default
    assert hook_forward.port_from(["f", "--port", "９１００"]) == 8766  # non-ASCII digits


def test_the_hook_environment_can_not_move_the_port(tmp_path):
    # review S6: an agent's shell could set MC_COLLECTOR_PORT and point the hooks (session ids, tool names) elsewhere
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    listener.settimeout(0.1)
    try:
        forwarder = a5.install_forwarder(tmp_path / "mc")
        env = {**os.environ, "MC_COLLECTOR_PORT": str(listener.getsockname()[1])}
        result = children.run([sys.executable, "-I", "-S", str(forwarder), hook_forward.MARKER, "--port", "1025"],
                                input=json.dumps(a5.payload("Stop")).encode(), capture_output=True, env=env, timeout=10)
        assert result.returncode == 0
        with pytest.raises(socket.timeout):
            listener.accept()[0].close()  # nothing connected to the environment's port
    finally:
        listener.close()


def test_the_self_test_parses_slims_and_signs_without_the_network(tmp_path):
    forwarder = a5.install_forwarder(tmp_path / "mc")
    run = lambda: children.run([sys.executable, "-I", "-S", str(forwarder), "--self-test"], stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=10)
    result = run()
    assert result.returncode == 0 and result.stdout.strip() == b"self-test ok" and result.stderr == b""
    (tmp_path / "mc" / "ingest-token").unlink()
    result = run()
    assert result.returncode == 1 and b"ingest token" in result.stdout
    assert hook_forward.self_test(str(tmp_path / "nowhere")) == "the ingest token is missing or unreadable"


# --- the collector end to end -----------------------------------------------------------------------------------------------
def _health(port, key):
    try:
        status, hdrs, body, auth = a5.signed(port, key, "GET", "/health")
    except OSError:
        return None
    if status != 200 or not channel.verify_response(key, auth, status, body, hdrs.get("x-mc-auth-response")):
        return None
    return json.loads(body)


def test_end_to_end_the_collector_creates_the_token_and_stores_hook_claims(tmp_path):
    port = free_port()
    proc = a2.start_collector(tmp_path, port=port)
    try:
        token = tmp_path / "mc" / "ingest-token"
        assert a2.wait_for(lambda: token.exists() and (tmp_path / "mc" / "app-secret").exists(), timeout=30)
        app_key = bytes.fromhex((tmp_path / "mc" / "app-secret").read_text(encoding="ascii").strip())
        ingest_key = bytes.fromhex(token.read_text(encoding="ascii").strip())
        assert app_key != ingest_key and len(ingest_key) == 32
        assert a2.wait_for(lambda: _health(port, app_key), timeout=30)
        forwarder = a5.install_forwarder(tmp_path / "mc", key=None)  # the collector's own token stays
        for event in ("SessionStart", "PreToolUse", "Notification", "PostToolUse", "Stop"):
            result, _ = run_hook(forwarder, json.dumps(a5.payload(event, a5.SESSION_UNKNOWN)).encode(), port)
            assert result.returncode == 0
        # wait until all five were applied (an observation can build more than one event, so the event count
        # alone can pass before the last claim is counted)
        def applied():
            d = _health(port, app_key)
            return d and sum(d["ingest"]["claims"].values()) >= 5 and d["ingest"]["queued"] == 0 and d
        detail = a2.wait_for(applied, timeout=20)
        assert detail, f"the hook events did not reach the store: {_health(port, app_key)}"
        ingest = detail["ingest"]
        assert ingest["accepted"]["PreToolUse"] == 1 and ingest["claims"]["unknown"] == 5
        assert detail["attention"] == 0  # flagged claims never raise attention
        assert a5.CANARY_WORD not in json.dumps(detail)
        # the ingest token can't stop it; the app secret can
        assert a5.signed(port, ingest_key, "POST", "/shutdown", {})[0] == 401
        assert a5.signed(port, app_key, "POST", "/shutdown", {})[0] == 200
        proc.wait(timeout=20)
        assert proc.returncode == 0
    finally:
        a2.stop(proc)
    reader = StoreReader.open(tmp_path / "mc" / "agents" / "events.sqlite3")
    try:
        events = [e for _s, e in reader.events(limit=100000) if e["source"]["auth"] == "hook-token:claude"]
    finally:
        reader.close()
    assert len(events) >= 5 and {e["source"]["claim"] for e in events} == {"unknown"}
    log = (tmp_path / "mc" / "agents" / "collector.log").read_text(encoding="utf-8")
    assert a5.CANARY_WORD not in log and a5.SESSION_UNKNOWN not in log
