"""Stage 3 A5 test helpers: synthetic hook payloads with canaries in every content field, a raw HTTP client that can send
any header, and an in-process collector + channel with the ingest route (the test thread plays the writer).

Everything here is hand-written and synthetic. No real hook payload, transcript or settings file is used.
"""

import copy
import json
import socket
import threading
from pathlib import Path

from core.agents import channel, collector, hook_forward, hook_ingest, schema
from core.agents.salt import Salt
from core.agents.store import Store

APP_KEY = bytes(range(32))
INGEST_KEY = bytes(range(100, 132))
SESSION = "1b6f8c1e-2f3a-4b5c-8d9e-0a1b2c3d4e5f"
SESSION_DEAD = "2c7a9d2f-3a4b-4c5d-9e0f-1b2c3d4e5f60"
SESSION_UNKNOWN = "3d8bae3a-4b5c-4d6e-8f10-2c3d4e5f6071"
RUN = schema.make_run_id("claude-code", SESSION)
RUN_DEAD = schema.make_run_id("claude-code", SESSION_DEAD)
RUN_UNKNOWN = schema.make_run_id("claude-code", SESSION_UNKNOWN)

# content canaries: none of these strings may reach the store, a log, /health, a response or an exception
CANARIES = {
    "prompt": "CANARY-PROMPT-sk" + "-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA",
    "tool_input": {"command": "CANARY-TOOL-INPUT rm -rf C:/CANARY-path", "file_path": "C:/CANARY-INPUT-PATH/secret.txt"},
    "tool_response": {"stdout": "CANARY-TOOL-RESPONSE password=hunter2-CANARY", "nested": [{"x": "CANARY-NESTED"}]},
    "cwd": "C:/Users/someone/CANARY-CWD-project",
    "transcript_path": "\\\\canary-evil-host\\share\\CANARY-TRANSCRIPT.jsonl",
    "agent_transcript_path": "C:/CANARY-AGENT-TRANSCRIPT/agent.jsonl",
    "last_assistant_message": "CANARY-LAST-MESSAGE the user's code is here",
    "error": "CANARY-ERROR-TEXT Traceback: secret in error",
    "error_details": "CANARY-ERROR-DETAILS be" "arer abcdefghijklmnop",
    "message": "CANARY-NOTIFICATION-MESSAGE Claude needs your permission to use CANARY",
    "title": "CANARY-TITLE",
    "permission_suggestions": [{"type": "addRules", "rules": ["CANARY-RULE"]}],
    "prompt_id": "CANARY-PROMPT-ID",
    "background_tasks": [{"description": "CANARY-BG-TASK"}],
    "session_title": "CANARY-SESSION-TITLE",
    "mcp_server": {"name": "CANARY-MCP"},
    "unknown_future_field": "CANARY-UNKNOWN-FIELD",
    "scratchpad_dir": "C:/CANARY-SCRATCHPAD-DIR",  # B4: UserPromptSubmit (and PermissionRequest) carry it
}
CANARY_WORD = "CANARY"

HOOK_EXTRAS = {  # the allowlisted, event-specific fields of a realistic payload
    "SessionStart": {"source": "startup", "model": "claude-opus-5-5"},
    "SessionEnd": {"reason": "prompt_input_exit"},
    "Notification": {"notification_type": "permission_prompt"},
    "Stop": {"stop_hook_active": False},
    "StopFailure": {"error": "rate_limit"},
    "SubagentStart": {"agent_id": "a1b2c3d4e5f60718", "agent_type": "Explore"},
    "SubagentStop": {"agent_id": "a1b2c3d4e5f60718", "agent_type": "Explore", "stop_hook_active": False},
    "PreToolUse": {"tool_name": "Bash", "tool_use_id": "toolu_01AAAAAAAAAAAAAAAAAAAAAA"},
    "PostToolUse": {"tool_name": "Bash", "tool_use_id": "toolu_01AAAAAAAAAAAAAAAAAAAAAA", "duration_ms": 120},
    "PostToolUseFailure": {"tool_name": "Bash", "tool_use_id": "toolu_01BBBBBBBBBBBBBBBBBBBBBB", "duration_ms": 7,
                           "is_interrupt": True},
    "PermissionRequest": {"tool_name": "Write"},
    "UserPromptSubmit": {"source": "user"},  # B4 (its prompt, session_title and prompt_id are in CANARIES)
}


def payload(event: str, session: str = SESSION, *, canaries: bool = True, **over) -> dict:
    """A synthetic hook payload shaped like Claude Code 2.1.321's (common fields + the event's own)."""
    body = {"session_id": session, "hook_event_name": event, "permission_mode": "default",
            "effort": {"level": "high"}, **copy.deepcopy(HOOK_EXTRAS[event])}
    if canaries:
        body.update(copy.deepcopy(CANARIES))
        if event == "StopFailure":
            body["error"] = "rate_limit"  # StopFailure's error IS the enum; its text goes in error_details
    body.update(over)
    return body


