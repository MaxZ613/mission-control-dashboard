"""Stage 5.1 C2: the collector restart helper as pure functions (docs/briefs/s5-c2-collector-restart.md; plan 3.4).

Nothing real is ever started, waited on, scheduled or asked: the waiter, the scheduler query, /Run, the health check and
the clock are fakes (C2b: the helper is started by its own task, not spawned); the real parts are checked to refuse under tests. The one real
Windows call is a read-only wait on THIS test process (a wrong creation time, then a 50 ms timeout), which starts nothing."""
import json
import os

import children  # tests/children.py: test children die with this run (test_children rule)
import sys
from pathlib import Path

import pytest

from core.agents import api, autostart, channel, jobs, launch_jobs, restart_helper as rh, schema

TASK = "MissionControl-Agents" "Collector-0123456789ab"
OLD_PID, FT = 4242, 133_000_000_000_000_000


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def deps(clock, *, wait="exited", statuses=("Ready",), run=0, health=(None,), calls=None):
    """Fakes for the four outside calls. `statuses` and `health` are consumed one per call (the last one repeats)."""
    calls = calls if calls is not None else []
    statuses, health = list(statuses), list(health)

    def do_wait(pid, created, timeout):
        calls.append(("wait", pid, created, timeout))
        if isinstance(wait, BaseException):
            raise wait
        return wait

    def query(task):
        calls.append(("query", task))
        value = statuses.pop(0) if len(statuses) > 1 else statuses[0]
        if isinstance(value, BaseException):
            raise value
        return value

    def do_run(task):
        calls.append(("run", task))
        if isinstance(run, BaseException):
            raise run
        return run

    def do_health():
        calls.append(("health",))
        value = health.pop(0) if len(health) > 1 else health[0]
        if isinstance(value, BaseException):
            raise value
        return value
    return rh.Deps(wait=do_wait, query=query, run=do_run, health=do_health, clock=clock.clock, sleep=clock.sleep)


# --- step 1: the exit wait ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("gone", ["exited", "not that process"])
def test_an_exited_collector_or_one_whose_pid_names_another_process_goes_on_to_run_the_task(gone):
    clock, calls = FakeClock(), []
    word, seconds = rh.restart(OLD_PID, FT, TASK, deps(clock, wait=gone, health=[None, 5151], calls=calls))
    assert word == "ok" and calls[0] == ("wait", OLD_PID, FT, rh.EXIT_WAIT_S) and ("run", TASK) in calls


@pytest.mark.parametrize("wait", ["still running", "", None, OSError("x")])
def test_a_collector_that_did_not_exit_is_still_running_and_the_task_is_never_run(wait):
    clock, calls = FakeClock(), []
    word, _ = rh.restart(OLD_PID, FT, TASK, deps(clock, wait=wait, calls=calls))
    assert word == "still running" and [c[0] for c in calls] == ["wait"]  # no query, no /Run, no health


def test_the_helper_never_kills_anything():
    """Every outside call the helper makes is in Deps (wait, query, run, health): none ends a process. The module has no
    terminate, kill or taskkill anywhere, and its only schtasks verbs are /Query and /Run."""
    text = Path(rh.__file__).read_text(encoding="utf-8")
    for word in ("TerminateProcess", "TerminateJobObject", "taskkill", ".kill(", "os.kill", "/End", "/Change",
                 "/Delete", "/Create"):
        assert word not in text, word
    assert set(rh.Deps.__dataclass_fields__) == {"wait", "query", "run", "health", "clock", "sleep"}


# --- step 2: the task status ------------------------------------------------------------------------------------------------
def test_the_task_still_running_then_ready_is_polled_until_ready_before_run():
    clock, calls = FakeClock(), []
    word, _ = rh.restart(OLD_PID, FT, TASK, deps(clock, statuses=["Running", "Running", "Ready"], health=[5151],
                                                 calls=calls))
    kinds = [c[0] for c in calls]
    assert word == "ok" and kinds == ["wait", "query", "query", "query", "run", "health"]
    assert clock.slept == [rh.POLL_S, rh.POLL_S]


