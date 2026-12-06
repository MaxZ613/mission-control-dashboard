"""Stage 3 A5: tools/agents_hooks.py and core/agents/hook_settings.py, against TEMP homes only.

A write guard (an audit hook armed for every test in this module) fails any open, rename, replace, remove or mkdir under the
REAL ~/.claude, ~/.gemini or ~/.codex, and USERPROFILE, HOME and LOCALAPPDATA point at temp folders, so even a default path
lands in tmp. No test reads or writes the user's settings.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest
from helpers import ROOT

from core.agents import hook_forward, hook_settings

spec = importlib.util.spec_from_file_location("agents_hooks_tool", ROOT / "tools" / "agents_hooks.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

# --- the write guard ---------------------------------------------------------------------------------------------------------
_REAL_HOMES = {os.environ.get(name) for name in ("USERPROFILE", "HOME")} | {os.path.expanduser("~")}
FORBIDDEN = tuple(os.path.normcase(os.path.join(home, sub)) for home in _REAL_HOMES if home
                  for sub in (".claude", ".gemini", ".codex"))
_armed = [False]
touched: list[str] = []


class RealHomeTouched(AssertionError):
    pass


def _forbidden(value) -> bool:
    try:
        name = os.path.normcase(os.path.abspath(os.fsdecode(value)))
    except (TypeError, ValueError):
        return False
    return any(name == root or name.startswith(root + os.sep) for root in FORBIDDEN)


def _guard(event, args):
    if not _armed[0] or event not in ("open", "os.rename", "os.replace", "os.remove", "os.mkdir", "os.rmdir",
                                      "os.truncate", "shutil.copyfile", "shutil.move", "os.listdir", "os.scandir",
                                      "os.chmod"):
        return
    for value in args[:2]:
        if isinstance(value, (str, bytes, os.PathLike)) and _forbidden(value):
            touched.append(event)
            raise RealHomeTouched(f"{event} under a real agent home")


sys.addaudithook(_guard)


@pytest.fixture(autouse=True)
def temp_home(tmp_path, monkeypatch):
    home, local = tmp_path / "home", tmp_path / "localappdata"
    home.mkdir()
    local.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("MC_COLLECTOR_PORT", raising=False)
    monkeypatch.setattr(tool, "collector_health", lambda port, key, timeout=3.0: (False, None))  # no collector here
    _armed[0] = True
    try:
        yield home
    finally:
        _armed[0] = False
    assert touched == [], "a real agent home was touched"


def run(*argv, out=None):
    lines = []
    code = tool.main(list(argv), env=dict(os.environ), out=(out or lines.append))
    return code, "\n".join(lines)


def settings_of(home: Path) -> Path:
    return home / ".claude" / "settings.json"


def args_for(tmp_path) -> list[str]:
    return ["--mc-dir", str(tmp_path / "localappdata" / "MissionControl")]


USER_SETTINGS = (
    '{\r\n'
    '    "$schema": "https://json.schemastore.org/claude-code-settings.json",\r\n'
    '    "model": "opus",\r\n'
    '    "permissions": {\r\n        "allow": ["Bash(git status)", "Read(./**)"],\r\n        "deny": []\r\n    },\r\n'
    '    "env": {"FOO": "b\\u00e4r", "N": "1.50"},\r\n'
    '    "hooks": {\r\n'
    '        "Stop": [\r\n'
    '            {"hooks": [{"type": "command", "command": "say done"}]}\r\n'
    '        ],\r\n'
    '        "PreToolUse": [\r\n'
    '            {\r\n                "matcher": "Bash",\r\n'
    '                "hooks": [{"type": "command", "command": "python C:/mine/hook_forward.py --audit"}]\r\n'
    '            }\r\n'
    '        ]\r\n'
    '    },\r\n'
    '    "statusLine": {"type": "command", "command": "echo hi"},\r\n'
    '    "cleanupPeriodDays": 30\r\n'
    '}\r\n')


# --- the guard itself -----------------------------------------------------------------------------------------------------------
def test_the_guard_blocks_the_real_home():
    real = next(iter(FORBIDDEN))
    with pytest.raises(RealHomeTouched):
        open(os.path.join(real, "settings.json"), "rb")
    touched.clear()
    assert Path.home() != Path(sorted(_REAL_HOMES - {None})[0])  # the temp home is in effect


# --- install --------------------------------------------------------------------------------------------------------------------
def test_install_with_no_settings_file_creates_one_with_only_our_entries(temp_home, tmp_path):
    code, out = run("install", *args_for(tmp_path))
    assert code == 0, out
    text = settings_of(temp_home).read_text(encoding="utf-8")
    data = json.loads(text)
    assert list(data) == ["hooks"] and list(data["hooks"]) == list(hook_settings.EVENTS)
    for event, groups in data["hooks"].items():
        assert groups == [{"hooks": [{"type": "command", "command": groups[0]["hooks"][0]["command"], "timeout": 2,
                                       "async": True, "onFailure": "continue"}]}]
        assert groups[0]["hooks"][0]["command"].endswith("hook_forward.py " + hook_forward.MARKER)
    mc = tmp_path / "localappdata" / "MissionControl"
    assert (mc / "hooks" / "hook_forward.py").read_bytes() == tool.FORWARDER_SOURCE.read_bytes()
    assert len((mc / "ingest-token").read_text(encoding="ascii").strip()) == 64
    assert json.loads((mc / "hooks" / "installed.json").read_text(encoding="utf-8"))["events"] == list(hook_settings.EVENTS)
    assert not list(settings_of(temp_home).parent.glob("*.mc-backup-*"))  # nothing to back up
    assert "installed in" in out and "Stop" in out


def test_the_command_runs_unquoted_in_any_shell(temp_home, tmp_path):
    run("install", *args_for(tmp_path))
    command = json.loads(settings_of(temp_home).read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][0]["command"]
    python, i, s, forwarder, marker = command.split(" ")
    assert (i, s, marker) == ("-I", "-S", hook_forward.MARKER)
    for path in (python, forwarder):
        assert tool.SAFE_PATH_RX.fullmatch(path) and Path(path).exists()
    assert '"' not in command and "'" not in command and "\\" not in command


def test_install_preserves_the_users_file_byte_for_byte_apart_from_our_entries(temp_home, tmp_path):
    path = settings_of(temp_home)
    path.parent.mkdir()
    path.write_bytes(USER_SETTINGS.encode("utf-8"))
    code, out = run("install", *args_for(tmp_path))
    assert code == 0, out
    after = path.read_bytes().decode("utf-8")
    assert hook_settings.remove(after) == USER_SETTINGS  # cutting our entries out gives back every byte
    before, now = json.loads(USER_SETTINGS), json.loads(after)
    assert list(now) == list(before)  # key order kept
    assert now["hooks"]["Stop"][0] == before["hooks"]["Stop"][0]  # the user's hooks come first, untouched
    assert now["hooks"]["PreToolUse"][0] == before["hooks"]["PreToolUse"][0]
    assert {k: v for k, v in now.items() if k != "hooks"} == {k: v for k, v in before.items() if k != "hooks"}
    assert "\r\n" in after and "\n    " in after and after.count("\n") == after.count("\r\n")  # its style
    backups = list(path.parent.glob("settings.json.mc-backup-*"))
    assert len(backups) == 1 and backups[0].read_bytes() == USER_SETTINGS.encode("utf-8")


@pytest.mark.parametrize("content", [b"{not json", b"", b'{"a": 1} trailing', b'["a list"]', b'{"a": 1, "a": 2}',
                                     b'{"hooks": []}', b'{"hooks": {"Stop": {}}}', b'{"hooks": {"Stop": [], "Stop": []}}',
                                     b"\xff\xfe{}"])
def test_a_broken_or_unexpected_file_is_refused_and_untouched(temp_home, tmp_path, content):
    path = settings_of(temp_home)
    path.parent.mkdir()
    path.write_bytes(content)
    code, out = run("install", *args_for(tmp_path))
    assert code == tool.EXIT_REFUSED and "refused" in out and "left untouched" in out or code == tool.EXIT_REFUSED
    assert path.read_bytes() == content
    assert sorted(p.name for p in path.parent.iterdir()) == ["settings.json"]  # no backup, no temp file
    assert not (tmp_path / "localappdata" / "MissionControl").exists()  # refused before anything was written


def test_a_second_install_changes_nothing(temp_home, tmp_path):
    path = settings_of(temp_home)
    path.parent.mkdir()
    path.write_bytes(USER_SETTINGS.encode())
    run("install", *args_for(tmp_path))
    first = path.read_bytes()
    code, out = run("install", *args_for(tmp_path))
    assert code == 0 and "already installed" in out
    assert path.read_bytes() == first
    assert len(list(path.parent.glob("settings.json.mc-backup-*"))) == 1  # no second backup


def test_install_replaces_an_older_entry_of_ours_instead_of_adding_a_second(temp_home, tmp_path):
    path = settings_of(temp_home)
    path.parent.mkdir()
    old = hook_settings.merge(USER_SETTINGS, "C:/old/python.exe -I -S C:/old/hooks/hook_forward.py mc-dashboard-hook-v0")
    path.write_text(old, encoding="utf-8", newline="")
    run("install", *args_for(tmp_path))
    found = hook_settings.installed_events(path.read_text(encoding="utf-8"))
    assert len(found) == len(hook_settings.EVENTS) and all(len(c) == 1 and "/old/" not in c[0] for c in found.values())
    assert hook_settings.remove(path.read_text(encoding="utf-8", newline="")) == USER_SETTINGS


def test_dry_run_writes_nothing(temp_home, tmp_path):
    path = settings_of(temp_home)
    path.parent.mkdir()
    path.write_bytes(USER_SETTINGS.encode())
    code, out = run("install", "--dry-run", *args_for(tmp_path))
    assert code == 0 and "dry run" in out and "+" in out and hook_forward.MARKER in out
    assert path.read_bytes() == USER_SETTINGS.encode()
    assert sorted(p.name for p in path.parent.iterdir()) == ["settings.json"]
    assert not (tmp_path / "localappdata" / "MissionControl").exists()
    run("install", *args_for(tmp_path))
    installed = path.read_bytes()
    code, out = run("uninstall", "--dry-run", *args_for(tmp_path))
    assert code == 0 and "-" in out and path.read_bytes() == installed


def test_the_default_paths_are_the_temp_home_and_temp_localappdata(temp_home, tmp_path):
    code, out = run("install")
    assert code == 0, out
    assert settings_of(temp_home).exists()
    assert (tmp_path / "localappdata" / "MissionControl" / "hooks" / "hook_forward.py").exists()


def test_a_path_that_would_need_quoting_is_refused(temp_home, tmp_path):
    spaced = tmp_path / "with space"
    spaced.mkdir()
    fake = spaced / "python.exe"
    fake.write_bytes(b"")
    code, out = run("install", "--python", str(fake), *args_for(tmp_path))
    assert code == tool.EXIT_REFUSED and "unquoted" in out
    assert not settings_of(temp_home).exists()
    assert tool.safe_path("C:/x/y.exe") == "C:/x/y.exe"
    for bad in ("C:/a b/x.exe", "C:/a&b/x.exe", "C:/a;b/x.exe", "C:/a$b/x.exe", "C:/a'b/x.exe", "C:/a`b/x.exe"):
        with pytest.raises(tool.Refused):
            tool.safe_path(bad)


def test_a_concurrent_change_is_detected_and_nothing_is_overwritten(temp_home, tmp_path, monkeypatch):
    path = settings_of(temp_home)
    path.parent.mkdir()
    path.write_bytes(USER_SETTINGS.encode())
    real_merge = hook_settings.merge

    def merge_then_someone_writes(text, command, events=hook_settings.EVENTS):
        result = real_merge(text, command, events)
        path.write_bytes(b'{"changed": "by Claude Code meanwhile"}')
        return result
    monkeypatch.setattr(tool.hook_settings, "merge", merge_then_someone_writes)
    code, out = run("install", *args_for(tmp_path))
    assert code == tool.EXIT_REFUSED and "changed while" in out
    assert path.read_bytes() == b'{"changed": "by Claude Code meanwhile"}'
    assert not list(path.parent.glob("*.mc-tmp"))


def test_install_writes_through_private_mc_tmp_files_and_hardens_the_forwarder_before_it_lands(temp_home, tmp_path,
                                                                                               monkeypatch):
    """5.3 FX1 review: the installer's own choices on the one safe save: each temp file is `<name>.mc-tmp`, created
    exclusively with mode 0600, and the forwarder's temp file is hardened before the replace."""
    opened, hardened = [], []
    real_open, real_harden = os.open, tool.winsec.harden_file

    def open_and_note(path, flags, mode=0o777, *a, **kw):
        if os.fspath(path).endswith(".mc-tmp"):
            opened.append((Path(path).name, flags, mode))
        return real_open(path, flags, mode, *a, **kw)

    def harden_and_note(path, *a, **kw):
        hardened.append(Path(path).name)
        return real_harden(path, *a, **kw)
    monkeypatch.setattr(tool.atomic_write.os, "open", open_and_note)
    monkeypatch.setattr(tool.winsec, "harden_file", harden_and_note)
    code, out = run("install", *args_for(tmp_path))
    assert code == 0, out
    names = {name for name, _flags, _mode in opened}
    assert {"settings.json.mc-tmp", "hook_forward.py.mc-tmp", "installed.json.mc-tmp"} <= names
    for _name, flags, mode in opened:
        assert flags & os.O_EXCL and flags & os.O_CREAT and mode == 0o600
    assert "hook_forward.py.mc-tmp" in hardened
    assert "settings.json.mc-tmp" not in hardened  # the user's settings keep the ACL they have


