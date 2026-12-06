"""Install, check and remove the Mission Control dashboard's observe-only Claude Code hooks (stage 3 A5). RUN BY THE USER.

    python tools/agents_hooks.py install      [--dry-run] [--settings PATH] [--mc-dir DIR] [--python EXE] [--port N]
    python tools/agents_hooks.py uninstall    [--dry-run] [--settings PATH] [--mc-dir DIR]
    python tools/agents_hooks.py status       [--settings PATH] [--mc-dir DIR] [--port N]
    python tools/agents_hooks.py check        [--mc-dir DIR] [--port N]
    python tools/agents_hooks.py rotate-token [--mc-dir DIR]

Defaults: --settings ~/.claude/settings.json, --mc-dir %LOCALAPPDATA%\\MissionControl, --python the base interpreter of the
Python running this tool, --port 8766 (or MC_COLLECTOR_PORT). Design: docs/v3-collector-channel.md section 11.

install   copies core/agents/hook_forward.py to <mc-dir>/hooks/, makes sure the ingest token exists, backs the settings file up
          beside itself (settings.json.mc-backup-<time>), adds ONLY the dashboard's entries (found again by the marker
          argument mc-dashboard-hook-v1) and writes the file atomically. Everything else in the file stays byte for byte.
          A file that is not valid JSON is refused and left alone. A second install changes nothing.
uninstall removes exactly the dashboard's entries (after a backup); the backups stay.
status    are the entries installed; does the collector answer; counts only.
check     whether hooks have reached the collector since the install, per hook event, and what to do next.
rotate-token  replaces the ingest token; the running collector and the hooks pick it up by themselves.
--dry-run prints the change and writes nothing.
"""

import argparse
import difflib
import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import atomic_write  # noqa: E402
from core.agents import channel, hook_forward, hook_ingest, hook_settings, winsec  # noqa: E402

FORWARDER_SOURCE = ROOT / "core" / "agents" / "hook_forward.py"
HOOKS_DIR = "hooks"
FORWARDER_NAME = "hook_forward.py"
INSTALL_MARKER = "installed.json"
SAFE_PATH_RX = re.compile(r"[A-Za-z]:/[A-Za-z0-9_./-]+")  # runs unquoted in Git Bash, PowerShell and cmd
EXIT_OK, EXIT_ERROR, EXIT_REFUSED = 0, 1, 2


class Refused(Exception):
    """A clear reason not to go on; nothing was written."""


# --- paths ---------------------------------------------------------------------------------------------------------------------
def _settings_path(args) -> Path:
    return Path(args.settings) if args.settings else Path.home() / ".claude" / "settings.json"


def _mc_dir(args, env) -> Path:
    if args.mc_dir:
        return Path(args.mc_dir)
    if not env.get("LOCALAPPDATA"):
        raise Refused("LOCALAPPDATA is not set; pass --mc-dir")
    return Path(env["LOCALAPPDATA"]) / "MissionControl"


def _port(args, env) -> int:
    raw = args.port if args.port is not None else env.get("MC_COLLECTOR_PORT", channel.DEFAULT_PORT)
    try:
        port = int(raw)
    except ValueError:
        raise Refused("the port must be a number") from None
    if not 1024 <= port <= 65535:
        raise Refused("the port must be between 1024 and 65535")
    return port


def safe_path(path) -> str:
    """The absolute path with forward slashes, if it can sit unquoted in a hook command; else Refused."""
    text = str(Path(path).resolve()).replace("\\", "/")
    if not SAFE_PATH_RX.fullmatch(text):
        raise Refused("this path has spaces or shell characters, so it can't go into a hook command unquoted: "
                      f"{text} (pass --python, or --mc-dir, with a plain path)")
    return text


def hook_command(python: str, forwarder: str, port: int) -> str:
    extra = "" if port == channel.DEFAULT_PORT else f" --port {port}"
    return f"{python} -I -S {forwarder} {hook_forward.MARKER}{extra}"


def _base_python() -> Path:
    return Path(getattr(sys, "_base_executable", None) or sys.executable)


# --- small file helpers ----------------------------------------------------------------------------------------------------------
def _ensure_private_dir(path: Path, what: str) -> None:
    if not path.exists():
        path.mkdir(parents=True)
        winsec.harden_dir(path)
    try:
        winsec.check_private(path)
    except winsec.NotPrivate:
        raise Refused(f"the {what} folder is readable by others; not using it") from None