def test_a_task_running_past_its_bound_is_run_anyway_and_resent_until_the_health_bound():
    """C2b fix round M1 (b): no give-up while the old instance still reads Running: /Run goes after the bound and again
    every RESEND_S until a new collector answers or the health wait ends (IgnoreNew: a repeat never starts a second
    one); with no answer the word is "still running" (the old instance lived on)."""
    clock, calls = FakeClock(), []
    word, seconds = rh.restart(OLD_PID, FT, TASK, deps(clock, statuses=["Running"], health=[None], calls=calls))
    kinds = [c[0] for c in calls]
    queries = kinds.count("query")
    assert queries == int(rh.TASK_WAIT_S / rh.POLL_S) + 1 and rh.TASK_WAIT_S == 30
    # resent every RESEND_S, but never once less than a whole RUN_TIMEOUT_S is left of the health wait
    assert kinds.count("run") == 1 + int((rh.HEALTH_WAIT_S - rh.RUN_TIMEOUT_S) / rh.RESEND_S) and rh.RESEND_S == 5
    assert word == "still running" and seconds == int(round(rh.TASK_WAIT_S + rh.HEALTH_WAIT_S))


@pytest.mark.parametrize("status", [None, "Bereit", OSError("schtasks")])
def test_an_unknown_task_status_is_not_running_and_goes_on_at_once(status):
    clock, calls = FakeClock(), []
    word, _ = rh.restart(OLD_PID, FT, TASK, deps(clock, statuses=[status], health=[None, 7], calls=calls))
    assert word == "ok" and [c[0] for c in calls][:3] == ["wait", "query", "run"]


def test_task_status_reads_the_csv_row_of_that_task_only():
    text = ('"\\Other","N/A","Running"\r\n"\\Folder\\MissionControl-Agents' 'Collector-0123456789ab","N/A","Running"\r\n'
            '"\\XMissionControl-Agents' 'Collector-0123456789ab","N/A","Disabled"\r\n'
            '"\\MissionControl-Agents' 'Collector-0123456789ab","N/A","Ready"\r\n')
    assert rh.task_status(text, TASK) == "Ready"
    assert rh.task_status('"\\MissionControl-Agents' 'Collector-0123456789ab","N/A","Running"', TASK) == "Running"
    assert rh.task_status("", TASK) is None and rh.task_status('"\\Other","N/A","Ready"', TASK) is None


# --- step 3: /Run ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("run", [1, -1, 0x80070005, OSError("missing"), autostart.RunnerError("timeout"),
                                 autostart.RealSystemRefused("x")])
def test_a_failed_run_is_task_failed_and_health_is_never_asked(run):
    clock, calls = FakeClock(), []
    word, _ = rh.restart(OLD_PID, FT, TASK, deps(clock, run=run, calls=calls))
    assert word == "task failed" and ("health",) not in calls


# --- step 4: the signed health answer with a new pid --------------------------------------------------------------------------
def test_run_ignored_means_no_new_pid_and_no_health():
    """/Run exits 0 even when the task ignores the start: success is a new pid, never the exit code."""
    clock = FakeClock()
    word, seconds = rh.restart(OLD_PID, FT, TASK, deps(clock, health=[None]))
    assert word == "no health" and seconds == int(rh.HEALTH_WAIT_S)


def test_the_old_pid_answering_is_never_ok():
    clock = FakeClock()
    assert rh.restart(OLD_PID, FT, TASK, deps(clock, health=[OLD_PID]))[0] == "no health"
    assert rh.restart(OLD_PID, FT, TASK, deps(clock, health=[(OLD_PID, None)]))[0] == "no health"


def test_a_reused_pid_with_an_uptime_shorter_than_the_time_since_the_exit_is_ok():
    clock = FakeClock()  # the exit is seen at t=1000; the first answer comes at once, the next after one poll
    word, seconds = rh.restart(OLD_PID, FT, TASK, deps(clock, health=[(OLD_PID, 0.2), (OLD_PID, 0.2)]))
    assert word == "ok" and seconds == round(rh.POLL_S)  # 0.2 s up is not less than 0 s since the exit; then it is


@pytest.mark.parametrize("uptime", [5000.0, 60.0, -1.0, "0.1", True, None])
def test_the_same_pid_with_an_old_or_odd_uptime_is_no_health(uptime):
    clock = FakeClock()
    assert rh.restart(OLD_PID, FT, TASK, deps(clock, health=[(OLD_PID, uptime)]))[0] == "no health"


