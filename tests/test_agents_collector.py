"""Stage 3 A2: the collector process: --once, the channel end to end, single instance, refusals, shutdown, crash safety,
backpressure, two processes, and planted secrets across all three adapters. Every subprocess is stopped by its own handle."""

import contextlib
import importlib.util
import json
import socket
import sqlite3
import threading
import time
import urllib.request
from pathlib import Path

import agents_a2_fixtures as a2
import agents_fixtures as fx
import pytest
from helpers import ROOT

from core.agents import channel, collector, projections, schema, winsec
from core.agents.adapters.claude_registry import ClaudeRegistryAdapter
from core.agents.salt import Salt
from core.agents.store import Store, StoreReader

spec = importlib.util.spec_from_file_location("agents_dry_run_c", ROOT / "tools" / "agents_dry_run.py")
dry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dry)

R1 = schema.make_run_id("claude-code", fx.SESSION)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def store_path(tmp: Path) -> Path:
    return tmp / "mc" / "agents" / "events.sqlite3"


def key_of(tmp: Path) -> bytes:
    return bytes.fromhex((tmp / "mc" / "app-secret").read_text(encoding="ascii").strip())


def call(port, key, method, path, body=None, timeout=10):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method)
    header = None
    if key is not None:
        header = channel.sign_request(key, method, path, data or b"")
        req.add_header("X-MC-Auth", header)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as response:  # noqa: S310 - loopback only
        raw = response.read()
        if header is not None:  # a client trusts an answer only with the server's proof (R2)
            assert channel.verify_response(key, header, response.status, raw, response.headers.get("X-MC-Auth-Response"))
        return response.status, json.loads(raw)


def health(port, key=None):
    try:
        return call(port, key, "GET", "/health", timeout=2)[1]
    except OSError:
        return None


def fixture_tree(tmp: Path, *, alive_pid=None) -> None:
    """All three sources, with canaries everywhere content could be."""
    claude = tmp / "claude"
    fx.build_tree(claude)
    fx.canary_tree(claude)
    a2.write_registry(claude, 900001, fx.SESSION, status="waiting", waiting="permission prompt")  # pid not alive: ended
    data = tmp / "cdata"
    a2.plant_sign_in_files(data)
    a2.write_desktop(data, 1, fx.SESSION)
    a2.write_desktop(data, 2, fx.SESSION2, spawned_from=1, chain=1)


def read_events(path: Path) -> list[dict]:
    with StoreReader.open(path) as reader:
        return list(reader.iter_events())


# --- --once and planted secrets across the three adapters ---------------------------------------------------------------------
def test_once_on_a_fixture_tree_stores_all_sources_and_no_content(tmp_path):
    fixture_tree(tmp_path)
    result = a2.run_collector(tmp_path, "--once", channel=False)
    assert result.returncode == 0, result.stdout
    events = read_events(store_path(tmp_path))
    kinds = {e["source"]["kind"] for e in events}
    assert {"claude.transcript", "claude.registry", "claude.desktop-index"} <= kinds
    assert {e["type"] for e in events} >= {"run.started", "run.status", "run.ended", "run.info", "usage"}
    with contextlib.closing(sqlite3.connect(f"{store_path(tmp_path).as_uri()}?mode=ro", uri=True)) as conn:
        assert dry.check_store_clean(conn) == {"at_sign": 0, "path_separator": 0, "content_fields": 0, "invalid_events": 0}
        dump = "\n".join(str(v) for t in ("events", "cursors", "meta") for row in conn.execute(f"SELECT * FROM {t}")
                         for v in row)
    log = (store_path(tmp_path).parent / collector.LOG_FILE).read_text(encoding="utf-8")
    for marker in a2.ALL_MARKERS + ("FORBIDDEN", "mcp", "Bearer"):
        assert marker not in dump and marker not in log and marker not in result.stdout, marker
    assert "@" not in log and "\\" not in log and "/" not in log
    assert str(tmp_path) not in result.stdout
    for folder in (tmp_path / "mc", store_path(tmp_path).parent):
        winsec.check_private(folder)
    winsec.check_private(tmp_path / "mc" / "app-secret")
    assert not Path(str(store_path(tmp_path)) + "-wal").exists() or Path(str(store_path(tmp_path)) + "-wal").stat().st_size == 0


