"""F0: tools/demo_server.py, the deterministic backend every frontend session develops against. A dev tool, so these
tests are light: the bodies have the shape the real fetchers return, the scenarios give the panel states, the private
sample strings are in the bodies, and a real subprocess starts, answers, stops on stdin EOF and cleans up. It never uses
the network or a real project file (the conftest socket guard stays on; the subprocess has its own guards).
"""

import importlib.util
import json
import os
import subprocess
import sys
import time

import children
import pytest
from fastapi.testclient import TestClient
from helpers import HN_OK, NEWS_OK, ROOT, SYSTEM_OK, WEATHER_OK, finance_result, wait_until

import server
from core.agents import api as agents_api
from core.finance import TickerUnavailable
from test_main_process import EXIT_LIMIT_S, free_port

spec = importlib.util.spec_from_file_location("demo_server", ROOT / "tools" / "demo_server.py")
demo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo)

FAST = {"refresh_interval_s": 0.05, "hn_interval_s": 0.05, "news_interval_s": 0.05, "system_interval_s": 0.05,
        "allowed_hosts": {*server.LOOPBACK_HOSTS, "testserver"}}
CACHED = {"/api/weather": "weather", "/api/finance": "finance", "/api/finance/VOO": None, "/api/hn": "hn", "/api/news": "news",
          "/api/system": "system"}
CACHE_FIELDS = {"fetched_at", "stale", "error"}