# --- uninstall ------------------------------------------------------------------------------------------------------------------
def test_uninstall_removes_exactly_ours_and_leaves_the_backups(temp_home, tmp_path):
    path = settings_of(temp_home)
    path.parent.mkdir()
    path.write_bytes(USER_SETTINGS.encode())
    run("install", *args_for(tmp_path))
    code, out = run("uninstall", *args_for(tmp_path))
    assert code == 0 and "removed" in out
    assert path.read_bytes() == USER_SETTINGS.encode()  # byte for byte
    assert len(list(path.parent.glob("settings.json.mc-backup-*"))) == 2  # install's and uninstall's
    assert not (tmp_path / "localappdata" / "MissionControl" / "hooks" / "installed.json").exists()
    code, out = run("uninstall", *args_for(tmp_path))
    assert code == 0 and "nothing of ours" in out and path.read_bytes() == USER_SETTINGS.encode()


def test_uninstall_after_a_fresh_install_leaves_an_empty_object(temp_home, tmp_path):
    run("install", *args_for(tmp_path))
    run("uninstall", *args_for(tmp_path))
    assert json.loads(settings_of(temp_home).read_text(encoding="utf-8")) == {}


def test_uninstall_takes_our_hook_out_of_a_users_group_and_keeps_theirs(temp_home):
    mixed = ('{\n  "hooks": {\n    "Stop": [\n      {\n        "matcher": "",\n        "hooks": [\n'
             '          {"type": "command", "command": "say done"},\n'
             '          {"type": "command", "command": "C:/p/python.exe -I -S C:/m/hooks/hook_forward.py '
             'mc-dashboard-hook-v1", "timeout": 2}\n        ]\n      }\n    ]\n  }\n}\n')
    out = hook_settings.remove(mixed)
    assert json.loads(out) == {"hooks": {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "say done"}]}]}}
    lookalike = '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python hook_forward.py"}]}]}}'
    assert hook_settings.remove(lookalike) == lookalike  # no marker: not ours
    not_a_command = '{"hooks": {"Stop": [{"hooks": [{"type": "http", "url": "http://x/mc-dashboard-hook-v1"}]}]}}'
    assert hook_settings.remove(not_a_command) == not_a_command
    # review R5: a user's own command that only mentions the marker is theirs
    mention = '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mc-dashboard-hook-v1 >> log.txt"}]}]}}'
    assert hook_settings.remove(mention) == mention
    ported = hook_settings.merge("{}", "C:/p/python.exe -I -S C:/m/hooks/hook_forward.py mc-dashboard-hook-v1 --port 9000")
    assert json.loads(hook_settings.remove(ported)) == {}  # a --port suffix is still ours


