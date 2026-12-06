"""Claude Code observe-only hook forwarder (stage 3 A5). Design: docs/v3-collector-channel.md section 11.

`tools/agents_hooks.py install` (run by the user) copies this file to %LOCALAPPDATA%\\MissionControl\\hooks\\ and adds hook
entries that run it as
    <python> -I -S <MissionControl>/hooks/hook_forward.py mc-dashboard-hook-v1
It reads one hook payload from stdin, keeps ONLY the allowlisted metadata fields (content such as prompt, tool_input,
tool_response, cwd, transcript_path, last_assistant_message and error text never leaves this process), signs the request with
the ingest token the section 3.4 way (the token never travels) and POSTs it to the collector on 127.0.0.1.

It can never stall or steer an agent: it never writes to stdout or stderr, it always exits 0 (never 2, which would block),
and a watchdog ends it after WATCHDOG_S whatever it is doing. The hook entries are also `async: true` and `timeout: 2`.

STANDALONE ON PURPOSE: stdlib only, no import from the repository, because it runs from its copied location with `-I -S`.
tests/test_agents_ingest*.py check that its allowlist and signing match core/agents/hook_ingest.py and channel.py.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sys
import threading
import time

MARKER = "mc-dashboard-hook-v1"  # the installer finds its own entries by this argument
DEFAULT_PORT = 8766
ROUTE = "/ingest/claude"
TOKEN_FILE = "ingest-token"  # in the MissionControl folder, the parent of this file's folder
WATCHDOG_S = 1.2
CONNECT_TIMEOUT_S = 0.3
IO_TIMEOUT_S = 0.8
MAX_STDIN = 64 * 1024 * 1024  # a payload with a huge tool_response is read and dropped; anything bigger is not forwarded
MAX_STR = 128
HEX64 = re.compile(r"[0-9a-f]{64}")
ENUM_WORD = re.compile(r"[a-z][a-z0-9_]{0,39}")

COMMON = ("session_id", "agent_id", "agent_type", "permission_mode")
FIELDS = {  # per hook_event_name, beyond COMMON and effort.level; the server applies the same list again
    "SessionStart": ("source", "model"),
    "SessionEnd": ("reason",),
    "Notification": ("notification_type",),
    "Stop": (),
    "StopFailure": ("error",),  # the error KIND enum only; error_details and any text are dropped
    "SubagentStart": (),
    "SubagentStop": (),
    "PreToolUse": ("tool_name", "tool_use_id"),
    "PostToolUse": ("tool_name", "tool_use_id", "duration_ms"),
    "PostToolUseFailure": ("tool_name", "tool_use_id", "duration_ms", "is_interrupt"),
    "PermissionRequest": ("tool_name", "tool_use_id"),
    # B4: an event only. `prompt`, `session_title`, `prompt_id`, `scratchpad_dir` and the rest are dropped like any key
    # that is not listed; `source` is reduced to PROMPT_SOURCES (anything else present is "other", absent stays absent)
    "UserPromptSubmit": ("source",),
}
PROMPT_SOURCES = frozenset({"user", "sdk", "system", "loop_wakeup", "schedule_wakeup", "poll_event"})  # schema.PROMPT_SOURCE
INT_KEYS = frozenset({"duration_ms"})
BOOL_KEYS = frozenset({"is_interrupt"})
ENUM_KEYS = frozenset({"error", "source", "reason", "notification_type"})  # lower-case words or dropped
# stage 5.1 C5b (item 11): a Claude session started by an improvement loop carries MC_LOOP_RUN=<run>:<iteration>:<key>
# in its environment; a valid one is added as `mc_loop` (ids only), so the collector files the session under the loop
LOOP_MARKER_ENV = "MC_LOOP_RUN"
LOOP_MARKER_RX = re.compile(r"[A-Za-z0-9_-]{1,64}:[0-9]{1,6}:[A-Za-z0-9_-]{1,64}")


def slim(payload, env=None) -> dict | None:
    """The allowlisted copy of one hook payload, or None for anything that is not an allowlisted hook event. `env` (the
    hook process's environment by default) is read for one variable only: the loop marker (C5b)."""
    if not isinstance(payload, dict):
        return None
    event = payload.get("hook_event_name")
    if not isinstance(event, str) or event not in FIELDS:
        return None
    out = {"hook_event_name": event}
    used = {"hook_event_name"}
    for key in COMMON + FIELDS[event]:
        value = payload.get(key)
        if value is None:
            continue
        used.add(key)
        if key in BOOL_KEYS:
            if type(value) is bool:
                out[key] = value
        elif key in INT_KEYS:
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 10 ** 12:
                out[key] = int(value)
        elif isinstance(value, str) and 0 < len(value) <= MAX_STR:
            if key not in ENUM_KEYS or ENUM_WORD.fullmatch(value):
                out[key] = value
    if event == "UserPromptSubmit" and payload.get("source") is not None:  # B4: the closed list, never the value as given
        source = payload["source"]
        out["source"] = source if isinstance(source, str) and source in PROMPT_SOURCES else "other"
        used.add("source")
    effort = payload.get("effort")
    if isinstance(effort, dict) and isinstance(effort.get("level"), str) and len(effort["level"]) <= 16:
        out["effort"] = effort["level"]
        used.add("effort")
    out["mc_dropped"] = min(sum(1 for key in payload if key not in used), 10_000)
    marker = (os.environ if env is None else env).get(LOOP_MARKER_ENV)
    if isinstance(marker, str) and LOOP_MARKER_RX.fullmatch(marker):
        out["mc_loop"] = marker
    return out


def sign(key: bytes, method: str, path: str, body: bytes, *, now_ms: int | None = None, nonce: str | None = None) -> str:
    """The X-MC-Auth value, exactly channel.sign_request (a test compares them)."""
    ts = str(int(time.time() * 1000) if now_ms is None else now_ms).zfill(13)
    nonce = nonce or secrets.token_hex(16)
    message = b"\0".join((b"mc-req-v1", ts.encode(), nonce.encode(), method.upper().encode(), path.encode("utf-8"),
                          hashlib.sha256(body).hexdigest().encode()))
    return f"v1.{ts}.{nonce}.{hmac.new(key, message, hashlib.sha256).hexdigest()}"


def read_token(path: str) -> bytes | None:
    try:
        with open(path, "rb") as handle:
            text = handle.read(130).decode("ascii", "replace")
    except OSError:
        return None
    text = text.removesuffix("\n").removesuffix("\r")  # one trailing newline (LF or CRLF)
    return bytes.fromhex(text) if HEX64.fullmatch(text) else None


def post(body: bytes, key: bytes, port: int) -> int | None:
    """POST the slim body; the status code, or None. Never raises."""
    try:
        auth = sign(key, "POST", ROUTE, body)
        head = (f"POST {ROUTE} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nX-MC-Auth: {auth}\r\nConnection: close\r\n\r\n").encode("ascii")
        with socket.create_connection(("127.0.0.1", port), timeout=CONNECT_TIMEOUT_S) as sock:
            sock.settimeout(IO_TIMEOUT_S)
            sock.sendall(head + body)
            answer = sock.recv(64)
        match = re.match(rb"HTTP/1\.[01] ([0-9]{3}) ", answer)
        return int(match.group(1)) if match else None
    except Exception:
        return None


def port_from(argv) -> int:
    """Only the --port baked into the hook command at install (review S6: never the hook's environment, which an agent's
    shell can set, to point the hooks somewhere else)."""
    raw = argv[argv.index("--port") + 1] if "--port" in argv[:-1] else None
    return int(raw) if isinstance(raw, str) and raw.isascii() and raw.isdigit() and 1024 <= int(raw) <= 65535 \
        else DEFAULT_PORT


SELF_TEST_PAYLOAD = {"hook_event_name": "PreToolUse", "session_id": "00000000-0000-4000-8000-000000000000",
                     "tool_name": "Bash", "tool_use_id": "toolu_selftest", "tool_input": {"command": "self-test"},
                     "prompt": "self-test", "transcript_path": "C:/self-test"}


def self_test(token_path: str) -> str | None:
    """Review S5: parse, slim and sign a built-in payload, with no network; the problem, or None when all is well. Run by
    the installer's status and check (`--self-test`), never by a hook."""
    try:
        small = slim(json.loads(json.dumps(SELF_TEST_PAYLOAD)))
        if small is None or set(small) & {"tool_input", "prompt", "transcript_path"} or small.get("tool_name") != "Bash":
            return "the allowlist does not work"
        key = read_token(token_path)
        if key is None:
            return "the ingest token is missing or unreadable"
        if not sign(key, "POST", ROUTE, json.dumps(small).encode()).startswith("v1."):
            return "signing does not work"
        return None
    except Exception as error:  # the type only: never a value
        return f"error {type(error).__name__}"


def forward(raw: bytes, token_path: str, port: int) -> int | None:
    """One hook run, minus the process plumbing: parse, slim, sign, post. Never raises."""
    try:
        if len(raw) > MAX_STDIN:
            return None
        small = slim(json.loads(raw.decode("utf-8")))
        if small is None:
            return None
        key = read_token(token_path)
        if key is None:
            return None
        return post(json.dumps(small, separators=(",", ":")).encode(), key, port)
    except Exception:
        return None


def main() -> None:  # pragma: no cover - run as a hook process; tests run it as a subprocess
    folder = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if sys.argv[1:] == ["--self-test"]:  # the installer's check, never in a hook command (those end with the marker)
        problem = self_test(os.path.join(folder, TOKEN_FILE))
        sys.stdout.write("self-test ok\n" if problem is None else f"self-test failed: {problem}\n")
        sys.stdout.flush()
        os._exit(0 if problem is None else 1)
    try:
        null = os.open(os.devnull, os.O_WRONLY)
        os.dup2(null, 1)  # nothing this process could ever print reaches Claude Code (stdout JSON would be a decision)
        os.dup2(null, 2)
    except OSError:
        pass
    watchdog = threading.Timer(WATCHDOG_S, os._exit, args=(0,))
    watchdog.daemon = True
    watchdog.start()
    try:
        raw = sys.stdin.buffer.read(MAX_STDIN + 1)
        forward(raw, os.path.join(folder, TOKEN_FILE), port_from(sys.argv))
    except BaseException:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