def shape(value):
    """The key structure of a JSON value: dicts by key, a list by its first item (scalars do not matter)."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shape(value[0])] if value else []
    return None


@pytest.fixture
def client(tmp_path):
    started = []

    def make(scenario, **overrides):
        app = demo.build_app(scenario, tmp_path, start_refresher=overrides.pop("start_refresher", True), **{**FAST, **overrides})
        started.append(TestClient(app))
        started[-1].__enter__()
        return started[-1]

    yield make
    for each in started:
        each.__exit__(None, None, None)


def test_in_the_ok_scenario_every_route_answers_with_the_shape_of_the_real_fetchers_and_varies_with_time(client):
    api = client("ok")
    assert wait_until(lambda: all(api.get(path).status_code == 200 for path in CACHED), timeout=10)
    canonical = {"weather": {**WEATHER_OK, "location_name": "x"}, "hn": HN_OK, "news": NEWS_OK, "system": SYSTEM_OK}
    for path, key in CACHED.items():
        body = api.get(path).json()
        if key == "weather":  # the stage 1 shape at the top level, plus the per-place map (G5)
            places = body.pop("locations")
            assert set(body) - set(canonical["weather"]) - set(CACHE_FIELDS) == {"default", "errors", "capped"}
            assert [shape(place) for place in places.values()] == [shape({**canonical["weather"], **dict.fromkeys(CACHE_FIELDS)})]
            assert body["default"] in places
            body = {name: value for name, value in body.items() if name not in ("default", "errors", "capped")}
        if key in canonical:  # the demo body's keys are exactly the real shape plus the cache fields
            assert shape(body) == shape({**canonical[key], **dict.fromkeys(CACHE_FIELDS)}), path
    voo = api.get("/api/finance").json()["tickers"]["VOO"]
    real_ticker = finance_result({"VOO": 1.0})["tickers"]["VOO"]
    assert set(voo) == set(real_ticker) | CACHE_FIELDS and len(voo["history"]) == 30 and voo["history_period"] == "1d"
    assert set(api.get("/api/finance/VOO").json()) == set(real_ticker) | CACHE_FIELDS
    assert len(api.get("/api/hn").json()["stories"]) == 5 and len(api.get("/api/news").json()["headlines"]) == 15
    system = api.get("/api/system").json()
    assert 15 <= system["cpu_pct"] <= 45 and 65 <= system["ram_pct"] <= 75 and system["disk_pct"] == 88.0
    assert api.get("/api/pipeline-log").json()["file_found"] and api.get("/api/deadlines/archive").json()["file_found"]
    health = api.get("/api/health").json()
    assert health["status"] == "ok" and health["deadlines"]["file_found"] and not health["deadlines"]["prune_enabled"]
    # deterministic and gently varying: the same elapsed time gives the same body, a later time a different one
    first = demo.make_fetchers(elapsed=lambda: 100.0)
    second = demo.make_fetchers(elapsed=lambda: 100.0)
    assert first["system"]() == second["system"]() and set(first) == {"weather", "finance", "hn", "news", "system"}
    later = demo.make_fetchers(elapsed=lambda: 107.0)
    assert later["system"]() != first["system"]()
    prices = [demo.make_fetchers(elapsed=lambda t=t: t)["finance"]()["tickers"]["VOO"]["price"] for t in range(0, 2000, 50)]
    assert max(prices) / min(prices) < 1.02 and len(set(prices)) > 10  # within about 1%, and moving
    weather = demo.make_fetchers()["weather"]
    temperatures = [weather()["temperature"] for _ in range(6)]
    assert all(abs(round(b - a, 1)) == 0.1 for a, b in zip(temperatures, temperatures[1:], strict=False))  # a tenth of a degree a poll


def test_the_deadlines_cover_every_state_one_of_them_an_invalid_range(client):
    api = client("ok")
    body = api.get("/api/deadlines").json()
    assert body["file_found"] and body["skipped_lines"] == 0
    assert sorted((task["state"], task["status"]) for task in body["tasks"]) == sorted([
        ("pending", "green"), ("active", "green"), ("active", "yellow"), ("active", "red"), ("grace", "red"),
        ("completed", "completed"), ("invalid_range", "red")])
    archive = api.get("/api/deadlines/archive").json()
    assert {entry["label"] for entry in archive["entries"]} == {"COMPLETED / PRUNED (>1H POST-DEADLINE)", "COMPLETED (100% Score)"}
    entries = api.get("/api/pipeline-log").json()["entries"]
    assert 28 <= len(entries) <= 32 and entries[0]["time"] is None  # a stray line without a timestamp
    assert any("re-joins" in entry["raw"] and entry["time"] for entry in entries)  # the fragment joined the entry above it
    assert len({tuple(entry["tags"]) for entry in entries}) >= 3  # mixed tags


def test_in_the_unavailable_scenario_the_cached_routes_answer_503_in_the_one_error_shape(client):
    api = client("unavailable")
    assert wait_until(lambda: api.get("/api/health").json()["caches"]["system"]["error"] is not None, timeout=10)
    assert wait_until(lambda: all(c["error"] == "demo: source unavailable" for c in api.get("/api/health").json()["caches"].values()), timeout=10)
    for path in CACHED:
        response = api.get(path)
        assert response.status_code == 503, path
        detail = response.json()["detail"]
        assert set(response.json()) == {"detail"} and set(detail) == {"message", "error"} and detail["message"].endswith("not available yet")
    assert api.get("/api/weather").json()["detail"]["error"] == "demo: source unavailable"


def test_in_the_stale_and_error_scenarios_a_source_fails_after_succeeding_and_keeps_its_data(client):
    api = client("stale", start_refresher=False)
    assert api.get("/api/weather").status_code == 503  # nothing fetched yet (no refresher)
    first = api.post("/api/weather/refresh")
    assert first.status_code == 200 and first.json()["stale"] is False
    second = api.post("/api/weather/refresh")  # the second fetch fails: the data stays, flagged stale with the reason
    assert second.status_code == 200 and second.json()["stale"] is True and second.json()["error"] == "demo: source went down"
    assert second.json()["temperature"] == first.json()["temperature"]
    alternating = client("error", start_refresher=False)
    states = [alternating.post("/api/hn/refresh").json()["stale"] for _ in range(4)]
    assert states == [False, True, False, True]


def test_the_leak_scenarios_fail_only_finance_and_their_error_names_a_tracked_symbol(client):
    """F5: the real finance error names the ticker ("VOO: last_price invalid"); the privacy scan needs the same."""
    assert demo.LEAK_ERROR == "VOO: last_price invalid" and "VOO" in demo.PRIVATE_SYMBOLS
    gone = client("leak-unavailable", start_refresher=False)
    refused = gone.post("/api/finance/refresh")
    assert refused.status_code == 503 and refused.json()["detail"]["error"] == demo.LEAK_ERROR
    assert gone.post("/api/weather/refresh").status_code == 200  # only finance is broken
    stale = client("leak-stale", start_refresher=False)
    assert stale.post("/api/finance/refresh").json()["stale"] is False
    second = stale.post("/api/finance/refresh").json()
    assert second["stale"] is True and second["error"] == demo.LEAK_ERROR and second["tickers"]["VOO"]["price"] > 0
    assert stale.post("/api/hn/refresh").json()["stale"] is False
    assert stale.post("/api/hn/refresh").json()["stale"] is False  # hn keeps succeeding


def test_the_finance_history_is_a_smooth_curve_that_ends_at_the_current_price():
    for t in (0.0, 123.0, 4000.0):
        for ticker in demo.make_fetchers(elapsed=lambda t=t: t)["finance"]()["tickers"].values():
            history = ticker["history"]
            assert len(history) == 30 and history[-1] == ticker["price"]
            steps = [abs(b - a) for a, b in zip(history, history[1:], strict=False)]
            assert max(steps) < 0.0012 * ticker["price"]  # no step above ~0.1%: a gentle line, not noise
            assert ticker["session_high"] == max(history) and ticker["session_low"] == min(history)


def test_the_finance_history_times_are_five_minutes_apart_and_end_now():
    from datetime import datetime, timezone

    moment = datetime(2026, 11, 12, 15, 0, 7, tzinfo=timezone.utc)
    for ticker in demo.make_fetchers(elapsed=lambda: 0.0, now=lambda: moment)["finance"]()["tickers"].values():
        times = ticker["history_times"]
        assert len(times) == len(ticker["history"]) == 30 and times[-1] == int(moment.timestamp())
        assert {b - a for a, b in zip(times, times[1:], strict=False)} == {300}


def test_the_live_log_thread_appends_lines_in_the_real_format_until_stopped(tmp_path):
    import threading
    from datetime import datetime

    log = tmp_path / "pipeline.log"
    log.write_text("[10:00:00] [DASHBOARD] [CLAUDE] first\n", encoding="utf-8")
    stop = threading.Event()
    thread = demo.keep_log_growing(log, 0.02, stop, now=lambda: datetime(2026, 1, 1, 12, 34, 56))
    try:
        assert wait_until(lambda: len(log.read_text(encoding="utf-8").splitlines()) >= 4, timeout=5)
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive() and thread.daemon
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0].endswith("first") and lines[1] == f"[12:34:56] [DEMO] [BACKEND] Heartbeat 1: {demo.LOG_WORDS[1]} processed"
    assert all(line.startswith("[") for line in lines)


def test_the_slow_scenario_delays_each_fetch_and_an_unknown_scenario_is_refused(monkeypatch):
    slept = []
    monkeypatch.setattr(demo.time, "sleep", slept.append)
    assert demo.with_scenario("slow", lambda: {"ok": 1})() == {"ok": 1} and slept == [3.0]
    monkeypatch.setenv("DEMO_SCENARIO", "sideways")
    with pytest.raises(SystemExit) as exited:
        demo.scenario_from_env()
    assert all(name in str(exited.value.code) for name in demo.SCENARIOS) and "DEMO_SCENARIO" in str(exited.value.code)
    monkeypatch.delenv("DEMO_SCENARIO")
    assert demo.scenario_from_env() == "ok"
    with pytest.raises(ValueError):
        demo.build_app("sideways", ROOT / "tests" / "fixtures" / "no-such-dir")


def test_every_private_sample_string_appears_in_the_ok_bodies(client):
    api = client("ok")
    paths = [*CACHED, "/api/deadlines", "/api/deadlines/archive", "/api/pipeline-log", "/api/projects",  # P0: the repo names
             "/api/stage-progress",  # wi-e: the step names
             "/api/git"]  # wi-c: their branches and the fake gh's PR titles
    assert wait_until(lambda: all(api.get(path).status_code == 200 for path in paths), timeout=10)
    text = " ".join(api.get(path).text for path in paths)
    # A3: the agents' project labels come from the signed routes (the demo signer's key, as the browser sends it)
    # A3c: the folder-name suggestions ride on the projects answer
    for path in ("/api/agents/live?privacy=off", "/api/agents/attention?privacy=off", "/api/agents/projects?privacy=off"):
        answer = api.get(path, headers={"X-MC-Auth": agents_api.sign_api_request(agents_api.DEMO_KEY, "GET", path)})
        assert answer.status_code == 200 and answer.headers.get("X-MC-Auth-Response")
        text += " " + answer.text
    assert [s for s in demo.PRIVATE_STRINGS if s not in text and s not in demo.NEVER_SERVED] == []
    assert [s for s in demo.NEVER_SERVED if s in text] == []  # wi-e: a hidden brief stem is never served, even at off
    assert set(demo.DEMO_STEP_NAMES) | set(demo.NEVER_SERVED) <= set(demo.PRIVATE_STRINGS)
    assert len(set(demo.PRIVATE_STRINGS)) == len(demo.PRIVATE_STRINGS) and all(len(s) >= 10 for s in demo.PRIVATE_STRINGS)
    assert {"Mission Control (demo)", "Website (demo)"} <= set(demo.PRIVATE_STRINGS) and set(demo.PRIVATE_SYMBOLS) == {"VOO", "SCHD"}


GUARDED_RUNNER = """
import os, runpy, socket, sys
from pathlib import Path
ROOT = Path({root!r})
REAL = {{str(p.resolve()).lower() for p in (ROOT / "deadlines.txt", ROOT / "deadlines_archive.txt", ROOT / "gcp-key.json")}}
REAL.add(str(Path({pipeline_log!r}).resolve()).lower())  # the real pipeline.log, worked out from the home folder at run time