def test_duplicate_keys_anywhere_under_hooks_are_refused():
    # review R5: a shadowed duplicate inside a group would be lost when our group is spliced out
    text = '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "a"}], "hooks": []}]}}'
    for edit in (lambda t: hook_settings.merge(t, "c -I -S C:/m/hooks/hook_forward.py mc-dashboard-hook-v1"),
                 hook_settings.remove):
        with pytest.raises(hook_settings.SettingsError):
            edit(text)


def test_a_linked_settings_file_is_refused_and_left_alone(temp_home, tmp_path):
    # review R4: os.replace on a link would cut it (a dotfiles hardlink here; symlinks need admin on Windows)
    path = settings_of(temp_home)
    path.parent.mkdir()
    target = tmp_path / "dotfiles-settings.json"
    target.write_text(USER_SETTINGS, encoding="utf-8", newline="")
    os.link(target, path)
    code, out = run("install", *args_for(tmp_path))
    assert code == 2 and "link" in out
    assert target.read_bytes() == USER_SETTINGS.encode() and os.stat(path).st_nlink == 2


# --- the text editor ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text", ['{}', '{"a": 1}', '{\n  "a": [1, 2],\n  "b": {"c": null}\n}\n', '{\n\t"a": true\n}',
                                  '\ufeff{\n  "x": "\\u00e9 \\" \\\\"\n}\n', USER_SETTINGS,
                                  '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "a"}]}]}}',
                                  '{\n  "hooks": {\n    "TeammateIdle": [],\n    "Stop": [{"hooks": []}]\n  }\n}\n',
                                  '{\n  "hooks": {\n    "Notification": [\n    ]\n  }\n}\n'])