def _write_atomic(path: Path, data: bytes, *, expect: bytes | None = None, harden: bool = False) -> None:
    """Write beside, then replace. With `expect`, refuse if the file changed since it was read (Claude Code may be
    writing it at the same moment). A linked file is refused: replacing it would cut the link (review R4)."""
    if path.is_symlink() or (path.exists() and os.stat(path).st_nlink > 1):
        raise Refused(f"{path} is a link; this tool won't replace it (edit the file it points to by hand)")
    try:  # 5.3 FX1: the one safe save (exclusive private temp file, fsync, the expect check, os.replace)
        atomic_write.write_bytes(path, data, expect=expect, harden=winsec.harden_file if harden else None,
                                 private=True, temp_suffix=".mc-tmp", tries=1)
    except atomic_write.Changed:
        raise Refused(f"{path.name} changed while this tool was running; nothing was written, run it again") from None


def _backup(path: Path, data: bytes) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = path.with_name(f"{path.name}.mc-backup-{stamp}")
    n = 1
    while target.exists():
        n += 1
        target = path.with_name(f"{path.name}.mc-backup-{stamp}-{n}")
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return target


def _read_settings(path: Path) -> tuple[bytes | None, str | None]:
    if not path.exists():
        return None, None
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused(f"{path} is not UTF-8 text; it was left untouched") from None
    try:
        hook_settings.parse(hook_settings._bom(text)[1])
    except hook_settings.SettingsError as error:
        raise Refused(f"{path}: {error}; it was left untouched (fix it, then run install again)") from None
    return data, text


def _diff(path: Path, old: str | None, new: str) -> str:
    return "".join(difflib.unified_diff((old or "").splitlines(True), new.splitlines(True),
                                        fromfile=f"{path} (now)", tofile=f"{path} (after)"))


# --- the collector -------------------------------------------------------------------------------------------------------------
def _app_key(mc_dir: Path) -> bytes | None:
    path = mc_dir / channel.SECRET_FILE
    try:
        winsec.check_private(path)
    except (winsec.NotPrivate, winsec.SecurityError, OSError):
        return None
    return hook_ingest._read_key(path)


def collector_health(port: int, key: bytes | None, *, timeout: float = 3.0) -> tuple[bool, dict | None]:
    """(answered, signed details or None). Details are used only when the answer's proof checks out."""
    headers = {}
    auth = channel.sign_request(key, "GET", "/health") if key else None
    if auth:
        headers[channel.AUTH_HEADER] = auth
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.request("GET", "/health", headers=headers)
        response = conn.getresponse()
        body = response.read(1024 * 1024)
        proof = response.getheader(channel.RESPONSE_HEADER)
        conn.close()
    except OSError:
        return False, None
    if response.status != 200:
        return True, None
    if auth and channel.verify_response(key, auth, response.status, body, proof):
        try:
            return True, json.loads(body)
        except ValueError:
            return True, None
    return True, None


# --- commands ------------------------------------------------------------------------------------------------------------------
def cmd_install(args, env, out) -> int:
    settings = _settings_path(args)
    mc_dir = _mc_dir(args, env)
    port = _port(args, env)
    python = Path(args.python) if args.python else _base_python()
    if not python.is_file():
        raise Refused(f"no Python at {python}")
    forwarder = mc_dir / HOOKS_DIR / FORWARDER_NAME
    command = hook_command(safe_path(python), safe_path(forwarder), port)
    old_bytes, old_text = _read_settings(settings)
    new_text = hook_settings.merge(old_text, command)
    source = FORWARDER_SOURCE.read_bytes()
    copy_needed = not forwarder.exists() or forwarder.read_bytes() != source
    if args.dry_run:
        out(f"dry run: nothing is written.")
        out(f"forwarder: {'would copy to' if copy_needed else 'already current at'} {forwarder}")
        out(_diff(settings, old_text, new_text) or f"{settings}: no change (already installed)")
        return EXIT_OK
    _ensure_private_dir(mc_dir, "MissionControl")
    _ensure_private_dir(mc_dir / HOOKS_DIR, "hooks")
    if copy_needed:
        _write_atomic(forwarder, source, harden=True)
    try:
        hook_ingest.ensure_ingest_token(mc_dir)
    except channel.SecretError as error:
        raise Refused(f"the ingest token: {error}") from None
    if new_text == old_text:
        out(f"already installed: {settings} is unchanged ({len(hook_settings.EVENTS)} events).")
    else:
        if old_bytes is not None:
            out(f"backup: {_backup(settings, old_bytes)}")
        settings.parent.mkdir(parents=True, exist_ok=True)
        _write_atomic(settings, new_text.encode("utf-8"), expect=old_bytes)
        out(f"installed in {settings}: one entry under each of {', '.join(hook_settings.EVENTS)}")
        out(f"  command: {command}")
        out("  each entry: async, timeout 2 s, failures continue; nothing else in the file was changed")
    marker = {"installed_at_ms": int(time.time() * 1000), "events": list(hook_settings.EVENTS), "command": command,
              "forwarder_sha256": hashlib.sha256(source).hexdigest()}
    _write_atomic(mc_dir / HOOKS_DIR / INSTALL_MARKER, json.dumps(marker, indent=2).encode())
    out("next: start (or restart) the collector, open a NEW Claude Code session, then run: "
        "python tools/agents_hooks.py check")
    return EXIT_OK