def test_the_uptime_is_compared_with_the_time_since_the_exit_was_seen_not_since_the_helper_began():
    clock = FakeClock()
    slow = deps(clock, health=[(OLD_PID, 70.0)])
    inner = slow.wait

    def slow_exit(pid, created, timeout):
        clock.t += 100  # the old collector took 100 s to stop
        return inner(pid, created, timeout)
    slow.wait = slow_exit
    # up 70 s, but the old one was seen gone at most 60 s ago: that is the old collector's pid on an older process
    assert rh.restart(OLD_PID, FT, TASK, slow)[0] == "no health"


def test_a_new_pid_is_ok_whatever_its_uptime():
    clock = FakeClock()
    assert rh.restart(OLD_PID, FT, TASK, deps(clock, health=[(5151, 99999.0)]))[0] == "ok"


@pytest.mark.parametrize("bad", [0, -5, True, "5151", 5151.0, OSError("down")])
def test_a_health_answer_without_a_positive_int_pid_is_no_answer(bad):
    clock = FakeClock()
    assert rh.restart(OLD_PID, FT, TASK, deps(clock, health=[bad]))[0] == "no health"


def test_a_new_pid_after_some_tries_is_ok_with_the_seconds_it_took():
    clock = FakeClock()
    word, seconds = rh.restart(OLD_PID, FT, TASK, deps(clock, health=[None] * 28 + [OLD_PID, 6000]))
    assert word == "ok" and seconds == int(round(29 * rh.POLL_S))


def test_the_health_wait_is_bounded_at_sixty_seconds_on_the_injected_clock():
    clock, calls = FakeClock(), []
    rh.restart(OLD_PID, FT, TASK, deps(clock, health=[None], calls=calls))
    assert sum(c[0] == "health" for c in calls) == int(rh.HEALTH_WAIT_S / rh.POLL_S) + 1
    assert clock.t - 1000.0 == pytest.approx(rh.HEALTH_WAIT_S)


def test_an_unexpected_error_is_a_fixed_word_never_a_traceback():
    clock = FakeClock()
    broken = deps(clock)
    broken.clock = iter([1.0]).__next__  # a clock that fails on its second read (inside the steps)
    word, seconds = rh.restart(OLD_PID, FT, TASK, broken)
    assert word in rh.WORDS and seconds == 0


def test_an_unexpected_error_after_the_run_is_no_health_and_before_it_task_failed():
    clock = FakeClock()
    calls = []
    after = deps(clock, calls=calls)

    def broken_sleep(s):
        raise RuntimeError("sleep failed")
    after.sleep = broken_sleep  # fails in the health loop, after /Run was asked
    assert rh.restart(OLD_PID, FT, TASK, after)[0] == "no health" and ("run", TASK) in calls
    calls.clear()
    before = deps(clock, statuses=("Running",), calls=calls)
    before.sleep = broken_sleep  # fails in the task poll, before /Run
    assert rh.restart(OLD_PID, FT, TASK, before)[0] == "task failed" and ("run", TASK) not in calls


def test_pid_of_takes_only_a_verified_ok_answer_with_a_positive_int():
    assert rh.pid_of(api.CollectorAnswer("ok", {"ok": True, "pid": 77, "uptime_s": 3.5}, 200)) == (77, 3.5)
    assert rh.pid_of(api.CollectorAnswer("ok", {"ok": True, "pid": 77, "uptime_s": 4}, 200)) == (77, 4)
    for odd in (-1, "3", True, None, [1]):  # an odd uptime is no uptime (the pid still counts)
        assert rh.pid_of(api.CollectorAnswer("ok", {"pid": 77, "uptime_s": odd}, 200)) == (77, None)
    assert rh.pid_of(api.CollectorAnswer("ok", {"pid": 77}, 200)) == (77, None)
    for answer in (api.CollectorAnswer("unverified", status=200), api.CollectorAnswer("down"),
                   api.CollectorAnswer("error", {"pid": 77}, 500), api.CollectorAnswer("ok", {"ok": True}, 200),
                   api.CollectorAnswer("ok", {"pid": True}, 200), api.CollectorAnswer("ok", {"pid": "77"}, 200), None):
        assert rh.pid_of(answer) is None