def guard(event, args):  # fail closed: opening a real project file ends the process with code 97
    if event == "open" and args and not isinstance(args[0], int):
        try:
            name = str(Path(os.fsdecode(args[0])).resolve()).lower()
        except Exception:
            return
        if name in REAL:
            sys.stderr.write("REAL FILE GUARD\\n"); sys.stderr.flush(); os._exit(97)
sys.addaudithook(guard)

real_connect = socket.socket.connect
def no_network(self, address):  # any non-loopback connection ends the process with code 98
    if not (isinstance(address, tuple) and address and address[0] in ("127.0.0.1", "::1", "localhost")):
        sys.stderr.write("NETWORK GUARD\\n"); sys.stderr.flush(); os._exit(98)
    return real_connect(self, address)
socket.socket.connect = no_network
def no_dns(host, *args, **kwargs):
    if host not in ("127.0.0.1", "::1", "localhost"):
        sys.stderr.write("NETWORK GUARD\\n"); sys.stderr.flush(); os._exit(98)
    return real_getaddrinfo(host, *args, **kwargs)
real_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = no_dns
sys.argv = [{script!r}, *sys.argv[1:]]
runpy.run_path({script!r}, run_name="__main__")
"""


def test_the_demo_script_runs_as_a_process_with_no_network_and_no_real_file_stops_on_stdin_eof_and_removes_its_temp_dir(tmp_path):
    import urllib.request

    import psutil
    from helpers import kill_tree

    runner = tmp_path / "runner.py"
    script = ROOT / "tools" / "demo_server.py"
    runner.write_text(GUARDED_RUNNER.format(root=str(ROOT), script=str(script), pipeline_log=os.path.join(
        os.path.expanduser("~"), ".gemini", "antigravity", "scratch", "pipeline.log")), encoding="utf-8")
    temp = tmp_path / "temp"
    temp.mkdir()
    port = free_port()
    env = {**os.environ, "DASHBOARD_PORT": str(port), "TEMP": str(temp), "TMP": str(temp), "TMPDIR": str(temp)}
    env.pop("DEMO_SCENARIO", None)
    out, err = open(tmp_path / "out.txt", "wb"), open(tmp_path / "err.txt", "wb")
    proc = children.spawn([sys.executable, str(runner), "--exit-on-stdin-eof"], cwd=tmp_path, env=env, stdin=subprocess.PIPE, stdout=out,
                          stderr=err, creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))

    def get(path):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
            return response.status, json.loads(response.read())

    def answering():
        try:
            return get("/api/health")[0] == 200
        except OSError:
            return False

    try:
        assert wait_until(answering, timeout=60), (tmp_path / "err.txt").read_text(errors="replace")[-400:]
        assert wait_until(lambda: all(get(path)[0] == 200 for path in ("/api/weather", "/api/finance", "/api/hn", "/api/news", "/api/system")), timeout=20)
        made = [p for p in temp.iterdir() if not p.name.startswith("tmp")]  # (wi-c: safe_git's short-lived output files)
        assert made and all(p.name.startswith("dashboard-demo-") for p in made)  # its files are there
        projects = get("/api/projects")[1]  # P0: the two demo repos were made at start, in that temp directory
        assert [p["name"] for p in projects["projects"]] == ["Mission Control (demo)", "Website (demo)"]
        assert [d.name for d in made[0].iterdir() if (d / ".git").is_dir()] != []
        family = [proc.pid] + [p.pid for p in psutil.Process(proc.pid).children(recursive=True)]
        began = time.monotonic()
        proc.stdin.close()
        proc.wait(timeout=EXIT_LIMIT_S + 10)
        assert time.monotonic() - began < EXIT_LIMIT_S and proc.returncode == 0  # (97 / 98 would be a guard firing)
        assert wait_until(lambda: not any(psutil.pid_exists(pid) for pid in family), timeout=10)
        assert list(temp.iterdir()) == []  # its temp directory is gone
    finally:
        kill_tree(proc)
        out.close()
        err.close()
    log = (tmp_path / "err.txt").read_text(errors="replace")
    assert "GUARD" not in log and "traceback" not in log.lower()


def test_the_demo_deadlines_are_rewritten_so_every_state_stays_present_for_hours(tmp_path):
    import threading
    from datetime import datetime, timedelta

    from core.deadlines import read_deadlines

    path = tmp_path / "deadlines.txt"
    t0 = datetime(2026, 11, 13, 12, 0)
    demo.write_deadlines(path, t0)

    def states(now):
        return sorted((task["state"], task["status"]) for task in read_deadlines(path, now)["tasks"])

    every = sorted([("pending", "green"), ("active", "green"), ("active", "yellow"), ("active", "red"), ("grace", "red"),
                    ("completed", "completed"), ("invalid_range", "red")])
    assert states(t0) == every
    assert states(t0 + timedelta(hours=3)) != every  # left alone, the states drift (grace is hidden, red has become grace)
    clock = [t0 + timedelta(hours=3)]
    stop = threading.Event()
    thread = demo.keep_deadlines_fresh(path, 0.02, stop, now=lambda: clock[0])
    try:
        assert wait_until(lambda: states(clock[0]) == every, timeout=5)  # a rewrite from the daemon thread restores them
        assert thread.daemon and not list(tmp_path.glob("*.tmp"))  # atomic: no temp file left behind
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive()


def test_stale_demo_temp_dirs_are_swept_at_start_but_a_running_demo_and_other_names_are_not(tmp_path):
    import psutil

    finished = children.run([sys.executable, "-c", "pass"])  # a pid that is gone
    assert finished.returncode == 0
    gone = children.spawn([sys.executable, "-c", "pass"])
    gone.wait()
    assert not psutil.pid_exists(gone.pid)

    def make(name, pid=None, age_s=0.0):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "secret.txt").write_text("Demo Secret Task Alpha")
        if pid is not None:
            (directory / "owner.pid").write_text(str(pid))
        if age_s:
            old = time.time() - age_s
            os.utime(directory, (old, old))
        return directory

    stale, running = make("dashboard-demo-stale", gone.pid), make("dashboard-demo-running", os.getpid())
    old_orphan, new_orphan = make("dashboard-demo-oldorphan", age_s=7200), make("dashboard-demo-neworphan")
    garbled = make("dashboard-demo-garbled")
    (garbled / "owner.pid").write_text("not a pid")
    other = make("something-else", gone.pid)
    plain_file = tmp_path / "dashboard-demo-file"
    plain_file.write_text("x")
    removed = demo.sweep_stale_dirs(tmp_path)
    assert sorted(removed) == ["dashboard-demo-oldorphan", "dashboard-demo-stale"]
    assert not stale.exists() and not old_orphan.exists()
    assert running.exists() and new_orphan.exists() and garbled.exists() and other.exists() and plain_file.exists()


@pytest.mark.skipif(os.name != "nt", reason="CTRL_BREAK_EVENT is Windows only")
def test_ctrl_break_on_the_demo_still_removes_its_temp_dir_and_a_killed_demos_leftover_is_swept_at_the_next_start(tmp_path):
    import urllib.request

    from helpers import kill_tree

    leftover = tmp_path / "temp" / "dashboard-demo-leftover"
    leftover.mkdir(parents=True)
    (leftover / "owner.pid").write_text("999999")  # no such process
    env = {**os.environ, "DASHBOARD_PORT": str(free_port()), "TEMP": str(tmp_path / "temp"), "TMP": str(tmp_path / "temp")}
    out = open(tmp_path / "err.txt", "wb")
    proc = children.spawn([sys.executable, str(ROOT / "tools" / "demo_server.py")], env=env, stdout=out, stderr=out,
                          creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)

    def answering():
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{env['DASHBOARD_PORT']}/api/health", timeout=5) as response:
                return response.status == 200
        except OSError:
            return False

    try:
        assert wait_until(answering, timeout=60), (tmp_path / "err.txt").read_text(errors="replace")[-400:]
        assert not leftover.exists()  # swept at this start
        assert [p.name for p in (tmp_path / "temp").iterdir()]  # this run's own directory is there
        import signal

        proc.send_signal(signal.CTRL_BREAK_EVENT)
        proc.wait(timeout=EXIT_LIMIT_S + 10)
        assert list((tmp_path / "temp").iterdir()) == []  # no private sample strings left behind
    finally:
        kill_tree(proc)
        out.close()


@pytest.mark.skipif(os.name != "nt", reason="a directory junction needs no privilege on Windows only")
def test_the_sweep_never_follows_a_junction_out_of_the_temp_dir(tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "owner.pid").write_text("999999")  # looks stale
    (victim / "precious.txt").write_text("keep me")
    parent = tmp_path / "temp"
    parent.mkdir()
    made = children.run(["cmd", "/c", "mklink", "/J", str(parent / "dashboard-demo-link"), str(victim)], capture_output=True)
    assert made.returncode == 0, made.stderr
    try:
        assert demo.sweep_stale_dirs(parent) == []
        assert (victim / "precious.txt").read_text() == "keep me"
    finally:
        os.rmdir(parent / "dashboard-demo-link")  # removes the junction itself, never its target


def test_a_rewrite_keeps_what_the_user_marked_or_unmarked(tmp_path):
    from datetime import datetime, timedelta

    from core.deadlines import read_deadlines

    path = tmp_path / "deadlines.txt"
    t0 = datetime(2026, 11, 13, 12, 0)
    demo.write_deadlines(path, t0)
    flags = demo.read_completed_flags(path)
    assert flags[demo.DEADLINE_NAMES[5]] is True and sum(flags.values()) == 1 and len(flags) == 7
    flags = {**flags, demo.DEADLINE_NAMES[1]: True, demo.DEADLINE_NAMES[5]: False}  # the user: ticked Bravo, unticked Foxtrot
    demo.write_deadlines(path, t0 + timedelta(minutes=5), flags)
    done = {task["name"] for task in read_deadlines(path, t0 + timedelta(minutes=5))["tasks"] if task["completed"]}
    assert done == {demo.DEADLINE_NAMES[1]}
    assert demo.read_completed_flags(tmp_path / "missing.txt") == {}


def test_the_demo_app_writes_a_completion_to_its_own_temp_file_only(client, tmp_path):
    api = client("ok", start_refresher=False)
    path = tmp_path / "deadlines.txt"
    assert path.parent == tmp_path and str(path) != str(ROOT / "deadlines.txt")
    task = next(t for t in api.get("/api/deadlines").json()["tasks"] if t["state"] == "active")
    response = api.post(f"/api/deadlines/{task['id']}/complete", headers={"Origin": "http://tauri.localhost"})
    assert response.status_code == 200
    assert next(t for t in response.json()["tasks"] if t["id"] == task["id"])["completed"] is True
    assert sum(demo.read_completed_flags(path).values()) == 2  # the plan's Foxtrot and this one
    assert api.post(f"/api/deadlines/{task['id']}/complete").status_code == 403


# --- widget settings in the demo ----------------------------------------------------------------------------------------

ORIGIN = {"Origin": "http://tauri.localhost"}


def test_the_demo_fetchers_follow_the_settings_and_stay_deterministic():
    fetchers = demo.make_fetchers(elapsed=lambda: 10.0)
    default = fetchers["finance"]()
    assert list(default["tickers"]) == ["VOO", "SCHD"]  # no settings: today's behaviour
    custom = demo.make_fetchers(elapsed=lambda: 10.0)["finance"]({"symbols": ["AAPL", "VOO", "ZZTOP"]})
    assert list(custom["tickers"]) == ["AAPL", "VOO", "ZZTOP"] and custom["tickers"]["AAPL"]["name"] == "AAPL DEMO CO"
    assert custom["tickers"]["VOO"]["name"] == "VANGUARD S&P 500 ETF"
    again = demo.make_fetchers(elapsed=lambda: 10.0)["finance"]({"symbols": ["AAPL"]})
    assert again["tickers"]["AAPL"]["price"] == custom["tickers"]["AAPL"]["price"]  # not Python's per-process hash()
    assert demo.demo_price("AAPL") != demo.demo_price("MSFT") and demo.demo_price("VOO") == 612.34


def test_the_demo_weather_names_the_place_and_the_source_follows_the_station():
    fetch = demo.make_fetchers()["weather"]
    boston = fetch()
    assert (boston["location_name"], boston["source"]) == ("Boston, MA", "KBOS_METAR")
    paris = fetch({"location": {"name": "Paris, France", "latitude": 48.85, "longitude": 2.35, "station": "LFPG"}})
    openmeteo = fetch({"location": {"name": "Parisville", "latitude": 46.2, "longitude": -71.8, "station": None}})
    assert (paris["location_name"], paris["source"]) == ("Paris, France", "LFPG_METAR") and openmeteo["source"] == "OPEN_METEO"
    assert paris["temperature"] != boston["temperature"]


def test_the_fake_geocoder_station_finder_and_symbol_lookup():
    assert [p["name"] for p in demo.demo_geocoder("pari")] == ["Paris", "Parisville"]
    assert [(p["admin1"]) for p in demo.demo_geocoder("Springfield")] == ["Illinois", "Massachusetts"]
    assert demo.demo_geocoder("qqqq") == [] and set(demo.demo_geocoder("Tokyo")[0]) == {"name", "admin1", "country", "latitude", "longitude"}
    assert demo.demo_station_finder(48.8534, 2.3488) == "LFPG" and demo.demo_station_finder(46.2, -71.8) is None and demo.demo_station_finder(0, 0) is None
    assert demo.demo_ticker_fetcher("AAPL")["symbol"] == "AAPL"
    with pytest.raises(TickerUnavailable):
        demo.demo_ticker_fetcher("ZZTOP")


def test_the_settings_file_lives_in_the_temp_directory_and_a_put_updates_the_stream_data(client, tmp_path):
    api = client("ok")
    assert wait_until(lambda: api.get("/api/weather").status_code == 200, timeout=10)
    assert api.get("/api/weather").json()["location_name"] == "Boston, MA"
    assert api.get("/api/geocode", params={"q": "pari"}).json()[1]["name"] == "Parisville"
    assert api.get("/api/finance/AAPL").status_code == 200 and api.get("/api/finance/ZZTOP").status_code == 404
    response = api.put("/api/widget-settings/weather", json={"location": {"name": "Paris, France", "latitude": 48.8534, "longitude": 2.3488}}, headers=ORIGIN)
    assert response.status_code == 200 and response.json()["location"]["station"] == "LFPG"
    assert api.put("/api/widget-settings/markets", json={"symbols": ["aapl", "msft"]}, headers=ORIGIN).status_code == 200
    assert (tmp_path / "dashboard-settings.json").is_file()
    assert wait_until(lambda: api.get("/api/weather").json().get("location_name") == "Paris, France", timeout=10)
    assert wait_until(lambda: list(api.get("/api/finance").json().get("tickers", {})) == ["AAPL", "MSFT"], timeout=10)
    assert api.get("/api/weather").json()["source"] == "LFPG_METAR"


def test_the_default_place_name_is_a_private_string_a_privacy_scan_looks_for():
    assert demo.DEMO_PLACES == ("Boston, MA",) and "Boston, MA" in demo.PRIVATE_STRINGS


# --- per-card settings in the demo (stage 2 G5) -------------------------------------------------------------------------------


def two_cards_document():
    def item(item_id, widget, x, settings):
        return {"id": item_id, "widget": widget, "x": x, "y": 0, "w": 3, "h": 4, "settings": settings}

    paris = {"name": "Paris, France", "latitude": 48.8534, "longitude": 2.3488}
    boston = {"name": "Boston, MA", "latitude": 42.37, "longitude": -71.11}
    items = [item("m1", "markets", 0, {"symbols": ["AAPL"]}), item("m2", "markets", 3, {"symbols": ["MSFT", "VOO"]}),
             item("w1", "weather", 6, {"location": boston}), item("w2", "weather", 9, {"location": paris})]
    return {"version": 2, "active": "pair", "layouts": [{"id": "pair", "name": "Pair", "hint": "", "items": items}]}


def test_the_demo_serves_the_union_of_two_markets_cards_and_two_weather_cards(client):
    api = client("ok")
    assert api.put("/api/layouts", json=two_cards_document(), headers=ORIGIN).status_code == 200
    assert wait_until(lambda: api.get("/api/finance").status_code == 200 and {"AAPL", "MSFT", "VOO", "SCHD"} <= set(api.get("/api/finance").json()["tickers"]), timeout=10)
    assert wait_until(lambda: api.get("/api/weather").status_code == 200 and len(api.get("/api/weather").json().get("locations", {})) == 2, timeout=10)
    weather = api.get("/api/weather").json()
    readings = weather["locations"]
    assert set(readings) == {"4237_-7111", "4885_235"} and weather["default"] == "4237_-7111"
    assert readings["4237_-7111"]["location_name"] == "Boston, MA" and readings["4885_235"]["location_name"] == "Paris, France"
    assert readings["4237_-7111"]["source"] == "KBOS_METAR" and readings["4885_235"]["source"] == "LFPG_METAR"  # the server found Paris's station
    assert readings["4237_-7111"]["temperature"] != readings["4885_235"]["temperature"]
    assert weather["temperature"] == readings["4237_-7111"]["temperature"]  # the top level is the default place's reading
    assert api.get("/api/finance").json()["capped"] == []


def test_the_demo_caps_a_layout_past_sixteen_symbols(client):
    api = client("ok")
    names = [f"ZY{n:02d}" for n in range(1, 18)]
    cards = [{"id": f"m{n}", "widget": "markets", "x": 0, "y": 4 * n, "w": 4, "h": 4, "settings": {"symbols": names[n * 6 : n * 6 + 6]}} for n in range(3)]
    document = {"version": 2, "active": "many", "layouts": [{"id": "many", "name": "Many", "hint": "", "items": cards}]}
    assert api.put("/api/layouts", json=document, headers=ORIGIN).status_code == 200
    def settled():
        body = api.get("/api/finance").json() if api.get("/api/finance").status_code == 200 else {}
        return body.get("capped") == names[16:] and set(body.get("tickers", {})) == set(names[:16])

    assert wait_until(settled, timeout=10)