# --- refusing to start ----------------------------------------------------------------------------------------------------------
def test_a_broad_store_folder_acl_refuses_with_exit_2_and_names_the_check(tmp_path):
    store_path(tmp_path).parent.mkdir(parents=True)  # created by hand under temp: inherits a broad ACL
    result = a2.run_collector(tmp_path, "--once", channel=False)
    assert result.returncode == collector.EXIT_SECURITY
    assert "refusing to start" in result.stdout and "folder ACL check failed" in result.stdout
    assert str(tmp_path) not in result.stdout and not store_path(tmp_path).exists()


def test_a_broad_secret_folder_refuses_with_exit_2(tmp_path):
    (tmp_path / "mc").mkdir()
    result = a2.run_collector(tmp_path, "--once", channel=False)
    assert result.returncode == collector.EXIT_SECURITY and "secret folder ACL" in result.stdout


def test_a_broad_secret_file_acl_refuses_in_process(tmp_path, monkeypatch):
    calls = []

    def check(path):
        calls.append(Path(path).name)
        if Path(path).name == "app-secret":
            raise winsec.NotPrivate("readable by another principal")
    monkeypatch.setattr(winsec, "check_private", check)
    monkeypatch.setattr(winsec, "harden_dir", lambda p: None)
    monkeypatch.setattr(winsec, "harden_file", lambda p: None)
    code = collector.main(["--once", "--no-channel", "--store", str(store_path(tmp_path)), "--secret-dir",
                           str(tmp_path / "mc"), "--claude-dir", str(tmp_path / "claude"),
                           "--claude-data-dir", str(tmp_path / "cdata")], env={"LOCALAPPDATA": str(tmp_path / "lad")})
    assert code == collector.EXIT_SECURITY and "app-secret" in calls and not store_path(tmp_path).exists()


@pytest.mark.parametrize("argv", [["--port", "80"], ["--port", "70000"], ["--store", "x.txt"]])
def test_bad_arguments_exit_2(tmp_path, argv, capsys):
    assert collector.main(argv + ["--no-channel"], env={"LOCALAPPDATA": str(tmp_path)}) == collector.EXIT_SECURITY


def test_a_bad_port_environment_value_exits_2(tmp_path):
    assert collector.main(["--once"], env={"LOCALAPPDATA": str(tmp_path), "MC_COLLECTOR_PORT": "abc"}) == 2
    assert collector.parse_args([], env={"MC_COLLECTOR_PORT": "9001"}).port == 9001
    assert collector.parse_args(["--port", "9002"], env={"MC_COLLECTOR_PORT": "9001"}).port == 9002
    assert collector.parse_args([], env={}).port == channel.DEFAULT_PORT == 8766


def test_the_port_in_use_fails_closed_with_exit_4(tmp_path):
    port = free_port()
    with socket.socket() as squat:
        squat.bind(("127.0.0.1", port))
        squat.listen()
        result = a2.run_collector(tmp_path, "--once", "--start-wait", "0", port=port)
    assert result.returncode == collector.EXIT_PORT and "no fallback port" in result.stdout


def test_a_second_instance_exits_3_and_the_first_keeps_running(tmp_path):
    port = free_port()
    first = a2.start_collector(tmp_path, port=port)
    try:
        assert a2.wait_for(lambda: health(port) == {"ok": True})
        second = a2.run_collector(tmp_path, "--once", "--start-wait", "0", channel=False)
        assert second.returncode == collector.EXIT_INSTANCE and "already running" in second.stdout
        assert first.poll() is None
    finally:
        a2.stop(first)


def test_mutex_names_and_the_file_lock(tmp_path):
    default = Path("C:/Users/someone/AppData/Local/MissionControl/agents/events.sqlite3")
    assert collector.mutex_name(default, default) == collector.MUTEX_BASE == "Local\\MissionControl.AgentsCollector"
    assert collector.mutex_name(Path(str(default).upper()), default) == collector.MUTEX_BASE  # spelling does not matter
    other = collector.mutex_name(tmp_path / "events.sqlite3", default)
    assert other.startswith(collector.MUTEX_BASE + ".") and other != collector.MUTEX_BASE
    first, second = collector.NamedMutex(other + ".t"), collector.NamedMutex(other + ".t")
    assert first.acquire() and not second.acquire()
    first.release()
    assert second.acquire()
    second.release()
    lock1, lock2 = collector.FileLock(tmp_path / "c.lock"), collector.FileLock(tmp_path / "c.lock")
    assert lock1.acquire() and not lock2.acquire()
    lock1.release()
    assert lock2.acquire()
    lock2.release()