class HealthServer:
    """A local stand-in answering GET /health on 127.0.0.1 (a free port; NOT the collector), signing its answer with
    `sign_key` the way the collector's channel does (channel.sign_response over the request's auth header)."""

    def __init__(self, sign_key: bytes, status: int = 200, body: dict | None = None):
        import http.server
        import threading
        outer = self
        self.sign_key, self.status = sign_key, status
        self.body = json.dumps(body if body is not None else {"ok": True, "pid": 5151, "uptime_s": 1.5}).encode()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                header = self.headers.get(channel.AUTH_HEADER) or ""
                self.send_response(outer.status)
                self.send_header(channel.RESPONSE_HEADER,
                                 channel.sign_response(outer.sign_key, header, outer.status, outer.body))
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                self.wfile.write(outer.body)

            def log_message(self, *args):
                pass
        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


KEY = bytes(range(32))


def test_the_health_check_believes_only_an_answer_signed_with_the_app_key():
    """signed_health with the real api.CollectorClient (its proof check) against a local stand-in: the right key gives
    (pid, uptime); a wrong proof, a non-ok answer and no answer at all give None."""
    good = HealthServer(KEY)
    try:
        assert rh.signed_health(good.port, load_key=lambda: KEY, client=api.CollectorClient)() == (5151, 1.5)
    finally:
        good.close()
    forged = HealthServer(bytes(32))  # signed with another key: the proof is wrong
    try:
        assert rh.signed_health(forged.port, load_key=lambda: KEY, client=api.CollectorClient)() is None
    finally:
        forged.close()
    error = HealthServer(KEY, status=500, body={"pid": 5151})  # signed, but not ok
    try:
        assert rh.signed_health(error.port, load_key=lambda: KEY, client=api.CollectorClient)() is None
    finally:
        error.close()


def test_a_missing_key_is_no_answer_and_is_read_again_on_the_next_call():
    keys = [OSError("no app key"), KEY]
    made = []

    def load():
        value = keys.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value

    class Client:
        def __init__(self, key, port, *, timeout_s):
            made.append((key, port, timeout_s))

        def health(self):
            return api.CollectorAnswer("ok", {"pid": 9, "uptime_s": 0.5}, 200)
    health = rh.signed_health(8766, load_key=load, client=Client)
    assert health() is None and not made
    assert health() == (9, 0.5) and made == [(KEY, 8766, rh.HEALTH_TIMEOUT_S)]
    assert health() == (9, 0.5) and len(made) == 1  # the client is built once


def test_a_health_check_that_cannot_be_built_still_lets_the_wait_and_run_happen():
    """Fix round L-a: the check is built on its first call, so a failing key read never stops steps 1-3."""
    def broken():
        raise OSError("key folder unreadable")
    clock, calls = FakeClock(), []
    run = deps(clock, calls=calls)
    run.health = rh.signed_health(8766, load_key=broken, client=api.CollectorClient)
    word, _ = rh.restart(OLD_PID, FT, TASK, run)
    assert word == "no health" and calls[0][0] == "wait" and ("run", TASK) in calls


def test_the_real_health_check_refuses_under_tests():
    with pytest.raises(rh.RealHelperRefused):
        rh.signed_health(8766)
    with pytest.raises(rh.RealHelperRefused):
        rh.signed_health(8766, load_key=lambda: KEY)


# --- the result file ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("word", rh.WORDS)
def test_write_result_is_one_word_and_whole_seconds_and_atomic(tmp_path, word):
    path = tmp_path / rh.RESULT_FILE
    rh.write_result(path, word, 14)
    assert path.read_bytes() == f"{word}\n14\n".encode() and os.listdir(tmp_path) == [rh.RESULT_FILE]
    assert rh.read_result(path) == (word, 14) and not path.exists()


def test_write_result_replaces_an_old_file_and_never_writes_anything_but_a_word(tmp_path):
    path = tmp_path / rh.RESULT_FILE
    path.write_text("old")
    rh.write_result(path, "Traceback (most recent call last)", 10 ** 9)
    assert path.read_bytes() == b"task failed\n0\n" and os.listdir(tmp_path) == [rh.RESULT_FILE]


