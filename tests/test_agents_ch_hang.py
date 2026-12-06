"""Stage 5.2 CH: the collector stopped taking connections (user friction, 2026-12-01; docs/briefs/s5-2-ch-collector-hang.md).

The shape replayed: a live process whose channel socket is LISTENING but whose accept loop no longer runs, so connects are
refused once the queue is full; and a start right after a stop, while the old collector still holds the mutex, the lock
or the port. Every server here binds its own port (0 or a free one), every collector runs on temp folders, and every
subprocess is stopped by its own handle. No real content: fixed requests and counts only.
"""

import json
import logging
import socket
import socketserver
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import agents_a2_fixtures as a2
import children
import pytest
from helpers import ROOT

from core.agents import channel, collector, hook_ingest, winsec


def health(request):
    return 200, {"ok": True}


class Open:
    """A principal that lets everything through (the routes under test are not about auth)."""
    optional = True

    def check(self, request):
        return True


def serve(srv: channel.ChannelServer, target="serve") -> threading.Thread:
    thread = threading.Thread(target=getattr(srv, target), kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return thread


def get(port, path="/health", timeout=5.0):
    """(status, body) of a plain GET, or the exception's type name."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.sendall(f"GET {path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
            data = b""
            while chunk := sock.recv(65536):
                data += chunk
    except OSError as error:
        return type(error).__name__
    head, _, body = data.partition(b"\r\n\r\n")
    return (int(head.split()[1]), json.loads(body)) if head else "empty"


class FailingSelector(socketserver._ServerSelector):
    """select() raises like a Winsock error after a resume would; `fails` counts down (None: always)."""
    fails = None

    def select(self, timeout=None):
        if FailingSelector.fails is None or FailingSelector.fails > 0:
            if FailingSelector.fails is not None:
                FailingSelector.fails -= 1
            raise OSError(10055, "synthetic select failure")
        return super().select(timeout)


@pytest.fixture
def failing_select(monkeypatch):
    monkeypatch.setattr(socketserver, "_ServerSelector", FailingSelector)
    monkeypatch.setattr(channel, "LOOP_RESTART_PAUSE_S", 0.01)

    def set_fails(n):
        FailingSelector.fails = n
    yield set_fails
    FailingSelector.fails = None


@pytest.fixture
def channel_log(caplog):
    caplog.set_level(logging.INFO, logger="core.agents.channel")
    return caplog


def fill_queue(port, extra=1, timeout=5.0):
    """Connect until the queue is full, then `extra` more: the exception names of the extra connects."""
    held, outcomes = [], []
    try:
        for _ in range(channel.ChannelServer.request_queue_size):
            held.append(socket.create_connection(("127.0.0.1", port), timeout=timeout))
        for _ in range(extra):
            try:
                held.append(socket.create_connection(("127.0.0.1", port), timeout=timeout))
                outcomes.append("connected")
            except OSError as error:
                outcomes.append(type(error).__name__)
    finally:
        for sock in held:
            sock.close()
    return outcomes


# --- the cause, replayed --------------------------------------------------------------------------------------------------
def test_the_old_wiring_a_dead_accept_thread_keeps_listening_logs_nothing_and_refuses(failing_select, channel_log):
    """The 09:45 shape: serve_forever run raw (as before CH) dies on one select() error; the socket stays open and
    listening, nothing is logged, and once the queue is full every connect is refused."""
    failing_select(1)
    srv = channel.ChannelServer(0, [channel.Route("GET", "/health", Open(), health)])
    died = []

    def raw():  # under pythonw the traceback would go to a stderr that is None: here it is kept instead
        try:
            srv.serve_forever(poll_interval=0.05)
        except OSError as error:
            died.append(type(error).__name__)
    try:
        thread = threading.Thread(target=raw, daemon=True)
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive() and died == ["OSError"]  # the accept thread is gone...
        assert srv.socket.fileno() != -1  # ...the socket is still open (LISTENING)
        assert fill_queue(srv.port) == ["ConnectionRefusedError"]  # WinError 10061 once the queue is full
        assert not [r for r in channel_log.records if r.name == "core.agents.channel"]  # and not one log line
    finally:
        srv.server_close()


def test_serve_starts_a_failed_loop_again_and_keeps_answering(failing_select, channel_log):
    failing_select(2)
    srv = channel.ChannelServer(0, [channel.Route("GET", "/health", Open(), health)])
    thread = serve(srv)
    try:
        assert a2.wait_for(lambda: get(srv.port) == (200, {"ok": True}), timeout=10)
        assert srv.loop_restarts == 2 and not srv.loop_failed
        lines = [r.getMessage() for r in channel_log.records if r.name == "core.agents.channel"]
        assert lines == ["channel accept loop failed (OSError); restart 1 of 3",
                         "channel accept loop failed (OSError); restart 2 of 3"]  # the type name only
        assert fill_queue(srv.port, extra=3) == ["connected"] * 3  # the queue drains: nothing is refused
    finally:
        assert srv.stop(5)
        srv.server_close()
        thread.join(timeout=5)
    assert not thread.is_alive()


def test_serve_gives_up_after_its_restarts_and_the_watchdog_reports_it_at_once(failing_select, channel_log):
    failing_select(None)
    srv = channel.ChannelServer(0, [channel.Route("GET", "/health", Open(), health)])
    try:
        thread = serve(srv)
        thread.join(timeout=10)
        assert not thread.is_alive() and srv.loop_failed and srv.loop_restarts == channel.LOOP_RESTARTS
        last = [r for r in channel_log.records if r.name == "core.agents.channel"][-1]
        assert last.levelno == logging.ERROR and last.getMessage() == \
            "channel accept loop stopped (OSError) after 3 restarts"
        assert channel.AcceptWatchdog(srv, ticks=12).check() == "loop stopped"  # no need to wait out the ticks
    finally:
        srv.server_close()


def test_a_connect_that_vanished_cannot_hold_the_accept_loop():
    """select() said "readable" but nothing is queued: accept() returns within ACCEPT_TIMEOUT_S instead of blocking."""
    srv = channel.ChannelServer(0, [])
    try:
        assert srv.socket.gettimeout() == channel.ACCEPT_TIMEOUT_S
        began = time.monotonic()
        with pytest.raises(TimeoutError):
            srv.get_request()
        assert time.monotonic() - began < channel.ACCEPT_TIMEOUT_S + 1.0
        assert srv.counters.snapshot()["rejected"] == {"accept_error": 1}
        srv.service_actions()
        assert srv.loop_beats == 0  # a failed accept is no progress
    finally:
        srv.server_close()


def test_connections_are_counted_as_taken_and_finished():
    srv = channel.ChannelServer(0, [channel.Route("GET", "/health", Open(), health)])
    thread = serve(srv)
    try:
        assert get(srv.port) == (200, {"ok": True})
        with socket.create_connection(("127.0.0.1", srv.port), timeout=5):
            pass
        assert a2.wait_for(lambda: srv.accepts == 2 and srv.finished == 2 and srv.busy == 0)
    finally:
        srv.stop(5)
        srv.server_close()
        thread.join(timeout=5)


# --- the watchdog ---------------------------------------------------------------------------------------------------------
def test_the_watchdog_fires_after_its_ticks_when_the_loop_is_wedged():
    entered, release = threading.Event(), threading.Event()
    srv = channel.ChannelServer(0, [channel.Route("GET", "/health", Open(), health)])
    original = srv.get_request

    def wedged():
        entered.set()
        release.wait(30)  # a loop that hangs inside one accept
        return original()
    srv.get_request = wedged
    thread = serve(srv)
    clients = []
    try:
        assert a2.wait_for(lambda: srv.loop_beats > 2)  # a healthy loop beats on every idle turn
        clients.append(socket.create_connection(("127.0.0.1", srv.port), timeout=5))
        assert entered.wait(5)
        dog = channel.AcceptWatchdog(srv, ticks=3)
        assert dog.check() is None  # the first tick only takes a reading
        assert [dog.check(), dog.check()] == [None, None]
        assert dog.check() == "no accept progress"  # three ticks in a row with no beat
        counts = dog.counts()
        assert counts["ticks"] == 3 and counts["accepts"] == 0 and set(counts) == \
            {"ticks", "accepts", "beats", "restarts", "busy", "dropped"}
    finally:
        release.set()
        for sock in clients:
            sock.close()
        srv.stop(5)
        srv.server_close()
        thread.join(timeout=5)


def test_the_watchdog_stays_quiet_for_an_idle_loop_and_for_a_busy_one():
    srv = channel.ChannelServer(0, [channel.Route("GET", "/health", Open(), health)])
    thread = serve(srv)
    dog = channel.AcceptWatchdog(srv, ticks=2)
    try:
        for i in range(8):
            if i % 2:
                assert get(srv.port) == (200, {"ok": True})
            time.sleep(0.15)  # several loop turns per tick
            assert dog.check() is None
        assert dog.stale == 0
    finally:
        srv.stop(5)
        srv.server_close()
        thread.join(timeout=5)


def fake_server(**kw):
    values = {"loop_failed": False, "loop_beats": 0, "finished": 0, "busy": 0, "accepts": 0, "loop_restarts": 0}
    values.update(kw)
    return SimpleNamespace(counters=SimpleNamespace(dropped_connections=0), **values)


def test_a_sleep_or_a_clock_step_shorter_than_the_ticks_never_fires_the_watchdog(monkeypatch):
    """The check reads no clock at all: a pause (the PC asleep, the wall clock set three times overnight) counts as at
    most the ticks the watchdog itself lived through. A pause of ticks-1 ticks, then one beat: the count starts again."""
    monkeypatch.setattr(channel, "time", SimpleNamespace())  # any clock read in channel.py would raise here
    srv = fake_server()
    dog = channel.AcceptWatchdog(srv, ticks=4)
    assert dog.check() is None
    for _ in range(3):
        assert dog.check() is None  # three ticks without a beat (asleep, or the clock jumped an hour either way)
    srv.loop_beats += 1  # awake: the loop turns once
    assert dog.check() is None and dog.stale == 0
    for _ in range(3):
        assert dog.check() is None
    assert dog.check() == "no accept progress"  # four in a row: now it is stuck


def test_the_rate_bucket_and_the_nonce_cache_survive_clock_jumps():
    now = [1000.0]
    bucket = hook_ingest.TokenBucket(burst=3, rate=1.0, clock=lambda: now[0])
    assert [bucket.take() for _ in range(4)] == [True, True, True, False]
    now[0] += 8 * 3600  # a night asleep: refilled to the burst, never past it
    assert [bucket.take() for _ in range(4)] == [True, True, True, False]
    wall, mono = [1_700_000_000_000], [50.0]
    cache = channel.NonceCache(wall=lambda: wall[0], mono=lambda: mono[0])
    nonce = "ab" * 16
    assert cache.add(nonce, wall[0])
    wall[0] -= 3_600_000  # the wall clock set back an hour: still a replay
    assert not cache.add(nonce, wall[0])
    wall[0] += 2 * 3_600_000  # and forward: the monotonic clock still holds it
    assert not cache.add(nonce, wall[0])
    mono[0] += 3600  # both clocks past the window: remembered no longer
    assert cache.add(nonce, wall[0])


def tick(dog):
    time.sleep(0.15)  # a few loop turns (poll interval 0.05 s) per tick
    return dog.check()


def test_every_slot_held_and_connects_turned_away_fires_after_the_ticks():
    release = threading.Event()

    def blocked(request):
        release.wait(30)
        return 200, {"ok": True}
    srv = channel.ChannelServer(0, [channel.Route("GET", "/block", Open(), blocked)])
    thread = serve(srv)
    dog = channel.AcceptWatchdog(srv, ticks=3)
    clients = []
    try:
        for _ in range(channel.MAX_CONNECTIONS):
            sock = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
            sock.sendall(f"GET /block HTTP/1.0\r\nHost: 127.0.0.1:{srv.port}\r\n\r\n".encode())
            clients.append(sock)
        assert a2.wait_for(lambda: srv.busy == channel.MAX_CONNECTIONS)
        assert [tick(dog) for _ in range(4)] == [None] * 4  # every slot held for the ticks, but nobody turned away
        assert get(srv.port, "/block") in ("empty", "ConnectionResetError", "ConnectionAbortedError")  # turned away
        assert a2.wait_for(lambda: srv.counters.dropped_connections == 1)
        assert tick(dog) == "every slot held"
        assert dog.stale == 0  # the loop itself kept turning
    finally:
        release.set()
        for sock in clients:
            sock.close()
        srv.stop(5)
        srv.server_close()
        thread.join(timeout=5)


def test_a_slot_freed_ends_the_saturated_spell():
    srv = fake_server(busy=channel.MAX_CONNECTIONS)
    dog = channel.AcceptWatchdog(srv, ticks=2)
    dog.check()
    srv.loop_beats += 1
    dog.check()
    srv.counters.dropped_connections += 1
    srv.loop_beats += 1
    srv.finished += 1  # one handler ended
    assert dog.check() is None and dog.saturated == 0


def test_the_watchdog_run_calls_on_stuck_once_and_stops_ticking():
    srv = fake_server(loop_failed=True)
    calls, stop = [], threading.Event()
    thread = threading.Thread(target=channel.AcceptWatchdog(srv).run,
                              args=(stop, lambda reason, counts: calls.append((reason, counts["restarts"]))),
                              kwargs={"tick_s": 0.01}, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive() and calls == [("loop stopped", 0)]
    stop.set()
    quiet = threading.Thread(target=channel.AcceptWatchdog(fake_server(loop_failed=True)).run,
                             args=(stop, lambda *a: calls.append(a)), kwargs={"tick_s": 0.01}, daemon=True)
    quiet.start()
    quiet.join(timeout=5)
    assert len(calls) == 1  # a stopped collector's watchdog never fires


def test_stop_is_bounded_when_the_loop_is_wedged_and_immediate_when_it_never_ran():
    entered, release = threading.Event(), threading.Event()
    srv = channel.ChannelServer(0, [])
    original = srv.get_request

    def wedged():
        entered.set()
        release.wait(30)
        return original()
    srv.get_request = wedged
    thread = serve(srv)
    try:
        socket.create_connection(("127.0.0.1", srv.port), timeout=5).close()
        assert entered.wait(5)
        began = time.monotonic()
        assert srv.stop(0.3) is False  # shutdown() alone would wait for the wedged loop forever
        assert time.monotonic() - began < 2.0
    finally:
        release.set()
        thread.join(timeout=5)
        srv.server_close()
    assert not thread.is_alive()  # once let go, the loop saw the stop
    never = channel.ChannelServer(0, [])
    try:
        began = time.monotonic()
        assert never.stop(5) is True and time.monotonic() - began < 1.0  # nothing to wait for
    finally:
        never.server_close()


def test_a_loop_taking_a_connection_on_every_turn_is_progress_not_a_stall():
    """Traffic on every turn (never an idle wait) must still beat: the watchdog never fires on a busy collector. The
    turns are driven by hand (get_request then service_actions, as serve_forever does) so none of them is idle."""
    srv = channel.ChannelServer(0, [])
    dog = channel.AcceptWatchdog(srv, ticks=2)
    try:
        dog.check()
        for turn in range(3):
            client = socket.create_connection(("127.0.0.1", srv.port), timeout=5)
            request, _ = srv.get_request()
            srv.service_actions()
            request.close()
            client.close()
            assert dog.check() is None
        assert srv.loop_beats == 3 and srv.accepts == 3 and dog.stale == 0
    finally:
        srv.server_close()


def test_failures_far_apart_start_the_restart_count_again(failing_select, monkeypatch, channel_log):
    """One select() error after each resume, a long time apart: the collector is not ended by the fourth one."""
    monkeypatch.setattr(channel, "LOOP_HEALTHY_S", 0.0)  # every run counts as long enough
    failing_select(6)
    srv = channel.ChannelServer(0, [channel.Route("GET", "/health", Open(), health)])
    thread = serve(srv)
    try:
        assert a2.wait_for(lambda: get(srv.port) == (200, {"ok": True}), timeout=10)
        assert not srv.loop_failed and srv.loop_restarts == 1
    finally:
        srv.stop(5)
        srv.server_close()
        thread.join(timeout=5)


def test_a_failing_on_stuck_still_reaches_the_exit():
    calls = []

    def broken(reason, counts):
        raise RuntimeError("synthetic")
    thread = threading.Thread(target=channel.AcceptWatchdog(fake_server(loop_failed=True)).run,
                              args=(threading.Event(), broken),
                              kwargs={"tick_s": 0.01, "on_error": lambda: calls.append("exit")}, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive() and calls == ["exit"]


def test_a_console_start_says_it_is_waiting_and_background_says_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(collector, "START_RETRY_PAUSE_S", 0.05)
    store = tmp_path / "s" / "events.sqlite3"
    monkeypatch.setattr(collector.NamedMutex, "acquire", lambda self: False)
    args = ["--store", str(store), "--secret-dir", str(tmp_path / "mc"), "--no-channel", "--start-wait", "0.2"]
    assert collector.main(args, env=env_of(tmp_path)) == collector.EXIT_INSTANCE
    out = capsys.readouterr().out
    assert "the mutex is held; waiting up to 0.2 s for the old collector to let go" in out
    assert out.count("waiting up to") == 1 and str(tmp_path) not in out
    assert collector.main(args + ["--background"], env=env_of(tmp_path)) == collector.EXIT_INSTANCE
    assert capsys.readouterr().out == ""
    assert collector.waited_line(collector.INSTANCE_LINE, 0) == collector.INSTANCE_LINE  # no wait: no suffix


# --- the collector's side: the exit, the hard exit, and the waits at start -------------------------------------------------
def test_on_stuck_logs_one_fixed_line_sets_exit_5_stops_and_arms_the_hard_exit(caplog):
    caplog.set_level(logging.INFO, logger="core.agents.collector")
    exits = []
    host = SimpleNamespace(stop=threading.Event())
    timer = collector.on_stuck(host, "no accept progress", {"ticks": 12, "accepts": 7, "beats": 40, "restarts": 0,
                                                             "busy": 0, "dropped": 0},
                               hard_exit=exits.append, grace_s=0.05)
    assert host.stop.is_set() and host.exit_code == collector.EXIT_STUCK == 5 and host.stuck_timer is timer
    timer.join(timeout=5)
    assert exits == [collector.EXIT_STUCK]  # the normal stop did not finish in time: the process ends at once
    lines = [r.getMessage() for r in caplog.records if r.name == "core.agents.collector"]
    assert lines == ["channel watchdog: no accept progress for 12 ticks (accepts 7, beats 40, restarts 0, busy 0, "
                     "dropped 0); exiting (exit 5)"]
    later = collector.on_stuck(SimpleNamespace(stop=threading.Event()), "loop stopped", {}, hard_exit=exits.append,
                               grace_s=0.2)
    later.cancel()  # (cleanup only: the real process keeps it armed to its end)
    time.sleep(0.4)
    assert exits == [collector.EXIT_STUCK]


def test_retry_until_returns_at_the_first_success_and_gives_up_at_the_deadline():
    now, slept = [0.0], []

    def sleep(seconds):
        slept.append(round(seconds, 3))
        now[0] += seconds
    tries = iter([False, False, "held"])
    assert collector.retry_until(lambda: next(tries), 15.0, clock=lambda: now[0], sleep=sleep, pause=0.5) == "held"
    assert slept == [0.5, 0.5]
    now[0], slept[:] = 0.0, []
    assert collector.retry_until(lambda: None, 1.2, clock=lambda: now[0], sleep=sleep, pause=0.5) is None
    assert slept == [0.5, 0.5, 0.2] and now[0] == pytest.approx(1.2)  # the last pause is cut to the deadline
    now[0], slept[:] = 0.0, []
    assert collector.retry_until(lambda: None, 0.0, clock=lambda: now[0], sleep=sleep) is None and slept == []

    def jump(seconds):  # the PC slept during a pause: the monotonic clock moved on by hours
        now[0] += 3600
    now[0] = 0.0
    calls = []
    assert collector.retry_until(lambda: calls.append(1), 15.0, clock=lambda: now[0], sleep=jump) is None
    assert len(calls) == 2  # one more try after the jump, then it gives up (never a wait past the deadline)


def test_the_start_wait_argument():
    assert collector.parse_args([], env={}).start_wait == collector.START_WAIT_S == 15.0
    assert collector.parse_args(["--start-wait", "0"], env={}).start_wait == 0
    for bad in ("-1", "121", "x"):
        with pytest.raises(SystemExit):
            collector.parse_args(["--start-wait", bad], env={})


def private_store(tmp_path):
    store = tmp_path / "mc" / "agents" / "events.sqlite3"
    store.parent.mkdir(parents=True)
    winsec.harden_dir(store.parent.parent)
    winsec.harden_dir(store.parent)
    return store


def in_process_args(tmp_path, store, *extra):
    return ["--store", str(store), "--secret-dir", str(tmp_path / "mc"), "--no-channel", "--once",
            "--claude-dir", str(tmp_path / "claude"), "--claude-data-dir", str(tmp_path / "cdata"),
            "--claude-3p-dir", str(tmp_path / "c3p"), "--claude-lab-dir", str(tmp_path / "lab"), *extra]


def env_of(tmp_path) -> dict:
    """main()'s whole environment: temp LOCALAPPDATA and Antigravity folder (never the real ones)."""
    return {"LOCALAPPDATA": str(tmp_path / "l"), "MC_ANTIGRAVITY_DIR": str(tmp_path / "ag"),
            "USERPROFILE": str(tmp_path / "home")}


def log_lines(store: Path) -> list[str]:
    path = store.parent / collector.LOG_FILE
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def test_a_start_waits_for_a_mutex_that_is_let_go_of_and_logs_what_it_waited_for(tmp_path, monkeypatch):
    monkeypatch.setattr(collector, "START_RETRY_PAUSE_S", 0.05)
    store = private_store(tmp_path)
    answers = iter([False, False, True])
    monkeypatch.setattr(collector.NamedMutex, "acquire", lambda self: next(answers))
    code = collector.main(in_process_args(tmp_path, store, "--start-wait", "5"), env=env_of(tmp_path))
    assert code == collector.EXIT_OK
    waited = [line for line in log_lines(store) if "start waited" in line]
    assert len(waited) == 1 and waited[0].endswith(" for mutex") and str(tmp_path) not in waited[0]


def test_a_start_waits_for_the_file_lock_of_a_collector_still_exiting(tmp_path, monkeypatch):
    monkeypatch.setattr(collector, "START_RETRY_PAUSE_S", 0.05)
    monkeypatch.setattr(collector.NamedMutex, "acquire", lambda self: True)  # as if in another logon session
    store = private_store(tmp_path)
    held = collector.FileLock(store.parent / collector.LOCK_FILE)
    assert held.acquire()
    letting_go = threading.Timer(0.6, held.release)
    letting_go.start()
    try:
        began = time.monotonic()
        code = collector.main(in_process_args(tmp_path, store, "--start-wait", "10"),
                              env=env_of(tmp_path))
    finally:
        letting_go.join()
        held.release()
    assert code == collector.EXIT_OK and time.monotonic() - began >= 0.5
    assert [line for line in log_lines(store) if "start waited" in line][0].endswith(" for lock")


def test_a_lock_that_is_never_let_go_of_gives_up_after_the_bound_with_one_line(tmp_path, monkeypatch):
    monkeypatch.setattr(collector, "START_RETRY_PAUSE_S", 0.05)
    monkeypatch.setattr(collector.NamedMutex, "acquire", lambda self: True)
    store = private_store(tmp_path)
    held = collector.FileLock(store.parent / collector.LOCK_FILE)
    assert held.acquire()
    try:
        began = time.monotonic()
        code = collector.main(in_process_args(tmp_path, store, "--start-wait", "0.5", "--background"),
                              env=env_of(tmp_path))
        spent = time.monotonic() - began
    finally:
        held.release()
    assert code == collector.EXIT_INSTANCE and 0.45 <= spent < 5
    refused = [line for line in log_lines(store) if collector.INSTANCE_LINE in line]
    assert len(refused) == 1 and refused[0].endswith(collector.waited_line(collector.INSTANCE_LINE, 0.5))
    assert refused[0].endswith("(exit 3); gave up after waiting 0.5 s")


def test_the_watchdog_ends_with_main_and_never_outlives_it(tmp_path, monkeypatch):
    """An in-process caller (--once with a real channel): after main returns, no watchdog keeps ticking against a closed
    server (it would see no progress and end the caller's process with exit 5)."""
    monkeypatch.setattr(collector, "build_launcher", lambda *a: None)
    store = tmp_path / "agents" / "events.sqlite3"
    argv = ["--once", "--store", str(store), "--secret-dir", str(tmp_path / "mc"), "--port", str(free_port()),
            "--start-wait", "0", "--claude-dir", str(tmp_path / "claude"), "--claude-data-dir", str(tmp_path / "data"),
            "--claude-3p-dir", str(tmp_path / "c3p"), "--claude-lab-dir", str(tmp_path / "lab")]
    assert collector.main(argv, env=env_of(tmp_path)) == collector.EXIT_OK
    assert a2.wait_for(lambda: not [t for t in threading.enumerate() if t.name == "channel-watchdog"], timeout=10)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def squat(port: int) -> socket.socket:
    sock = socket.socket()
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen()
    return sock


def collector_log(tmp: Path) -> list[str]:
    path = tmp / "mc" / "agents" / collector.LOG_FILE
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def health_ok(port):
    return get(port, timeout=2) == (200, {"ok": True})


@pytest.mark.timeout(90)
def test_a_start_while_the_old_process_holds_the_port_waits_and_starts_once_it_frees(tmp_path):
    port = free_port()
    old = squat(port)
    proc = a2.start_collector(tmp_path, "--background", "--start-wait", "20", port=port)
    try:
        time.sleep(1.5)
        assert proc.poll() is None  # still waiting, not exited 4
        old.close()  # the old collector lets go
        assert a2.wait_for(lambda: proc.poll() is not None or health_ok(port), timeout=30) and proc.poll() is None
        waited = [line for line in collector_log(tmp_path) if "start waited" in line]
        assert len(waited) == 1 and waited[0].endswith(" for port")
    finally:
        old.close()
        a2.stop(proc)
    assert not a2.leftovers()


@pytest.mark.timeout(90)
def test_a_port_that_never_frees_gives_up_after_the_bound_with_one_line(tmp_path):
    port = free_port()
    with squat(port):
        began = time.monotonic()
        result = a2.run_collector(tmp_path, "--background", "--start-wait", "1.5", port=port)
        spent = time.monotonic() - began
    assert result.returncode == collector.EXIT_PORT and result.stdout == "" and spent >= 1.5
    refused = [line for line in collector_log(tmp_path) if collector.PORT_LINE in line]
    assert len(refused) == 1 and refused[0].endswith("(exit 4); gave up after waiting 1.5 s")


# A real collector process whose accept loop stops, run through a test-side wrapper (no hook in the code): the channel's
# constants are made short, and the loop is broken the way it was seen (dead) or wedged inside an accept.
WRAPPER = """
import socketserver, sys, threading
from core.agents import channel, collector
channel.WATCHDOG_TICK_S, channel.WATCHDOG_TICKS, channel.STOP_WAIT_S, channel.LOOP_RESTART_PAUSE_S = 0.1, 5, 0.5, 0.01
if sys.argv[1] == "dead":
    class Failing(socketserver._ServerSelector):
        def select(self, timeout=None):
            raise OSError(10055, "synthetic select failure")
    socketserver._ServerSelector = Failing
else:
    def wedged(self):
        threading.Event().wait()  # inside one accept, forever
    channel.ChannelServer.get_request = wedged
sys.exit(collector.main(sys.argv[2:]))
"""


@pytest.mark.timeout(120)
@pytest.mark.parametrize("shape, reason", [("dead", "loop stopped"), ("wedged", "no accept progress")])
def test_a_collector_whose_accept_loop_stops_exits_5_with_one_line_and_lets_go(tmp_path, shape, reason):
    port = free_port()
    args = a2.collector_args(tmp_path, "--background", port=port)
    proc = children.spawn([args[0], "-c", WRAPPER, shape] + args[3:], cwd=ROOT, env=a2.collector_env(tmp_path),
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    a2.STARTED.append(proc)
    try:
        if shape == "wedged":
            assert a2.wait_for(lambda: proc.poll() is not None or (tmp_path / "mc" / "agents" / collector.LOG_FILE).exists(),
                               timeout=30)
            time.sleep(0.5)
            try:  # a connect makes select() say "readable": the loop goes into the wedged accept
                socket.create_connection(("127.0.0.1", port), timeout=2).close()
            except OSError:
                pass
        proc.wait(timeout=60)
        assert proc.returncode == collector.EXIT_STUCK
        lines = [line for line in collector_log(tmp_path) if "channel watchdog" in line]
        assert len(lines) == 1 and f"channel watchdog: {reason} for " in lines[0] and lines[0].endswith("(exit 5)")
        assert str(tmp_path) not in lines[0]
        assert collector_log(tmp_path)[-1].endswith(" stop")  # the normal stop ran (the store closed, all let go)
    finally:
        a2.stop(proc)
    again = a2.run_collector(tmp_path, "--once", "--start-wait", "0", channel=False)  # nothing is left held
    assert again.returncode == collector.EXIT_OK
    assert not a2.leftovers()
