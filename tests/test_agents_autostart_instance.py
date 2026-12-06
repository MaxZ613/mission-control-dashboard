"""Stage 3 A7: single instance holds for the logon task, and the task's exact command line works windowless.

Real collector subprocesses on synthetic temp trees (LOCALAPPDATA, --store, --secret-dir, the agent folders: all under
tmp_path), stopped by their own signed /shutdown or by their own pid tree (never by image name). Nothing is registered.
"""

import json
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
import children

import agents_a2_fixtures as a2
import pytest
from helpers import ROOT

from core.agents import autostart as au
from core.agents import channel, collector, winsec


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def log_lines(tmp: Path) -> list[str]:
    path = tmp / "mc" / "agents" / collector.LOG_FILE
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def refused(tmp: Path) -> list[str]:
    return [line for line in log_lines(tmp) if collector.INSTANCE_LINE in line]


def signed_shutdown(tmp: Path, port: int) -> bool:
    key = bytes.fromhex((tmp / "mc" / "app-secret").read_text(encoding="ascii").strip())
    header = channel.sign_request(key, "POST", "/shutdown", b"{}")
    request = urllib.request.Request(f"http://127.0.0.1:{port}/shutdown", data=b"{}", method="POST",
                                     headers={"X-MC-Auth": header, "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - loopback only
        raw = response.read()
        return channel.verify_response(key, header, response.status, raw, response.headers.get("X-MC-Auth-Response"))


def health_ok(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:  # noqa: S310
            return json.loads(response.read()) == {"ok": True}
    except OSError:
        return False


def test_a_second_background_start_exits_3_quietly_and_logs_one_line(tmp_path):
    port = free_port()
    first = a2.start_collector(tmp_path, "--background", port=port)
    try:
        assert a2.wait_for(lambda: health_ok(port))
        second = a2.run_collector(tmp_path, "--background", "--start-wait", "0", port=free_port())  # the logon task while one runs
        assert second.returncode == collector.EXIT_INSTANCE
        assert second.stdout == ""  # quiet: nothing on the console
        assert len(refused(tmp_path)) == 1
        third = a2.run_collector(tmp_path, "--once", "--start-wait", "0", channel=False)  # a manual start: the message, and one more line
        assert third.returncode == collector.EXIT_INSTANCE and "already running" in third.stdout
        assert len(refused(tmp_path)) == 2
        assert first.poll() is None  # the first one is untouched
        assert signed_shutdown(tmp_path, port)
        first.wait(timeout=15)
        assert first.returncode == collector.EXIT_OK
        assert first.stdout.read() == ""  # --background: the first one printed nothing either
    finally:
        a2.stop(first)
    assert not a2.leftovers()


def test_the_file_lock_alone_also_refuses_with_exit_3_and_one_line(tmp_path, monkeypatch):
    """Two logon sessions: the Local\\ mutex is per session, so only collector.lock holds the second one back."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    store = tmp_path / "mc" / "agents" / "events.sqlite3"
    store.parent.mkdir(parents=True)
    winsec.harden_dir(store.parent.parent)
    winsec.harden_dir(store.parent)
    monkeypatch.setattr(collector.NamedMutex, "acquire", lambda self: True)  # as if in another logon session
    held = collector.FileLock(store.parent / collector.LOCK_FILE)
    assert held.acquire()
    try:
        code = collector.main(["--store", str(store), "--secret-dir", str(tmp_path / "mc"), "--no-channel",
                               "--background", "--start-wait", "0", "--claude-dir", str(tmp_path / "claude"),
                               "--claude-data-dir", str(tmp_path / "cdata")],
                              env={"LOCALAPPDATA": str(tmp_path / "localappdata")})
    finally:
        held.release()
    assert code == collector.EXIT_INSTANCE
    assert len(refused(tmp_path)) == 1


def test_background_mode_prints_nothing_and_restores_the_console_afterwards(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(collector.NamedMutex, "acquire", lambda self: False)
    store = tmp_path / "s" / "events.sqlite3"
    args = ["--store", str(store), "--secret-dir", str(tmp_path / "mc"), "--no-channel", "--start-wait", "0"]
    assert collector.main(args + ["--background"], env={"LOCALAPPDATA": str(tmp_path)}) == collector.EXIT_INSTANCE
    assert capsys.readouterr().out == ""
    collector._say("after main")  # the same process, after main() returned: the console is back
    assert "after main" in capsys.readouterr().out
    assert collector.main(args, env={"LOCALAPPDATA": str(tmp_path)}) == collector.EXIT_INSTANCE
    assert "another collector is already running" in capsys.readouterr().out  # the flag did not stick


def test_the_refusal_line_needs_an_existing_private_folder(tmp_path):
    assert not collector.note_refused_start(tmp_path / "missing")
    assert not (tmp_path / "missing").exists()  # never created

    def broad(path):
        raise winsec.NotPrivate("synthetic")

    tmp_path.joinpath("broad").mkdir()
    assert not collector.note_refused_start(tmp_path / "broad", check=broad)
    assert not (tmp_path / "broad" / collector.LOG_FILE).exists()
    tmp_path.joinpath("ok").mkdir()
    assert collector.note_refused_start(tmp_path / "ok", check=lambda p: None)
    assert collector.note_refused_start(tmp_path / "ok", collector.PORT_LINE, check=lambda p: None)
    lines = (tmp_path / "ok" / collector.LOG_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and lines[0].endswith(collector.INSTANCE_LINE) and lines[1].endswith(collector.PORT_LINE)
    assert " INFO core.agents.collector " in lines[0]


def test_a_port_in_use_under_the_task_is_logged(tmp_path):
    port = free_port()
    with socket.socket() as squat:
        squat.bind(("127.0.0.1", port))
        squat.listen()
        result = a2.run_collector(tmp_path, "--background", "--start-wait", "0", port=port)
    assert result.returncode == collector.EXIT_PORT and result.stdout == ""
    assert any(collector.PORT_LINE in line for line in log_lines(tmp_path))


def test_the_parser_knows_the_background_flag():
    assert collector.parse_args(["--background"], env={}).background is True
    assert collector.parse_args([], env={}).background is False


def _task_command(tmp: Path, interpreter: Path) -> list[str]:
    """The registered program and arguments, plus the test-only folder flags (the real task uses the defaults)."""
    return [str(interpreter), *au.ARGUMENTS, "--once", "--no-channel", "--store", str(tmp / "mc" / "agents" / "events.sqlite3"),
            "--secret-dir", str(tmp / "mc"), "--claude-dir", str(tmp / "claude"), "--claude-data-dir", str(tmp / "cdata"),
            "--claude-3p-dir", str(tmp / "claude-3p"), "--claude-lab-dir", str(tmp / "lab")]  # A3d: never the real ones


@pytest.mark.parametrize("which", ["python.exe", "pythonw.exe"])
def test_the_task_command_runs_on_the_bare_base_interpreter(tmp_path, which):
    """The exact -E -s -S -m core.agents.collector --background, from the checkout folder (the task's working folder),
    on the base interpreter with NO site-packages: the collector needs only the standard library. pythonw.exe is the
    windowless one the task registers."""
    exe = au.base_pythonw().with_name(which)
    environment = a2.collector_env(tmp_path)
    done = children.run(_task_command(tmp_path, exe), cwd=ROOT, env=environment, capture_output=True, timeout=120,
                          check=False)
    assert done.returncode == collector.EXIT_OK, done.stderr[-400:]
    assert done.stdout == b"" and done.stderr == b""  # quiet
    assert (tmp_path / "mc" / "agents" / "events.sqlite3").exists()
    assert any(" start once=True " in line for line in log_lines(tmp_path))


def test_the_collector_imports_nothing_outside_the_standard_library(tmp_path):
    exe = au.base_pythonw().with_name("python.exe")
    probe = ("import sys, core.agents.collector, core.agents.autostart; "
             "base = sys.base_prefix.lower(); "
             "bad = sorted(n for n, m in sys.modules.items() if getattr(m, '__file__', None) "
             "and not m.__file__.lower().startswith(base) and not n.startswith('core')); print(bad)")
    done = children.run([str(exe), "-E", "-s", "-S", "-c", probe], cwd=ROOT, capture_output=True, text=True, timeout=60,
                          check=False)
    assert done.returncode == 0, done.stderr[-400:]
    assert done.stdout.strip() == "[]"