def test_write_result_moves_a_finished_temp_file_over_the_result(tmp_path, monkeypatch):
    path = tmp_path / rh.RESULT_FILE
    seen = []
    real = os.replace

    def spy(src, dst):
        seen.append((Path(src).read_bytes(), Path(dst).exists()))
        real(src, dst)
    monkeypatch.setattr(rh.os, "replace", spy)
    rh.write_result(path, "ok", 3)
    assert seen == [(b"ok\n3\n", False)] and path.read_bytes() == b"ok\n3\n"


def test_a_failed_move_leaves_no_temp_file(tmp_path, monkeypatch):
    def broken(src, dst):
        raise OSError("busy")
    monkeypatch.setattr(rh.os, "replace", broken)
    slept = []
    with pytest.raises(OSError):
        rh.write_result(tmp_path / rh.RESULT_FILE, "ok", 3, sleep=slept.append)
    assert os.listdir(tmp_path) == [] and slept == [rh.REPLACE_RETRY_S]  # tried twice, half a second apart


def test_a_move_refused_once_is_tried_again_after_half_a_second(tmp_path, monkeypatch):
    path = tmp_path / rh.RESULT_FILE
    real, tries, slept = os.replace, [], []

    def busy_once(src, dst):
        tries.append(1)
        if len(tries) == 1:
            raise PermissionError("the old result is open for a moment")
        real(src, dst)
    monkeypatch.setattr(rh.os, "replace", busy_once)
    rh.write_result(path, "ok", 7, sleep=slept.append)
    assert path.read_bytes() == b"ok\n7\n" and len(tries) == 2 and slept == [0.5]
    assert os.listdir(tmp_path) == [rh.RESULT_FILE]


def test_a_temp_file_left_by_a_crashed_helper_is_replaced_once(tmp_path):
    path = tmp_path / rh.RESULT_FILE
    left = tmp_path / f"{rh.RESULT_FILE}.tmp-{os.getpid()}"
    left.write_bytes(b"half")
    rh.write_result(path, "ok", 5)
    assert path.read_bytes() == b"ok\n5\n" and os.listdir(tmp_path) == [rh.RESULT_FILE]


def test_a_file_swapped_after_the_check_is_unreadable_and_never_read(tmp_path, monkeypatch):
    path = tmp_path / rh.RESULT_FILE
    path.write_bytes(b"ok\n1\n")
    real = os.fstat

    class Seen:  # the real fstat answer with one field changed (open() itself reads the rest)
        def __init__(self, info, **over):
            self.info, self.over = info, over

        def __getattr__(self, name):
            return self.over[name] if name in self.over else getattr(self.info, name)

    swap = {}

    def fake(fd):
        info = real(fd)
        return Seen(info, **{k: v(info) for k, v in swap.items()})
    monkeypatch.setattr(rh.os, "fstat", fake)
    swap["st_ino"] = lambda info: info.st_ino + 1  # the opened file is not the one lstat saw (swapped behind a link)
    assert rh.read_result(path) == (rh.UNREADABLE, None) and not path.exists()
    path.write_bytes(b"ok\n1\n")
    swap.clear()
    swap["st_mode"] = lambda info: 0o010644  # a pipe opened in its place
    assert rh.read_result(path) == (rh.UNREADABLE, None) and not path.exists()
    path.write_bytes(b"ok\n1\n")
    swap.clear()
    assert rh.read_result(path) == ("ok", 1)  # the same regular file: read


@pytest.mark.parametrize("raw", [b"", b"ok", b"ok\n14", b"ok\n14\n\n", b"OK\n14\n", b"ok \n14\n", b"ok\n-1\n",
                                 b"ok\n3601\n", b"ok\n14.5\n", b"ok\n12345\n", b"maybe\n1\n", b"ok\r\n14\r\n",
                                 b"\xffok\n1\n", b"ok\n1\nextra\n", b"x" * 65, "ok\n\u0661\n".encode()])
def test_read_result_is_strict_and_anything_else_is_unreadable_and_deleted(tmp_path, raw):
    path = tmp_path / rh.RESULT_FILE
    path.write_bytes(raw)
    assert rh.read_result(path) == (rh.UNREADABLE, None) and not path.exists()