def cmd_uninstall(args, env, out) -> int:
    settings = _settings_path(args)
    mc_dir = _mc_dir(args, env)
    old_bytes, old_text = _read_settings(settings)
    if old_text is None:
        out(f"{settings} does not exist: nothing to remove.")
        return EXIT_OK
    new_text = hook_settings.remove(old_text)
    if args.dry_run:
        out("dry run: nothing is written.")
        out(_diff(settings, old_text, new_text) or f"{settings}: no change (nothing of ours in it)")
        return EXIT_OK
    if new_text == old_text:
        out(f"nothing of ours in {settings}: unchanged.")
    else:
        out(f"backup: {_backup(settings, old_bytes)}")
        _write_atomic(settings, new_text.encode("utf-8"), expect=old_bytes)
        out(f"removed the dashboard's hook entries from {settings}; nothing else was changed.")
    (mc_dir / HOOKS_DIR / INSTALL_MARKER).unlink(missing_ok=True)
    out("open Claude Code sessions may keep the old hooks until they restart; the hooks fail open either way.")
    return EXIT_OK


def _marker(mc_dir: Path) -> dict | None:
    try:
        data = json.loads((mc_dir / HOOKS_DIR / INSTALL_MARKER).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def self_test(command: str) -> str | None:
    """Review S5: can the installed command still run? Its interpreter and forwarder exist, and the forwarder's
    --self-test (parse, slim, sign; no network) passes. The problem, or None."""
    parts = command.split(" ")
    if len(parts) < 5 or parts[1:3] != ["-I", "-S"]:
        return "the command is not in the shape install writes"
    python, forwarder = Path(parts[0]), Path(parts[3])
    if not python.is_file():
        return f"its Python is gone ({parts[0]}): run install again (with --python if needed)"
    if not forwarder.is_file():
        return f"its forwarder is gone ({parts[3]}): run install again"
    try:
        done = subprocess.run([str(python), "-I", "-S", str(forwarder), "--self-test"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as error:
        return f"the forwarder could not run ({type(error).__name__})"
    if done.returncode != 0:
        said = done.stdout.decode("ascii", "replace").strip().removeprefix("self-test failed:").strip()[:200]
        return said or f"the forwarder exited {done.returncode}"
    return None


REINSTALL = "run python tools/agents_hooks.py install (it replaces only the dashboard's entries)"


def missing_events(found) -> list[str]:
    """B4: the hook events an install lacks (`found`: event -> our commands, or the install record's event list)."""
    return [event for event in hook_settings.EVENTS if event not in found]


def _report_self_test(commands, out) -> bool:
    ok = True
    for command in sorted(set(commands)):
        problem = self_test(command)
        ok = ok and problem is None
        out(f"self-test: {'ok' if problem is None else 'FAILED: ' + problem}")
    return ok


def cmd_status(args, env, out) -> int:
    settings = _settings_path(args)
    mc_dir = _mc_dir(args, env)
    port = _port(args, env)
    _bytes, text = _read_settings(settings)
    found = hook_settings.installed_events(text) if text is not None else {}
    out(f"hooks installed: {len(found)} of {len(hook_settings.EVENTS)} events in {settings}")
    if found and missing_events(found):  # B4: an install from before an event was added
        out(f"reinstall needed: the installed hooks lack {', '.join(missing_events(found))}: {REINSTALL}")
    if text is not None and json.loads(hook_settings._bom(text)[1]).get("disableAllHooks") is True:
        out("  warning: disableAllHooks is true in this file, so no hook runs")
    forwarder = mc_dir / HOOKS_DIR / FORWARDER_NAME
    current = forwarder.exists() and forwarder.read_bytes() == FORWARDER_SOURCE.read_bytes()
    out(f"forwarder: {'current' if current else ('outdated: run install again' if forwarder.exists() else 'missing')}")
    out(f"ingest token: {'present' if (mc_dir / hook_ingest.TOKEN_FILE).exists() else 'missing'}")
    _report_self_test([c for commands in found.values() for c in commands], out)
    answered, details = collector_health(port, _app_key(mc_dir))
    if not answered:
        out(f"collector: not answering on 127.0.0.1:{port}")
    elif details is None:
        out("collector: answering (no signed details: app-secret missing or the answer was not proven)")
    else:
        ingest = details.get("ingest") or {}
        accepted = ingest.get("accepted") or {}
        out(f"collector: answering, up {details.get('uptime_s')} s; hook posts accepted: {sum(accepted.values())}, "
            f"rejected: {sum((ingest.get('rejected') or {}).values())}")
    return EXIT_OK


def cmd_check(args, env, out) -> int:
    mc_dir = _mc_dir(args, env)
    port = _port(args, env)
    marker = _marker(mc_dir)
    if marker is None:
        out("the hooks are not installed (no install record): run python tools/agents_hooks.py install first.")
        return EXIT_REFUSED
    if isinstance(marker.get("command"), str) and not _report_self_test([marker["command"]], out):
        out("the installed hook command can't run, so no hook can arrive: fix the problem above first.")
        return EXIT_ERROR
    recorded = marker.get("events") if isinstance(marker.get("events"), list) else []
    lacking = missing_events({event: [] for event in recorded if isinstance(event, str)})
    if lacking:  # B4: the record of an install from before an event was added
        out(f"reinstall needed: this install lacks {', '.join(lacking)}: {REINSTALL}")
    answered, details = collector_health(port, _app_key(mc_dir))
    if not answered:
        out(f"the collector is not answering on 127.0.0.1:{port}. Start it (python -m core.agents.collector), "
            "then run check again.")
        return EXIT_REFUSED
    if details is None or not isinstance(details.get("ingest"), dict):
        out("the collector answered, but without signed ingest counts (an older collector, or app-secret missing). "
            "Restart the collector from this checkout, then run check again.")
        return EXIT_REFUSED
    ingest = details["ingest"]
    accepted, ages = ingest.get("accepted") or {}, ingest.get("last_age_s") or {}
    installed_ago = max(0.0, time.time() - marker.get("installed_at_ms", 0) / 1000)
    out(f"installed {installed_ago / 60:.0f} min ago; collector up {details.get('uptime_s')} s")
    since = 0
    for event in hook_settings.EVENTS:
        age = ages.get(event)
        fresh = isinstance(age, (int, float)) and age <= installed_ago
        since += bool(fresh and accepted.get(event))
        last = "never" if age is None else f"{age:.0f} s ago"
        out(f"  {event:<20} {accepted.get(event, 0):>6} received, last {last}")
    claims = ingest.get("claims") or {}
    out(f"claims: live {claims.get('live', 0)}, dead {claims.get('dead', 0)}, unknown {claims.get('unknown', 0)}; "
        f"rejected: {ingest.get('rejected')}")
    if since == 0:
        out("NO hook has arrived since the install. Next: open a NEW Claude Code session (in the desktop app's Code tab), "
            "send one message that makes Claude use a tool (for example: list the files in this folder), wait a few "
            "seconds and run check again. If it still shows nothing, try the same in a terminal session (claude). If the "
            "CLI works and the desktop app doesn't, the desktop app does not run user hooks: the dashboard keeps working "
            "from the session files alone, only a little slower.")
        return EXIT_ERROR
    out(f"hooks work: {since} of {len(hook_settings.EVENTS)} event kinds have arrived since the install. Events that "
        "never happened yet (a failure, a subagent, a permission prompt) show 0 until they do.")
    return EXIT_OK


def cmd_rotate(args, env, out) -> int:
    mc_dir = _mc_dir(args, env)
    if not (mc_dir / hook_ingest.TOKEN_FILE).exists():
        raise Refused("there is no ingest token yet; the collector or install creates it")
    hook_ingest.rotate_ingest_token(mc_dir)
    out("the ingest token was replaced; the running collector and the hooks use the new one from now on.")
    return EXIT_OK


COMMANDS = {"install": cmd_install, "uninstall": cmd_uninstall, "status": cmd_status, "check": cmd_check,
            "rotate-token": cmd_rotate}


def main(argv=None, env=None, out=print) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(prog="python tools/agents_hooks.py", description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=sorted(COMMANDS))
    parser.add_argument("--settings", help="the Claude Code settings file (default ~/.claude/settings.json)")
    parser.add_argument("--mc-dir", help="the MissionControl folder (default %%LOCALAPPDATA%%\\MissionControl)")
    parser.add_argument("--python", help="the Python the hooks run (default: this Python's base interpreter)")
    parser.add_argument("--port", type=int, default=None, help="the collector's port (default 8766)")
    parser.add_argument("--dry-run", action="store_true", help="print the change, write nothing")
    args = parser.parse_args(argv)
    try:
        return COMMANDS[args.command](args, env, out)
    except Refused as error:
        out(f"refused: {error}")
        return EXIT_REFUSED
    except (hook_settings.SettingsError, channel.SecretError, winsec.SecurityError) as error:
        out(f"refused: {error}")
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