# --- raw HTTP ------------------------------------------------------------------------------------------------------------------
def send(port: int, method: str, path: str, body: bytes = b"", headers=(), *, host=None, timeout=5.0):
    """(status, headers dict lower-cased, body bytes); status None if the connection closed without an answer."""
    lines = [f"{method} {path} HTTP/1.1", f"Host: {host or f'127.0.0.1:{port}'}"]
    lines += [f"{k}: {v}" for k, v in headers]
    if body or method == "POST":
        if not any(k.lower() == "content-length" for k, _ in headers):
            lines.append(f"Content-Length: {len(body)}")
    data = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(data)
        chunks = []
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        except (ConnectionError, socket.timeout):
            pass
    raw = b"".join(chunks)
    if not raw:
        return None, {}, b""
    head, _, rest = raw.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode("latin-1").split("\r\n")
    hdrs = {}
    for line in header_lines:
        k, _, v = line.partition(":")
        hdrs[k.strip().lower()] = v.strip()
    return int(status_line.split()[1]), hdrs, rest


def post_ingest(port: int, obj, *, key=INGEST_KEY, ctype="application/json", extra=(), path=hook_ingest.ROUTE,
                auth=None, raw: bytes | None = None, host=None):
    body = raw if raw is not None else json.dumps(obj).encode()
    headers = [("Content-Type", ctype)] if ctype else []
    if auth is None and key is not None:
        auth = channel.sign_request(key, "POST", path, body)
    if auth:
        headers.append(("X-MC-Auth", auth))
    headers += list(extra)
    status, hdrs, answer = send(port, "POST", path, body, headers, host=host)
    return status, hdrs, answer, auth


def signed(port: int, key: bytes, method: str, path: str, obj=None):
    body = b"" if obj is None else json.dumps(obj).encode()
    auth = channel.sign_request(key, method, path, body)
    headers = [("X-MC-Auth", auth)] + ([("Content-Type", "application/json")] if obj is not None else [])
    status, hdrs, answer = send(port, method, path, body, headers)
    return status, hdrs, answer, auth


# --- an in-process collector with the channel -----------------------------------------------------------------------------------
class FakeRegistry:
    """Stands in for the registry adapter: only live_run_ids and an empty poll."""

    class _Stats:
        def as_counts(self, sanitizer=None):
            return {}

    def __init__(self, live=()):
        self.live_run_ids = frozenset(live)
        self.stats, self.sanitizer = self._Stats(), None

    def poll(self, get_cursor, force_flush=False):
        return iter(())


def ok_check(path):
    return None


class Harness:
    """Store + Collector + ChannelServer with the app routes and the ingest route. The TEST thread is the writer: call
    pump() to run queued commands (what the collector loop does between batches)."""

    def __init__(self, tmp: Path, *, live=(RUN,), bucket=None, queue_cap=None):
        self.tmp = Path(tmp)
        self.secret_dir = self.tmp / "mc"
        self.secret_dir.mkdir(parents=True, exist_ok=True)
        (self.secret_dir / hook_ingest.TOKEN_FILE).write_text(INGEST_KEY.hex() + "\n", encoding="ascii")
        self.salt = Salt.fixed()
        self.store = Store(self.tmp / "events.sqlite3", self.salt, checkpoint_every=0)
        self.registry = FakeRegistry(live)
        self.collector = collector.Collector(self.store, {"claude.registry": self.registry})
        self.principal = hook_ingest.IngestPrincipal(self.secret_dir, key=INGEST_KEY, check=ok_check)
        self.ingest_routes = hook_ingest.attach(self.collector, self.secret_dir, INGEST_KEY, self.salt,
                                                bucket=bucket or hook_ingest.TokenBucket(), principal=self.principal)
        if queue_cap is not None:
            self.collector.ingest._cap = queue_cap
        self.app_routes = collector.build_routes(self.collector, APP_KEY)
        self.server = channel.ChannelServer(0, self.app_routes + self.ingest_routes)
        self.collector.channel_counters = self.server.counters
        self.port = self.server.port
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def pump(self) -> None:
        self.collector._run_commands()
        self.collector._refresh_snapshot()

    def hook(self, obj, **kw):
        status, _h, answer, _a = post_ingest(self.port, obj, **kw)
        return status, answer

    def events(self, **filters) -> list[dict]:
        out = [e for _s, e in self.store.events(limit=100000)]
        for key, value in filters.items():
            out = [e for e in out if e.get(key) == value]
        return out

    def hook_events(self) -> list[dict]:
        return [e for e in self.events() if e["source"]["auth"] == hook_ingest.AUTH]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.store.close()


def raw_store_text(tmp: Path) -> str:
    """Every byte of the store files (db, wal), decoded loosely, for "is the canary anywhere" checks."""
    text = ""
    for path in Path(tmp).glob("events.sqlite3*"):
        text += path.read_bytes().decode("latin-1")
    return text


def install_forwarder(mc_dir: Path, key: bytes | None = INGEST_KEY) -> Path:
    """The installed layout: <mc>/hooks/hook_forward.py and (unless key is None) <mc>/ingest-token."""
    hooks = Path(mc_dir) / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    target = hooks / "hook_forward.py"
    target.write_bytes(Path(hook_forward.__file__).read_bytes())
    if key is not None:
        (Path(mc_dir) / hook_ingest.TOKEN_FILE).write_bytes(key.hex().encode() + b"\n")
    return target