def test_read_result_with_no_file_is_none_and_a_folder_or_link_is_unreadable(tmp_path):
    path = tmp_path / rh.RESULT_FILE
    assert rh.read_result(path) is None
    big = tmp_path / "big"
    big.write_bytes(b"ok\n1\n" + b" " * 100)
    assert rh.read_result(big) == (rh.UNREADABLE, None) and not big.exists()  # oversized: never read, still deleted
    folder = tmp_path / "folder"
    folder.mkdir()
    assert rh.read_result(folder) == (rh.UNREADABLE, None) and folder.is_dir()  # (never removed: not a file)
    target = tmp_path / "target.txt"
    target.write_bytes(b"ok\n1\n")
    try:
        os.symlink(target, path)
    except OSError:
        pytest.skip("symlinks need developer mode here")
    assert rh.read_result(path) == (rh.UNREADABLE, None) and not os.path.lexists(path) and target.exists()


def test_seconds_up_to_the_bound_are_believed(tmp_path):
    path = tmp_path / rh.RESULT_FILE
    path.write_bytes(b"no health\n3600\n")
    assert rh.read_result(path) == ("no health", 3600)
    path.write_bytes(b"still running\n0\n")
    assert rh.read_result(path) == ("still running", 0)


# --- the command line and main ---------------------------------------------------------------------------------------------
def argv_for(tmp_path, **over):
    values = {"--pid": str(OLD_PID), "--created": str(FT), "--task": TASK,
              "--result": str(tmp_path / rh.RESULT_FILE), "--port": "8766", **over}
    return [x for k, v in values.items() for x in (k, v)]


def test_parse_args_takes_exactly_the_five_fixed_arguments(tmp_path):
    args = rh.parse_args(argv_for(tmp_path))
    assert args == rh.Args(OLD_PID, FT, TASK, tmp_path / rh.RESULT_FILE, 8766)


@pytest.mark.parametrize("over", [{"--pid": "0"}, {"--pid": "-1"}, {"--pid": "x"}, {"--created": "0"},
                                  {"--task": "MissionControl-Other"}, {"--task": TASK + "0"}, {"--port": "80"},
                                  {"--port": "70000"}, {"--result": "restart-result.txt"},
                                  {"--result": "C:\\elsewhere\\other.txt"}, {"--extra": "1"}])
def test_parse_args_refuses_anything_else(tmp_path, over):
    assert rh.parse_args(argv_for(tmp_path, **over)) is None


def test_parse_args_refuses_a_repeated_or_missing_argument(tmp_path):
    good = argv_for(tmp_path)
    assert rh.parse_args(good[:-2]) is None
    assert rh.parse_args(good[:-2] + ["--pid", "5"]) is None


def test_main_writes_the_word_and_bad_arguments_write_nothing(tmp_path):
    clock = FakeClock()
    assert rh.main(argv_for(tmp_path), deps(clock, health=[5151])) == 0
    assert (tmp_path / rh.RESULT_FILE).read_bytes() == b"ok\n0\n"
    (tmp_path / rh.RESULT_FILE).unlink()
    assert rh.main(argv_for(tmp_path, **{"--port": "1"}), deps(clock)) == 2 and os.listdir(tmp_path) == []


def test_main_under_tests_never_reaches_the_real_parts(tmp_path):
    """Without injected deps the real ones refuse under tests: the helper writes "task failed" and starts nothing."""
    assert rh.main(argv_for(tmp_path)) == 0
    assert (tmp_path / rh.RESULT_FILE).read_bytes() == b"task failed\n0\n"


def test_the_real_parts_refuse_under_tests():
    for call in (lambda: rh.wait_for_exit(1, 1, 0.0), lambda: rh.real_deps(8766), lambda: rh.signed_health(8766)):
        with pytest.raises(rh.RealHelperRefused):
            call()
    with pytest.raises(autostart.RealSystemRefused):
        autostart.SchtasksRunner()(["/Query"], 1.0)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process API")