def test_merge_and_remove_round_trip_and_are_idempotent(text):
    command = "C:/p/python.exe -I -S C:/m/hooks/hook_forward.py mc-dashboard-hook-v1"
    merged = hook_settings.merge(text, command)
    assert hook_settings.merge(merged, command) == merged
    assert set(hook_settings.installed_events(merged)) == set(hook_settings.EVENTS)
    back = hook_settings.remove(merged)
    if '"Notification": [\n    ]' in text:  # recorded limit: a user's EMPTY list (or hooks) we filled is removed with ours
        assert json.loads(back) == {}
    else:
        assert back == text
    assert hook_settings.remove(back) == back


def test_the_editor_refuses_deep_nesting_and_keeps_numbers_as_written():
    with pytest.raises(hook_settings.SettingsError):
        hook_settings.merge("[" * 100 + "]" * 100, "c -I -S C:/m/hooks/hook_forward.py mc-dashboard-hook-v1")
    deep = '{"a": ' + '{"b": ' * 70 + '1' + '}' * 70 + '}'
    with pytest.raises(hook_settings.SettingsError):
        hook_settings.merge(deep, "c -I -S C:/m/hooks/hook_forward.py mc-dashboard-hook-v1")
    text = '{"big": 12345678901234567890, "f": 1.50, "e": 1E+3}'
    merged = hook_settings.merge(text, "c -I -S C:/m/hooks/hook_forward.py mc-dashboard-hook-v1")
    assert merged.startswith('{"big": 12345678901234567890, "f": 1.50, "e": 1E+3')


