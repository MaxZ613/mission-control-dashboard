"""The shutdown proof: a real uvicorn process with stream clients connected must exit within 5 s of
Ctrl+Break, without a traceback, and every client must see its stream end.

The server is tests/stream_app.py (fake fetchers, short interval and heartbeat, no network, no real
deadline files). Ctrl+Break goes to the child's own PID only. Every wait is bounded.
"""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request

import children
import pytest
from helpers import CTRL_BREAK_EXIT_CODE, ROOT, kill_tree, wait_until

from server import GRACEFUL_SHUTDOWN_S

EXIT_LIMIT_S = 5
EVENT = re.compile(r"event: (\w+)\nid: (\d+)\ndata: (\{.*\})\n", re.M)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Server:
    def __init__(self, tmp_path, backstop=True, **env):
        self.port = free_port()
        self.log_path = tmp_path / "uvicorn.log"
        self.clients = []
        self._log = open(self.log_path, "wb")
        child_env = {**os.environ, "PYTHONPATH": str(ROOT), **{k: str(v) for k, v in env.items()}}
        child_env.pop("DASHBOARD_V2_PRUNE", None)
        self.child = children.spawn(
            [sys.executable, "-m", "uvicorn", "stream_app:create", "--factory", "--app-dir", str(ROOT / "tests"),
             "--host", "127.0.0.1", "--port", str(self.port),
             *(["--timeout-graceful-shutdown", str(GRACEFUL_SHUTDOWN_S)] if backstop else [])],
            cwd=ROOT, env=child_env, stdout=self._log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        assert wait_until(self.accepting, timeout=15), "the server did not start: " + self.log()[-300:]

    def accepting(self):
        try:
            socket.create_connection(("127.0.0.1", self.port), 0.2).close()
            return True
        except OSError:
            return False

    def health(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/health", timeout=3) as response:
            return json.loads(response.read())

    def connect(self, headers=""):
        client = StreamClient(self.port, headers)
        self.clients.append(client)
        return client

    def log(self):
        self._log.flush()
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def stop(self):
        """Ctrl+Break to this one PID (never by image name). Returns the seconds until it exited, after
        checking the lifespan shutdown ran (the failure a hung exit would hide) and nothing crashed."""
        began = time.monotonic()
        self.child.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
        try:
            self.child.wait(timeout=EXIT_LIMIT_S + 10)
        except subprocess.TimeoutExpired:
            kill_tree(self.child)
            pytest.fail("the server had to be killed: it did not exit after Ctrl+Break")
        seconds = time.monotonic() - began
        log = self.log()
        assert "Application shutdown complete." in log, log[-400:]
        assert self.child.returncode == CTRL_BREAK_EXIT_CODE, self.child.returncode  # the same code test_main_process.py expects
        assert "traceback" not in log.lower(), log[-800:]
        return seconds

    def close(self):
        kill_tree(self.child)  # the launcher and its child (by PID)
        for client in self.clients:
            client.close()
        self._log.close()


class StreamClient:
    """A bare socket client of GET /api/stream that never blocks for long."""

    def __init__(self, port, headers=""):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=3)
        self.sock.sendall(f"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1\r\n{headers}\r\n".encode())
        self.raw = b""
        self.eof = False

    def pump(self, seconds=0.2):
        self.sock.settimeout(seconds)
        try:
            data = self.sock.recv(65536)
        except (socket.timeout, TimeoutError):
            return
        except OSError:
            self.eof = True
            return
        if data == b"":
            self.eof = True
        self.raw += data

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(self):
                return True
            self.pump()
        return predicate(self)

    @property
    def text(self):
        return self.raw.decode("utf-8", errors="replace")

    @property
    def events(self):
        return [(key, int(event_id), json.loads(data)) for key, event_id, data in EVENT.findall(self.text)]

    @property
    def ended_cleanly(self):
        return self.raw.endswith(b"0\r\n\r\n")  # the terminating chunk of a finished response

    def close(self):
        self.sock.close()


@pytest.fixture
def server(tmp_path, request):
    started = []

    def start(backstop=True, **env):
        started.append(Server(tmp_path, backstop, **env))
        return started[-1]

    yield start
    for each in started:
        each.close()


def test_two_connected_clients_get_events_and_the_server_exits_within_5_seconds_without_a_traceback(server):
    srv = server(STREAM_TEST_INTERVAL=1.0, STREAM_TEST_HEARTBEAT=0.3)  # quiet gaps between refreshes: pings
    clients = [srv.connect(), srv.connect()]
    for client in clients:
        assert client.wait_for(lambda c: {"weather", "finance"} <= {e[0] for e in c.events} and len(c.events) >= 4), (
            "no events after refreshes: " + client.text[-200:]
        )
        assert client.wait_for(lambda c: ": ping" in c.text)
        for key in ("weather", "finance"):
            ids = [event_id for k, event_id, _ in client.events if k == key]
            assert ids == sorted(set(ids))  # only ever up
    assert srv.health()["stream"]["subscribers"] == 2
    seconds = srv.stop()
    assert seconds < EXIT_LIMIT_S, f"exit took {seconds:.1f}s"
    assert srv.child.returncode is not None
    assert all(b"content-type: text/event-stream" in c.raw.lower() and b"cache-control: no-cache" in c.raw.lower() for c in clients)
    assert all(client.wait_for(lambda c: c.eof or c.ended_cleanly) and client.ended_cleanly for client in clients)


def test_a_hung_fetcher_does_not_stop_the_server_exiting_with_a_client_connected(server):
    srv = server(STREAM_TEST_HANG_AFTER=1, STREAM_TEST_TIMEOUT=0.5)
    client = srv.connect()
    assert client.wait_for(lambda c: any(e[2]["error"] and "timeout" in e[2]["error"] for e in c.events), timeout=8), (
        "the hung fetch never showed as a failure: " + client.text[-300:]
    )
    seconds = srv.stop()
    assert seconds < EXIT_LIMIT_S, f"exit took {seconds:.1f}s"
    assert client.wait_for(lambda c: c.ended_cleanly)


def test_a_disconnected_client_stops_being_counted_and_a_reconnect_gets_the_snapshot_again(server):
    srv = server()
    keeper, leaver = srv.connect(), srv.connect()
    assert keeper.wait_for(lambda c: len(c.events) >= 2) and leaver.wait_for(lambda c: len(c.events) >= 2)
    assert srv.health()["stream"]["subscribers"] == 2
    leaver.close()
    assert wait_until(lambda: srv.health()["stream"]["subscribers"] == 1, timeout=5)  # within a few heartbeats
    again = srv.connect("Last-Event-ID: 999\r\n")  # ignored: the client simply gets the current state
    assert again.wait_for(lambda c: {"weather", "finance"} <= {e[0] for e in c.events})
    assert all(event_id < 999 for _, event_id, _ in again.events)
    assert srv.stop() < EXIT_LIMIT_S


def test_a_client_that_stays_connected_but_stops_reading_cannot_hold_the_shutdown_up(server):
    """The stream is stuck inside send() once the socket buffers fill. The app cancels it (see the hub test),
    but uvicorn then still waits to flush the unread bytes, so the launch backstop (--timeout-graceful-shutdown 3,
    which the launcher here and in tools/soak_check.py set) is what makes the exit bounded. Without it this hangs."""
    srv = server(STREAM_TEST_BLOAT=20000, STREAM_TEST_INTERVAL=0.05, STREAM_TEST_HEARTBEAT=0.01)
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024)
    sock.settimeout(3)
    sock.connect(("127.0.0.1", srv.port))
    sock.sendall(b"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")  # and never read again
    try:
        first = srv.health()["caches"]["finance"]["fetched_at"]
        assert wait_until(lambda: srv.health()["caches"]["finance"]["fetched_at"] != first, timeout=5)
        time.sleep(1.5)  # a few hundred KB per event at 20 events a second: the buffers are full by now
        seconds = srv.stop()
        assert seconds < EXIT_LIMIT_S, f"exit took {seconds:.1f}s"
    finally:
        sock.close()