def test_the_real_wait_on_this_process_checks_the_creation_time_and_times_out():
    """Read-only, on this test process itself: nothing is started or ended."""
    created = launch_jobs.WindowsJobs().created(os.getpid())
    assert rh._wait_for_exit(os.getpid(), created + 1, 5.0) == "not that process"
    assert rh._wait_for_exit(os.getpid(), created, 0.05) == "still running"
    assert rh._wait_for_exit(0x7FFFFFF0, created, 0.05) == "not that process"


# --- the collector's side: the argv, the flags, the start --------------------------------------------------------------------
def test_helper_argv_is_the_base_pythonw_isolated_with_the_five_fixed_arguments(tmp_path):
    result = tmp_path / rh.RESULT_FILE
    argv = rh.helper_argv(Path("C:/Python/pythonw.exe"), OLD_PID, FT, TASK, result, 8766)
    assert argv == [str(Path("C:/Python/pythonw.exe")), "-E", "-s", "-S", "-m", "core.agents.restart_helper",
                    "--pid", str(OLD_PID), "--created", str(FT), "--task", TASK, "--result", str(result),
                    "--port", "8766"]
    assert rh.parse_args(argv[6:]) == rh.Args(OLD_PID, FT, TASK, result, 8766)  # what it writes, the helper reads


def test_the_restart_task_s_command_is_the_base_pythonw_isolated_with_only_from_request():
    """C2b: the helper is no longer spawned by the collector (no start_helper, no creation flags): Task Scheduler starts
    it through its own task, whose command carries no value at all (the values go through the request file)."""
    argv = rh.task_argv(Path("C:/Python/pythonw.exe"))
    assert argv == [str(Path("C:/Python/pythonw.exe")), "-E", "-s", "-S", "-m", "core.agents.restart_helper",
                    "--from-request"]
    assert tuple(argv[1:]) == autostart.RESTART_ARGUMENTS and not hasattr(rh, "start_helper")
    assert not hasattr(rh, "FLAGS")


WALK = r'''
import json, sqlite3, sys
opened = []
def refuse(*args, **kwargs):
    opened.append(1)
    raise RuntimeError("a store was opened")
sqlite3.connect = refuse
before = set(sys.modules)
from core.agents import restart_helper as rh
at_import = set(sys.modules) - before
rh._under_test = lambda: False  # this child only builds the parts: the runner is never called, no key is read
rh.real_deps(8766)
def no_key():
    raise OSError("no key read in this check")
assert rh.signed_health(8766, load_key=no_key)() is None  # the health check's first call: its lazy imports only
reached = set(sys.modules) - before
print(json.dumps({"import": sorted(at_import), "reached": sorted(reached), "opened": len(opened)}))
'''
# the package modules the helper may reach: the scheduler runner (autostart) and the signed health check (api.CollectorClient,
# api.load_app_key) with what they import; none opens a store when imported (sqlite3.connect is refused in the child)
HELPER_MAY_REACH = frozenset({
    'core', 'core.agents', 'core.agents.agents_settings', 'core.agents.alerts', 'core.agents.api',
    'core.agents.autostart', 'core.agents.channel', 'core.agents.cost_rate', 'core.agents.cursor', 'core.agents.eta',
    'core.agents.desk',  # 5.2 CM: api serves the desk file's view; rules and the desk file's reader, no store
    'core.agents.family',  # 5.2 FE: pure logic over projections and eta, as eta is
    'core.agents.hidden_runs', 'core.agents.paths', 'core.agents.projections', 'core.agents.projects',
    'core.agents.quiet',  # 5.2 SN/FO: agents_settings reads the snooze and focus file; pure rules, no store
    'core.agents.redact', 'core.agents.restart_helper', 'core.agents.salt', 'core.agents.schema',
    'core.agents.store', 'core.agents.stuck',
    'core.agents.test_scope',  # 5.2 SL: schema, projections and eta use its scope and checkout words; stdlib only (re, hashlib), no store
    'core.agents.winsec', 'core.agents.your_turn'
})