# --- status, check, rotate ---------------------------------------------------------------------------------------------------
def test_status_reports_counts_only(temp_home, tmp_path, monkeypatch):
    code, out = run("status", *args_for(tmp_path))
    assert code == 0 and "0 of 12" in out and "not answering" in out
    run("install", *args_for(tmp_path))
    monkeypatch.setattr(tool, "collector_health", lambda port, key, timeout=3.0: (
        True, {"uptime_s": 5, "ingest": {"accepted": {"Stop": 2, "PreToolUse": 3}, "rejected": {"rate_limited": 1}}}))
    code, out = run("status", *args_for(tmp_path))
    assert "12 of 12" in out and "forwarder: current" in out and "token: present" in out
    assert "accepted: 5" in out and "rejected: 1" in out


def test_status_and_check_run_the_installed_command_s_self_test(temp_home, tmp_path, monkeypatch):
    # review S5: hooks fail open, so a removed Python would break them silently; status and check say so
    run("install", *args_for(tmp_path))
    code, out = run("status", *args_for(tmp_path))
    assert "self-test: ok" in out
    marker = tmp_path / "localappdata" / "MissionControl" / "hooks" / "installed.json"
    record = json.loads(marker.read_text(encoding="utf-8"))
    good = record["command"]
    gone = "C:/no-such-python/python.exe" + good[good.index(" "):]
    marker.write_text(json.dumps({**record, "command": gone}), encoding="utf-8")
    monkeypatch.setattr(tool, "collector_health", lambda port, key, timeout=3.0: (True, {"ingest": {}}))
    code, out = run("check", *args_for(tmp_path))
    assert code == tool.EXIT_ERROR and "Python is gone" in out and "can't run" in out
    assert "forwarder is gone" in tool.self_test(good.replace("hook_forward.py", "missing.py"))
    assert "shape" in tool.self_test("echo hi")
    (tmp_path / "localappdata" / "MissionControl" / "ingest-token").unlink()
    code, out = run("status", *args_for(tmp_path))
    assert "self-test: FAILED: the ingest token is missing" in out