# --- the channel end to end, wipe, rebuild, clean shutdown ---------------------------------------------------------------------
def test_channel_end_to_end_and_a_clean_shutdown(tmp_path):
    fixture_tree(tmp_path)
    port = free_port()
    proc = a2.start_collector(tmp_path, port=port)
    try:
        assert a2.wait_for(lambda: health(port) == {"ok": True}, timeout=30)
        key = key_of(tmp_path)
        detail = a2.wait_for(lambda: (h := health(port, key)) and h["store"]["events"] > 0 and
                             h["sources"]["claude.transcript"]["lag_s"] is not None and h, timeout=30)
        assert detail["pid"] == proc.pid and detail["uptime_s"] >= 0
        assert set(detail["sources"]) == {"claude.registry", "claude.transcript", "claude.desktop-index", "antigravity.transcript",
                                          "antigravity.summaries", "claude.usage-ledger"}  # A6/A3d: always registered
        assert detail["sources"]["antigravity.transcript"]["drift"]["source_absent"] >= 1  # no tree: absent, not an error
        assert detail["sources"]["antigravity.transcript"]["errors"] == 0
        text = json.dumps(detail)
        for marker in a2.ALL_MARKERS:
            assert marker not in text
        assert "@" not in text and "\\" not in text and "unknown_types" not in text
        with pytest.raises(urllib.error.HTTPError) as refused:
            call(port, None, "POST", "/wipe", {})
        assert refused.value.code == 401
        refused.value.close()
        status, body = call(port, key, "POST", "/rebuild", {})
        assert status == 200 and body["runs"] > 0
        # 5.2 AS: the app key alone no longer wipes (no Hello key enrolled here: refused, nothing wiped; the gate's own
        # tests, tests/test_hello_gates_as.py, wipe with a valid answer)
        events = health(port, key)["store"]["events"]
        with pytest.raises(urllib.error.HTTPError) as gated:
            call(port, key, "POST", "/wipe", {"include_salt": False})
        assert gated.value.code == 503
        gated.value.close()
        assert health(port, key)["store"]["events"] >= events
        status, _ = call(port, key, "POST", "/shutdown", {})
        assert status == 200
        proc.wait(timeout=20)
        assert proc.returncode == 0
    finally:
        a2.stop(proc)
    wal = Path(str(store_path(tmp_path)) + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0  # checkpointed (TRUNCATE) on the way out
    again = a2.run_collector(tmp_path, "--once", channel=False)  # the mutex and the lock were released
    assert again.returncode == 0, again.stdout


def test_a_hard_kill_leaves_a_consistent_store_and_a_restart_continues(tmp_path):
    fixture_tree(tmp_path)
    port = free_port()
    proc = a2.start_collector(tmp_path, port=port)
    try:
        assert a2.wait_for(lambda: health(port) == {"ok": True}, timeout=30)
        assert a2.wait_for(lambda: store_path(tmp_path).exists() and (r := StoreReader.open(store_path(tmp_path)))
                           and (r.count(), r.close())[0] > 0, timeout=30)
        proc.kill()  # by its own handle
        proc.wait(timeout=10)
    finally:
        a2.stop(proc)
    before = read_events(store_path(tmp_path))
    for event in before:
        schema.validate_event(event)
    again = a2.run_collector(tmp_path, "--once", channel=False)
    assert again.returncode == 0, again.stdout
    after = read_events(store_path(tmp_path))
    assert len(after) >= len(before) and len({e["event_id"] for e in after}) == len(after)


# --- two processes: the collector writes while a reader polls -------------------------------------------------------------------
def test_the_collector_writes_while_another_process_reads(tmp_path):
    claude = tmp_path / "claude"
    a2.write_registry(claude, 900002, fx.SESSION, status="busy")
    port = free_port()
    proc = a2.start_collector(tmp_path, port=port)
    reads, errors = [], []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                r = StoreReader.open(store_path(tmp_path))
                if r is not None:
                    with r:
                        reads.append(r.count())
            except Exception as error:  # noqa: BLE001
                errors.append(type(error).__name__)
            time.sleep(0.02)
    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        assert a2.wait_for(lambda: reads and reads[-1] >= 3, timeout=30)  # started + ended status + run.ended
        fx.write_jsonl(fx.main_path(claude, fx.SESSION2), fx.session_records(fx.SESSION2))
        assert a2.wait_for(lambda: reads[-1] > 10, timeout=30)
    finally:
        stop.set()
        thread.join(timeout=5)
        a2.stop(proc)
    assert errors == [] and reads == sorted(reads)


# --- backpressure: a long backfill does not starve the registry --------------------------------------------------------------
class SlowTranscripts:
    """Stands in for the transcript adapter during a big first backfill: each batch takes 100 ms."""

    def __init__(self, batches=120):
        self.batches = batches
        self.sanitizer = type("S", (), {"other": 0, "hits": 0})()
        self.stats = type("St", (), {"as_counts": lambda self, san=None: {"lines": 0}})()
        self.done = 0

    def poll(self, get_cursor, force_flush=False):
        """Real events (usage across many runs), so the store is written, the tracker grows and snapshots run (R6)."""
        for n in range(self.batches):
            time.sleep(0.1)
            events = []
            for i in range(200):
                run = schema.make_run_id("claude-code", fx.uid(100_000 + n * 200 + i))
                ts = fx.at(n + i / 1000)
                events.append(schema.build_event(
                    "usage", agent_kind="claude-code", native_key=f"msg_{n}_{i}", ts=ts, observed_ts=ts, run_id=run,
                    data={"model": "claude-sonnet-5-5", "input": 1, "output": 1, "cache_read": 0, "cache_write": 0,
                          "cost_basis": "unknown", "billing": "subscription"}, source_kind="claude.transcript",
                    adapter_version="1.0.0"))
            self.done += 1
            yield type("B", (), {"events": events, "cursor": None})()


@pytest.mark.timing_budget  # 5.3 E4 fix 1: load-sensitive; mutation_check leaves it out
def test_status_lags_less_than_3_s_behind_the_registry_during_backfill(tmp_path):
    claude = tmp_path / "claude"
    pid, start = 4242, str(a2.FT0 + 4242)
    a2.write_registry(claude, pid, fx.SESSION, status="busy", status_at=a2.T0_MS + 1000)
    path = tmp_path / "store" / "events.sqlite3"
    slow = SlowTranscripts()
    holder, lags = {}, []

    def run():
        salt = Salt.fixed()
        with Store(path, salt) as store:
            registry = ClaudeRegistryAdapter(claude, salt, liveness=a2.FakeLiveness({pid: start}))
            holder["c"] = c = collector.Collector(store, {"claude.registry": registry, "claude.transcript": slow})
            c.run()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert a2.wait_for(lambda: "c" in holder and slow.done > 3, timeout=10)
        for n, (status, waiting) in enumerate([("waiting", "permission prompt"), ("idle", None), ("busy", None)]):
            a2.write_registry(claude, pid, fx.SESSION, status=status, waiting=waiting, status_at=a2.T0_MS + 5000 + n)
            changed = time.monotonic()
            expected = {"waiting": "waiting_approval", "idle": "idle", "busy": "working"}[status]
            seen = a2.wait_for(lambda: any(e["type"] == "run.status" and e["data"]["status"] == expected
                                           and e["ts"].endswith(f"05.00{n}Z") for e in read_events(path)), timeout=5)
            lags.append(time.monotonic() - changed)
            assert seen
        assert slow.done < slow.batches  # the backfill was still running the whole time
    finally:
        if "c" in holder:
            holder["c"].stop.set()
        thread.join(timeout=15)
    assert max(lags) < 3.0, lags


# --- in-process: commands run on the writer, shutdown answers waiting commands --------------------------------------------------
def test_commands_queued_at_shutdown_are_answered_shutting_down(tmp_path):
    with Store(tmp_path / "s" / "e.sqlite3", Salt.fixed()) as store:
        c = collector.Collector(store, {})
        c.stop.set()
        assert c.submit("wipe").result(timeout=1)[0] == 503
        c.stop.clear()
        future = c.submit("rebuild")
        c.stop.set()
        c.run()
        assert future.result(timeout=1) == (503, {"error": "shutting down"})


def test_the_snapshot_holds_numbers_and_fixed_labels_only(tmp_path):
    fixture_tree(tmp_path)
    salt = Salt.fixed()
    with Store(tmp_path / "s" / "e.sqlite3", salt) as store:
        from core.agents.adapters.claude_desktop_index import ClaudeDesktopIndexAdapter
        from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
        c = collector.Collector(store, {
            "claude.registry": ClaudeRegistryAdapter(tmp_path / "claude", salt),
            "claude.transcript": ClaudeTranscriptAdapter(tmp_path / "claude", salt),
            "claude.desktop-index": ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt)})
        c.run_once()
        snap = c.health()

    def walk(value):
        if isinstance(value, dict):
            for k, v in value.items():
                assert isinstance(k, str) and "\\" not in k and "/" not in k and "@" not in k and " " not in k
                walk(v)
        else:
            assert value is None or isinstance(value, (int, float, bool)) or value is True
    walk(snap)
    assert snap["store"]["events"] > 0 and snap["live"]["working"] == 0