def test_the_modules_the_helper_reaches_are_stdlib_or_allowed_and_open_no_store():
    root = Path(rh.__file__).resolve().parents[2]
    done = children.run([sys.executable, "-E", "-s", "-S", "-c", WALK], cwd=root, capture_output=True, text=True,
                          timeout=120, env={k: v for k, v in os.environ.items() if not k.startswith("PYTHON")})
    assert done.returncode == 0, done.stderr[-2000:]
    seen = json.loads(done.stdout.strip().splitlines()[-1])
    assert seen["opened"] == 0

    def stdlib(name):
        top = name.split(".")[0]
        return top in sys.stdlib_module_names or top in sys.builtin_module_names

    package = [m for m in seen["import"] if not stdlib(m)]
    assert sorted(package) == ["core", "core.agents", "core.agents.restart_helper"]  # importing it reaches nothing else
    others = sorted(m for m in seen["reached"] if not stdlib(m) and m not in HELPER_MAY_REACH)
    assert others == [], others
    assert not {"core.agents.collector", "core.agents.launcher", "core.agents.launch_jobs"} & set(seen["reached"])


def test_filetime_text_is_local_time_or_unknown():
    assert rh.filetime_text(None) == "unknown" and rh.filetime_text(5) == "unknown" and rh.filetime_text(True) == "unknown"
    text = rh.filetime_text(rh.FILETIME_EPOCH + 10_000_000 * 1_800_000_000)
    assert len(text) == 19 and text[4] == "-" and text[13] == ":"


# --- the template and the schema ------------------------------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent.parent


def refuse(message):
    return ValueError(message)


def test_the_committed_restart_job_is_a_special_real_job_with_nothing_to_run():
    raw = (ROOT / "pipeline-templates" / "jobs" / "restart-collector.json").read_bytes()
    job = jobs.parse_job_template(json.loads(raw), raw, "restart-collector", refuse, own=True)
    assert job.special == jobs.SPECIAL_RESTART and job.env == "real" and job.params == () and job.commands == ()
    assert job.where is None and job.title == "Restart the collector"


@pytest.mark.parametrize("over,message", [
    ({"special": "reboot"}, "special kind"), ({"special": True}, "special kind"), ({"env": "sandbox"}, "special job"),
    ({"params": {"n": {"type": "bool", "default": True}}}, "special job"),
    ({"commands": [{"name": "x", "argv": ["python"], "cwd": ".", "timeout_s": 10, "check": "exit"}]}, "special job"),
    ({"where": {"worktree": "c"}}, "special job"),
])
def test_a_special_job_outside_its_shape_is_refused(over, message):
    doc = {"id": "restart-collector", "kind": "job", "title": "Restart the collector", "env": "real",
           "special": "collector-restart", "params": {}, "commands": [], **over}
    raw = json.dumps(doc).encode()
    with pytest.raises(ValueError, match=message):
        jobs.parse_job_template(doc, raw, "restart-collector", refuse, own=True)
    with pytest.raises(ValueError, match="dashboard"):
        jobs.parse_job_template(doc, raw, "restart-collector", refuse, own=False)


def job_result(**data):
    return schema.build_event("job.result", agent_kind=schema.AGENT_KIND_SCRIPT, native_key="launch:x:result",
                              ts="2026-11-22T10:00:00.000Z", observed_ts="2026-11-22T10:00:00.000Z",
                              run_id="0" * 8 + "-0000-4000-8000-" + "0" * 12,
                              data=data, source_kind="launcher", adapter_version="1.0.0", auth="internal")


def test_job_result_is_content_free_and_strict():
    launch = "11111111-1111-4111-8111-111111111111"
    for word in sorted(schema.RESTART_WORD):
        schema.validate_event(job_result(launch_id=launch, word=word, seconds=14))
    schema.validate_event(job_result(launch_id=launch, word="unreadable"))
    assert schema.c_fields("job.result") == frozenset() and "job.result" in schema.LAUNCH_TYPES
    assert set(schema.RESTART_WORD) == set(rh.RESULT_WORDS)
    for bad in ({"launch_id": launch, "word": "fine", "seconds": 1}, {"launch_id": launch, "word": "ok", "seconds": 3601},
                {"launch_id": launch, "word": "ok", "seconds": -1}, {"launch_id": launch, "word": "ok", "seconds": "1"},
                {"word": "ok"}, {"launch_id": launch, "word": "ok", "text": "Traceback"},
                {"launch_id": launch, "word": "ok", "path": "C:\\x"}):
        with pytest.raises(schema.SchemaError):
            schema.validate_event(job_result(**bad))