def test_status_warns_when_all_hooks_are_disabled(temp_home, tmp_path):
    path = settings_of(temp_home)
    path.parent.mkdir()
    path.write_text('{"disableAllHooks": true}', encoding="utf-8")
    code, out = run("status", *args_for(tmp_path))
    assert "disableAllHooks" in out and path.read_text(encoding="utf-8") == '{"disableAllHooks": true}'


def test_check_says_what_to_do_next(temp_home, tmp_path, monkeypatch):
    code, out = run("check", *args_for(tmp_path))
    assert code == tool.EXIT_REFUSED and "not installed" in out
    run("install", *args_for(tmp_path))
    code, out = run("check", *args_for(tmp_path))
    assert code == tool.EXIT_REFUSED and "not answering" in out and "python -m core.agents.collector" in out
    empty = {"uptime_s": 9, "ingest": {"accepted": {e: 0 for e in hook_settings.EVENTS}, "last_age_s": {},
                                       "claims": {}, "rejected": {}}}
    monkeypatch.setattr(tool, "collector_health", lambda port, key, timeout=3.0: (True, empty))
    code, out = run("check", *args_for(tmp_path))
    assert code == tool.EXIT_ERROR and "NO hook has arrived" in out and "NEW Claude Code session" in out
    marker = tmp_path / "localappdata" / "MissionControl" / "hooks" / "installed.json"
    record = json.loads(marker.read_text(encoding="utf-8"))
    record["installed_at_ms"] -= 600_000  # installed ten minutes ago
    marker.write_text(json.dumps(record), encoding="utf-8")
    some = {"uptime_s": 9,"ingest": {"accepted": {"SessionStart": 1, "PreToolUse": 4}, "claims": {"live": 5},
                                      "last_age_s": {"SessionStart": 3.0, "PreToolUse": 1.0}, "rejected": {}}}
    monkeypatch.setattr(tool, "collector_health", lambda port, key, timeout=3.0: (True, some))
    code, out = run("check", *args_for(tmp_path))
    assert code == 0 and "hooks work: 2 of 12" in out and "PreToolUse" in out
    old = {"uptime_s": 9999, "ingest": {"accepted": {"Stop": 1}, "claims": {}, "last_age_s": {"Stop": 99999.0},
                                        "rejected": {}}}
    monkeypatch.setattr(tool, "collector_health", lambda port, key, timeout=3.0: (True, old))
    assert run("check", *args_for(tmp_path))[0] == tool.EXIT_ERROR  # only from before the install: not proof


