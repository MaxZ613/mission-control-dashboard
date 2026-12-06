"""P7: `python server.py` end to end. The real __main__ block runs in a subprocess, with no network and no real files.

The runner script (written to tmp_path) puts the repo on sys.path, replaces the fetchers and paths on their modules
BEFORE server.py is imported, counts how many FastAPI apps get built, and runs server.py with runpy as __main__.
The deadline files are never touched: the only thing the app does with them here is /api/health's read_deadlines(),
which the runner replaces (and read_archive / prune_expired raise). Child processes do not run the conftest audit
hook, so the runner installs its OWN fail-closed one: any open() of a real project file (the deadline files,
gcp-key.json, the real pipeline.log) ends the child with exit code 97 and a message. test_the_runners_guard_fires...
proves the guard works.
"""

import asyncio
import json
import os
import re
import runpy
import signal
import socket
import subprocess
import sys
import time

import children
import pytest
from helpers import CTRL_BREAK_EXIT_CODE, ROOT, kill_tree, make_app, wait_until

import server

EXIT_LIMIT_S = 5
EVENT = re.compile(r"event: (\w+)\nid: (\d+)\ndata: ", re.M)

RUNNER = """
import sys
sys.path.insert(0, {root!r})
import fastapi
import core.deadlines, core.finance, core.hn, core.news, core.pipeline_log, core.system, core.weather
from pathlib import Path
import os

TMP = Path({tmp!r})
# --- fail closed: this child must never open a real project file (the conftest audit hook does not run in a child)
REAL = {{str(p.resolve()).lower() for p in (Path({root!r}) / "deadlines.txt", Path({root!r}) / "deadlines_archive.txt",
                                           Path({root!r}) / "gcp-key.json", core.pipeline_log.PIPELINE_LOG_PATH)}}
PROBE = os.environ.get("RUNNER_PROBE_OPEN")  # the guard's own test: a decoy that stands in for a real file
if PROBE:
    REAL.add(str(Path(PROBE).resolve()).lower())

def guard(event, args):
    if event == "open" and args and not isinstance(args[0], int):
        try:
            raw = os.fsdecode(args[0])
        except Exception:
            return  # not a path at all (nothing to compare)
        try:
            name = str(Path(raw).resolve()).lower()
        except Exception:  # cannot resolve: compare the name as given and its absolute form instead of letting it through
            name = os.path.abspath(raw).lower() if raw else raw
        if name in REAL or raw.lower() in REAL:
            sys.stderr.write("REAL FILE GUARD: the runner tried to open a real project file\\n")
            sys.stderr.flush()
            os._exit(97)

sys.addaudithook(guard)
if PROBE:
    open(PROBE).read()
    print("NOT BLOCKED")
    sys.exit(1)

def forbidden(*args, **kwargs):
    raise AssertionError("the deadline archive and prune are never used by this runner")

core.deadlines.read_archive = forbidden
core.deadlines.prune_expired = forbidden
builds = TMP / "builds.txt"
real_init = fastapi.FastAPI.__init__

def counting_init(self, *args, **kwargs):  # every app that gets built is one line
    with open(builds, "a") as handle:
        handle.write("app\\n")
    real_init(self, *args, **kwargs)

fastapi.FastAPI.__init__ = counting_init

core.weather.get_weather = lambda *args: {{"temperature": 1.0, "windspeed": 2.0, "condition_text": "FAKE", "weathercode": None, "source": "FAKE"}}
core.finance.get_finance = lambda *args: {{"tickers": {{}}, "errors": {{"VOO": "fake"}}}}
core.hn.get_hn = lambda: {{"stories": []}}
core.news.get_news = lambda: {{"headlines": [], "source": "FAKE"}}
core.deadlines.read_deadlines = lambda path, now: {{"file_found": False}}  # /api/health: never the real deadline file
core.pipeline_log.PIPELINE_LOG_PATH = TMP / "pipeline.log"

class FakeSampler:
    def sample(self):
        return {{"cpu_pct": 1.0, "ram_pct": 2.0, "disk_pct": 3.0, "disk_path": "C:\\\\",
                "net": {{"recv_bps": 0.0, "sent_bps": 0.0}}, "disk_io": {{"read_bps": 0.0, "write_bps": 0.0}}}}

core.system.SystemSampler = FakeSampler
import runpy
runpy.run_path({server!r}, run_name="__main__")
"""


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Child:
    def __init__(self, tmp_path, args=(), stdin=None, **env):
        self.tmp = tmp_path
        self.port = free_port()
        (tmp_path / "runner.py").write_text(RUNNER.format(root=str(ROOT), tmp=str(tmp_path), server=str(ROOT / "server.py")), encoding="utf-8")
        child_env = {**os.environ, "DASHBOARD_PORT": str(self.port), "DASHBOARD_SETTINGS_PATH": str(tmp_path / "settings.json"), **{k: str(v) for k, v in env.items()}}
        child_env.pop("DASHBOARD_V2_PRUNE", None)
        child_env = {k: v for k, v in child_env.items() if v is not None}
        self.out, self.err = open(tmp_path / "out.txt", "wb"), open(tmp_path / "err.txt", "wb")
        self.proc = children.spawn([sys.executable, str(tmp_path / "runner.py"), *args], cwd=tmp_path, env=child_env, stdin=stdin,
                                   stdout=self.out, stderr=self.err, creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        self.family = [self.proc.pid]  # this process and, once `remember_family` ran, everything it started (the venv launcher's child)

    def get(self, path):
        import urllib.request

        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as response:
            return json.loads(response.read())

    def answering(self):
        try:
            return self.get("/api/health")["status"] == "ok"
        except OSError:
            return False

    def log(self):
        self.err.flush()
        return (self.tmp / "err.txt").read_text(encoding="utf-8", errors="replace")

    def builds(self):
        path = self.tmp / "builds.txt"
        return path.read_text().count("app") if path.exists() else 0

    def remember_family(self):
        import psutil

        self.family = [self.proc.pid] + [p.pid for p in psutil.Process(self.proc.pid).children(recursive=True)]

    def close(self):
        kill_tree(self.proc)  # the launcher AND its child, by PID, whatever the test did (also after a failure)
        self.out.close()
        self.err.close()


@pytest.fixture
def child(tmp_path):
    started = []

    def start(args=(), stdin=None, **env):
        started.append(Child(tmp_path, args, stdin, **env))
        return started[-1]

    yield start
    for each in started:
        each.close()


def test_python_server_py_serves_streams_builds_one_app_and_exits_within_the_bound_on_ctrl_break(child, tmp_path):
    c = child()
    assert wait_until(c.answering, timeout=60), "the server did not answer: " + c.log()[-400:]
    sock = socket.create_connection(("127.0.0.1", c.port), timeout=5)
    sock.sendall(b"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
    raw = b""
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not {"weather", "hn", "news", "system"} <= {k for k, _ in EVENT.findall(raw.decode("utf-8", "replace"))}:
            sock.settimeout(0.5)
            try:
                raw += sock.recv(65536)
            except (socket.timeout, TimeoutError):
                pass
        events = {key for key, _ in EVENT.findall(raw.decode("utf-8", "replace"))}
        assert {"weather", "hn", "news", "system"} <= events, f"stream events: {sorted(events)}"
        assert c.get("/api/health")["stream"]["subscribers"] == 1
        import urllib.error
        import urllib.request

        forged = urllib.request.Request(f"http://127.0.0.1:{c.port}/api/health", headers={"Host": "attacker.example"})
        with pytest.raises(urllib.error.HTTPError) as refused:  # a rebinding page's Host never reaches a route (H1)
            urllib.request.urlopen(forged, timeout=5)
        try:
            assert refused.value.code == 400 and json.loads(refused.value.read()) == {"detail": {"message": "host not allowed", "error": "bad host"}}
        finally:
            refused.value.close()
        assert c.builds() == 1  # one app, not the two that uvicorn.run("server:app") builds
        began = time.monotonic()
        c.proc.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
        c.proc.wait(timeout=EXIT_LIMIT_S + 10)
        seconds = time.monotonic() - began
    finally:
        sock.close()
    log = c.log()
    assert seconds < EXIT_LIMIT_S, f"exit took {seconds:.1f}s"
    assert "Application shutdown complete." in log and "traceback" not in log.lower()
    assert c.proc.returncode == CTRL_BREAK_EXIT_CODE  # the same code test_stream_process.py expects (3 on Windows)


def test_the_removed_gcp_route_is_an_ordinary_404_and_no_real_file_is_involved(child, tmp_path):
    # Widget improvements W0 (2026-11-22): the GCP usage source is gone from `python server.py` too.
    import urllib.error
    import urllib.request

    c = child()
    assert wait_until(c.answering, timeout=60), c.log()[-400:]
    health = c.get("/api/health")
    assert "gcp" not in health and set(health["caches"]) == {"weather", "finance", "hn", "news", "system", "git"}  # wi-c
    with pytest.raises(urllib.error.HTTPError) as caught:
        urllib.request.urlopen(f"http://127.0.0.1:{c.port}/api/gcp-usage", timeout=5)
    exc = caught.value
    try:
        body = json.loads(exc.read())
    finally:
        exc.close()
    assert exc.code == 404 and body == {"detail": {"message": "Not Found", "error": "not found"}}
    assert not (tmp_path / "gcp-key.json").exists() and not (tmp_path / "pipeline.log").exists()  # read-only: nothing created


@pytest.mark.parametrize("value", ["abc", "0", "65536", "-1", "80.5", " 80", "", "99999999999999999999", "٨٠", "9" * 5000])
def test_an_invalid_dashboard_port_exits_non_zero_with_a_message_and_no_traceback(child, tmp_path, value):
    c = child(DASHBOARD_PORT=value)
    assert c.proc.wait(timeout=60) != 0
    log = c.log()
    assert "DASHBOARD_PORT" in log and "1 to 65535" in log and "traceback" not in log.lower()
    assert value.strip() == "" or value not in log  # the bad value is not echoed back


@pytest.mark.parametrize("raw, expected", [(None, 8000), ("8000", 8000), ("1", 1), ("65535", 65535), ("9123", 9123)])
def test_the_port_comes_from_dashboard_port_and_the_host_is_fixed_to_loopback(monkeypatch, raw, expected):
    calls = []
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: calls.append(kwargs))
    monkeypatch.delenv("DASHBOARD_PORT", raising=False)
    if raw is not None:
        monkeypatch.setenv("DASHBOARD_PORT", raw)
    monkeypatch.setattr(sys, "argv", ["server.py"])  # (pytest's own arguments are not the server's)
    monkeypatch.setenv("DASHBOARD_HOST", "0.0.0.0")  # there is no such setting: it must change nothing
    monkeypatch.setenv("HOST", "0.0.0.0")
    runpy.run_path(str(ROOT / "server.py"), run_name="__main__")
    ((kwargs),) = calls
    assert (kwargs["host"], kwargs["port"]) == ("127.0.0.1", expected) and server.HOST == "127.0.0.1"


def test_kill_tree_stops_the_launcher_and_the_child_it_started_so_no_test_leaves_an_orphan(tmp_path):
    import psutil

    code = ("import subprocess, sys, time; c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)']); "
            "print(c.pid, flush=True); time.sleep(120)")
    parent = children.spawn([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    try:
        grandchild = int(parent.stdout.readline())
        assert psutil.pid_exists(grandchild)
    finally:
        kill_tree(parent)
        parent.stdout.close()
    assert wait_until(lambda: not psutil.pid_exists(grandchild), timeout=10) and parent.poll() is not None


def test_the_runners_guard_fires_when_it_is_told_to_open_a_file_it_treats_as_real(child, tmp_path):
    decoy = tmp_path / "decoy-real-file.txt"
    decoy.write_text("DECOY-CONTENT-NOT-TO-BE-READ")
    c = child(RUNNER_PROBE_OPEN=str(decoy))
    assert c.proc.wait(timeout=60) == 97
    log = c.log()
    assert "REAL FILE GUARD" in log and "traceback" not in log.lower() and "DECOY-CONTENT" not in log
    assert "NOT BLOCKED" not in (tmp_path / "out.txt").read_text(encoding="utf-8", errors="replace")


# --- F0: `python server.py --exit-on-stdin-eof` (the Tauri sidecar's graceful stop) ----------------------------------------

FLAG = "--exit-on-stdin-eof"
STDIN_LINE = "stdin closed: shutting down"


def assert_tree_gone(pids):
    """No process of the child's tree is left (by PID: the venv python.exe is a launcher that starts the real interpreter)."""
    import psutil

    assert wait_until(lambda: not any(psutil.pid_exists(pid) for pid in pids), timeout=10), [pid for pid in pids if psutil.pid_exists(pid)]


def close_stdin_and_time_the_exit(c):
    c.remember_family()
    began = time.monotonic()
    c.proc.stdin.close()
    c.proc.wait(timeout=EXIT_LIMIT_S + 10)
    return time.monotonic() - began


def test_with_the_flag_closing_stdin_stops_the_server_gracefully_with_code_0_and_leaves_no_process(child):
    c = child(args=[FLAG], stdin=subprocess.PIPE)
    assert wait_until(c.answering, timeout=60), c.log()[-400:]
    seconds = close_stdin_and_time_the_exit(c)
    log = c.log()
    assert seconds < EXIT_LIMIT_S and c.proc.returncode == 0, f"{seconds:.1f}s, code {c.proc.returncode}"
    assert STDIN_LINE in log and "INFO" in log.split(STDIN_LINE)[0].splitlines()[-1]  # one INFO line, from the app's own logger
    assert "Application shutdown complete." in log and "traceback" not in log.lower()  # the lifespan ran
    assert_tree_gone(c.family)


def test_with_the_flag_an_open_stream_does_not_hold_the_shutdown_up(child):
    c = child(args=[FLAG], stdin=subprocess.PIPE)
    assert wait_until(c.answering, timeout=60), c.log()[-400:]
    sock = socket.create_connection(("127.0.0.1", c.port), timeout=5)
    try:
        sock.sendall(b"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        raw = b""
        while b"event: system" not in raw:  # connected and reading
            sock.settimeout(10)
            raw += sock.recv(65536)
        assert c.get("/api/health")["stream"]["subscribers"] == 1
        seconds = close_stdin_and_time_the_exit(c)
    finally:
        sock.close()
    assert seconds < EXIT_LIMIT_S and c.proc.returncode == 0
    assert STDIN_LINE in c.log() and "Application shutdown complete." in c.log()
    assert_tree_gone(c.family)


def test_without_the_flag_closing_stdin_does_not_stop_the_server(child):
    c = child(stdin=subprocess.PIPE)
    assert wait_until(c.answering, timeout=60), c.log()[-400:]
    c.proc.stdin.close()
    for _ in range(2):  # twice over about a second: it is still there, and it never read stdin
        time.sleep(0.5)
        assert c.proc.poll() is None and c.answering()
    assert STDIN_LINE not in c.log()


def test_with_the_flag_a_stdin_that_is_already_closed_stops_the_server_at_once(child, tmp_path):
    c = child(args=[FLAG], stdin=subprocess.DEVNULL)  # immediate EOF: a sidecar whose pipe is gone must not live on
    c.proc.wait(timeout=60)
    assert c.proc.returncode == 0 and STDIN_LINE in c.log()
    import psutil  # the tree may be gone before it can be listed: look for any process still running THIS runner script

    marker = str(tmp_path / "runner.py")
    assert wait_until(lambda: not any(marker in " ".join(p.info["cmdline"] or []) for p in psutil.process_iter(["cmdline"])), timeout=10)


def test_with_the_flag_ctrl_break_still_stops_the_server_cleanly_with_stdin_open(child):
    c = child(args=[FLAG], stdin=subprocess.PIPE)
    assert wait_until(c.answering, timeout=60), c.log()[-400:]
    c.remember_family()
    began = time.monotonic()
    c.proc.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
    c.proc.wait(timeout=EXIT_LIMIT_S + 10)
    log = c.log()
    assert time.monotonic() - began < EXIT_LIMIT_S and c.proc.returncode == CTRL_BREAK_EXIT_CODE
    assert "Application shutdown complete." in log and "fatal python error" not in log.lower() and "traceback" not in log.lower()
    c.proc.stdin.close()
    assert_tree_gone(c.family)


def test_an_unknown_argument_exits_non_zero_with_a_usage_message(child):
    c = child(args=["--no-such-flag"])
    assert c.proc.wait(timeout=60) == 2
    log = c.log()
    assert "usage: server.py" in log and "unrecognized arguments" in log and "traceback" not in log.lower()
    assert not c.answering()


def test_the_stdin_watcher_waits_for_eof_ignores_the_data_then_stops_the_server_and_calls_back(caplog):
    import logging
    import threading

    read_end, write_end = os.pipe()
    stopped = threading.Event()
    fake = type("FakeServer", (), {"should_exit": False})()
    caplog.set_level(logging.INFO, logger="server")
    thread = server.watch_stdin(fake, on_eof=stopped.set, fd=read_end)
    try:
        os.write(write_end, b"x" * 20_000)  # data is read and thrown away: no effect
        time.sleep(0.1)
        assert fake.should_exit is False and not stopped.is_set() and thread.daemon
    finally:
        os.close(write_end)
    assert stopped.wait(5) and fake.should_exit is True
    thread.join(5)
    os.close(read_end)
    lines = [r for r in caplog.records if r.getMessage() == STDIN_LINE]
    assert len(lines) == 1 and lines[0].levelname == "INFO" and lines[0].name.startswith("server")


@pytest.mark.parametrize("how", ["bad descriptor", "stdin is None", "stdin is closed"])
def test_the_stdin_watcher_fails_closed_when_stdin_is_not_readable(monkeypatch, how):
    import io

    fake = type("FakeServer", (), {"should_exit": False})()
    if how == "bad descriptor":
        thread = server.watch_stdin(fake, fd=987654)
    else:
        closed = io.StringIO()
        closed.close()
        monkeypatch.setattr(sys, "stdin", None if how == "stdin is None" else closed)
        thread = server.watch_stdin(fake)
    thread.join(5)
    assert fake.should_exit is True


def test_serve_runs_uvicorn_run_without_the_flag_and_an_explicit_server_with_it(monkeypatch):
    import uvicorn

    events = []
    monkeypatch.setattr(uvicorn, "run", lambda application, **kwargs: events.append(("run", application, kwargs)))

    class FakeServer:
        def __init__(self, config):
            events.append(("server", config))

        def run(self):
            events.append(("serve", None))

    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    monkeypatch.setattr(server, "watch_stdin", lambda s, on_eof=None, fd=None: events.append(("watch", on_eof)))
    application = make_app()
    server.serve(application, 8123)
    assert [e[0] for e in events] == ["run"] and events[0][1] is application
    assert (events[0][2]["host"], events[0][2]["port"], events[0][2]["timeout_graceful_shutdown"]) == ("127.0.0.1", 8123, 3)
    events.clear()
    server.serve(application, 8124, exit_on_stdin_eof=True)
    assert [e[0] for e in events] == ["server", "watch", "serve"]  # the watcher starts before the server runs
    config = events[0][1]
    assert (config.app, config.host, config.port, config.timeout_graceful_shutdown) == (application, "127.0.0.1", 8124, 3)
    assert events[1][1] == application.state.hub.close_threadsafe


@pytest.mark.parametrize("argv, expected", [([], False), ([FLAG], True)])
def test_the_command_line_has_one_flag_and_it_is_off_by_default(argv, expected):
    assert server.parse_args(argv).exit_on_stdin_eof is expected
    with pytest.raises(SystemExit) as exited:
        server.parse_args(["--port", "1"])
    assert exited.value.code == 2


def test_closing_the_stream_hub_from_another_thread_is_safe_before_and_after_the_loop_exists():
    hub = server.StreamHub(1.0)
    hub.close_threadsafe()  # no loop attached yet: nothing to do, no error
    assert not hub.closed
    loop = asyncio.new_event_loop()
    hub.attach(loop)
    loop.close()
    hub.close_threadsafe()  # the loop is closed: the RuntimeError is swallowed
    assert not hub.closed


def test_the_main_module_logger_is_configured_so_its_info_lines_are_not_dropped():
    loggers = server.log_config()["loggers"]
    assert {"server", "core", "__main__"} <= set(loggers) and loggers["__main__"]["level"] == "INFO" and "app" in loggers["__main__"]["handlers"]