def test_rotate_token_replaces_it(temp_home, tmp_path):
    assert run("rotate-token", *args_for(tmp_path))[0] == tool.EXIT_REFUSED  # nothing to rotate yet
    run("install", *args_for(tmp_path))
    token = tmp_path / "localappdata" / "MissionControl" / "ingest-token"
    before = token.read_bytes()
    code, out = run("rotate-token", *args_for(tmp_path))
    assert code == 0 and token.read_bytes() != before and len(token.read_text(encoding="ascii").strip()) == 64


def test_collector_health_trusts_only_a_proven_answer():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Squatter(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b'{"ingest": {"accepted": {"Stop": 99}}}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-MC-Auth-Response", "0" * 64)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            return
    server = HTTPServer(("127.0.0.1", 0), Squatter)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:  # a fresh copy of the tool: its collector_health is not the fixture's stand-in
        answered, details = spec_tool().collector_health(server.server_address[1], bytes(32))
        assert answered and details is None
    finally:
        server.shutdown()
        server.server_close()


def spec_tool():
    fresh = importlib.util.module_from_spec(importlib.util.spec_from_file_location("agents_hooks_fresh",
                                                                                     ROOT / "tools" / "agents_hooks.py"))
    fresh.__spec__.loader.exec_module(fresh)
    return fresh

# --- B4: an install from before UserPromptSubmit was added says "reinstall needed" -----------------------------------------
def _pre_b4(temp_home, tmp_path):
    """Install, then make the settings file and the install record look like an install from before B4."""
    run("install", *args_for(tmp_path))
    path = settings_of(temp_home)
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["hooks"]["UserPromptSubmit"]
    path.write_text(json.dumps(doc), encoding="utf-8")
    marker = tmp_path / "localappdata" / "MissionControl" / "hooks" / "installed.json"
    record = json.loads(marker.read_text(encoding="utf-8"))
    record["events"] = [e for e in record["events"] if e != "UserPromptSubmit"]
    marker.write_text(json.dumps(record), encoding="utf-8")


def test_b4_status_and_check_say_reinstall_needed_for_an_install_without_user_prompt_submit(temp_home, tmp_path):
    _pre_b4(temp_home, tmp_path)
    code, out = run("status", *args_for(tmp_path))
    assert code == tool.EXIT_OK and "11 of 12" in out
    assert "reinstall needed: the installed hooks lack UserPromptSubmit" in out and "agents_hooks.py install" in out
    code, out = run("check", *args_for(tmp_path))
    assert "reinstall needed: this install lacks UserPromptSubmit" in out
    # the fix the report gives the user: install again, and the line is gone (from both)
    run("install", *args_for(tmp_path))
    assert "reinstall needed" not in run("status", *args_for(tmp_path))[1]
    assert "reinstall needed" not in run("check", *args_for(tmp_path))[1]


def test_b4_status_says_nothing_about_reinstalling_when_nothing_is_installed(temp_home, tmp_path):
    code, out = run("status", *args_for(tmp_path))
    assert "0 of 12" in out and "reinstall needed" not in out  # "not installed" is not "reinstall"


def test_b4_the_installed_hooks_include_user_prompt_submit(temp_home, tmp_path):
    run("install", *args_for(tmp_path))
    doc = json.loads(settings_of(temp_home).read_text(encoding="utf-8"))
    assert "UserPromptSubmit" in doc["hooks"] and "UserPromptSubmit" in hook_settings.EVENTS
    assert tool.missing_events({e: [] for e in hook_settings.EVENTS}) == []
