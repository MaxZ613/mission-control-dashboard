"""The collector's command channel: an authenticated loopback HTTP API. Design: docs/v3-collector-channel.md (revision 2).

  * 127.0.0.1 only, one fixed port, SO_EXCLUSIVEADDRUSE, no fallback.
  * The app principal secret NEVER travels: every privileged request carries
        X-MC-Auth: v1.<ts_ms>.<nonce 32 hex>.<mac 64 hex>
        mac = HMAC-SHA256(key, "mc-req-v1\\0" ts \\0 nonce \\0 METHOD \\0 raw path \\0 hex(sha256(body)))
    checked against a +-30 s window and a nonce cache (no replay), compared with hmac.compare_digest.
  * Anything browser-shaped is refused (Origin, Sec-Fetch-*, Referer), the Host must be exactly 127.0.0.1:<port> or
    localhost:<port>, bodies are small JSON objects only, and there are no CORS headers at all.
  * One router, per-route principals: adding A5's ingest route or stage 4's approval routes is a table line and a principal.
  * The stdlib's leaky defaults are overridden (error pages, request logging, the Server header), every connection has a total
    deadline for reading the request (slow clients are cut off), and at most MAX_CONNECTIONS are served at once.
Nothing here logs or echoes a header, a path, a body or a secret: responses carry fixed bodies, counters carry rule names.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import winsec

log = logging.getLogger("core.agents.channel")  # 5.2 CH: fixed words, counts and exception type names only

HOST = "127.0.0.1"
DEFAULT_PORT = 8766
AUTH_HEADER = "X-MC-Auth"
RESPONSE_HEADER = "X-MC-Auth-Response"  # the server's proof on every answer to a signed request (R2: clients verify it)
SECRET_FILE = "app-secret"
WINDOW_MS = 30_000
NONCE_MARGIN_MS = 5_000  # a nonce is remembered until its request can no longer pass the time window, plus this
NONCE_CAP = 4096
MAX_CONNECTIONS = 16
READ_DEADLINE_S = 2.0  # the whole request line + headers + body
READ_RECV_TIMEOUT_S = 1.0  # each socket read while the request is being read (S5: an idle socket frees its slot in ~1 s)
LENGTH_RX = re.compile(r"[0-9]{1,9}")  # ASCII digits only ("²".isdigit() is True: S7)
SOCKET_TIMEOUT_S = 5.0
MAX_HEADER_BYTES = 8192
DEFAULT_MAX_BODY = 4096
MAX_JSON_DEPTH = 8
SINGLE_HEADERS = ("host", "content-length", "content-type", "origin", AUTH_HEADER.lower(), "transfer-encoding")
BROWSER_HEADERS = ("sec-fetch-site", "sec-fetch-mode", "sec-fetch-dest", "referer")
AUTH_RX = re.compile(r"v1\.([0-9]{13})\.([0-9a-f]{32})\.([0-9a-f]{64})")
HEX64_RX = re.compile(r"[0-9a-f]{64}")
CONTENT_TYPE_RX = re.compile(r"application/json(?:\s*;\s*charset=utf-8)?", re.IGNORECASE)
POOL_CAPS = {"ingest": 4}  # A5: routes outside the default pool hold at most this many requests at once (stage 4 adds "longpoll")
POOL_CAPS["launch-request"] = 1  # B8c: an agent's launch request (git calls in the launcher), one at a time
POOL_CAPS["report"] = 1  # B8b: a script's score report (POST /ingest/report), one at a time
POOL_CAPS["status"] = 1  # C3: an agent's status check (POST /ingest/status: the board's counts), one at a time
POOL_CAPS["desk"] = 1  # 5.2 CM: a desk command (POST /desk/command, the desk key's own principal), one at a time
# 5.2 CH: the accept loop. A listening socket that nobody accepts from refuses every connect once its queue is full, while
# the process looks alive (seen 2026-12-01). The loop is restarted after a failure a few times, a single accept can no
# longer block it, and a watchdog counts its progress in its own ticks (never clock differences: a sleep or a clock step
# cannot fake a stall) and reports a loop that made none for WATCHDOG_TICKS ticks in a row.
ACCEPT_TIMEOUT_S = 1.0  # one accept() at most this long (a connect that vanished between select and accept)
LOOP_RESTARTS = 3  # a failed accept loop is started again this many times in all, then left stopped (the watchdog acts)
LOOP_RESTART_PAUSE_S = 1.0
LOOP_HEALTHY_S = 600.0  # a loop run that lasted this long starts the restart count again (a one-off error per resume)
WATCHDOG_TICK_S = 5.0
WATCHDOG_TICKS = 12  # 12 x 5 s: about 60 s without progress
STOP_WAIT_S = 5.0  # stop(): how long to wait for the loop to end (a wedged loop never would)


# The well-known demo signer's key (core/agents/api.py DEMO_KEY is this object). A8 (security review L2): the collector refuses
# it as its app secret too, as server.py does, so the public key can never sign /wipe or /shutdown.
DEMO_KEY = hashlib.sha256(b"mission-control demo signer v1 (never a real secret)").digest()


class SecretError(Exception):
    """The secret file is missing, malformed or not private. The message names the check only."""


# --- the secret file --------------------------------------------------------------------------------------------------------
def ensure_secret(secret_dir: Path, *, token_source=secrets.token_bytes, harden_file=None, check=None,
                  name: str = SECRET_FILE) -> bytes:
    """Create `<dir>/app-secret` if missing (exclusive temp file, hardened, renamed into place), then check that the file
    is private and well-formed. Returns the 32-byte key. Raises SecretError naming the failed check."""
    harden_file = harden_file or winsec.harden_file
    check = check or winsec.check_private
    path = Path(secret_dir) / name  # A5: the same rules for ingest-token
    if not path.exists():
        tmp = path.with_name(name + ".tmp")
        try:
            tmp.unlink(missing_ok=True)  # a crash between create and rename must not block creation forever
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="ascii", newline="\n") as handle:
                handle.write(token_source(32).hex() + "\n")
            harden_file(tmp)
            try:
                os.rename(tmp, path)  # refuses to overwrite on Windows: another starter's secret wins
            except FileExistsError:
                tmp.unlink(missing_ok=True)
        except (OSError, winsec.SecurityError) as error:
            raise SecretError(f"secret file could not be created ({type(error).__name__})") from None
    try:
        check(path)
    except winsec.NotPrivate:
        raise SecretError("secret file ACL") from None
    try:
        with open(path, "rb") as handle:
            raw = handle.read(130)
    except OSError as error:
        raise SecretError(f"secret file unreadable ({type(error).__name__})") from None
    text = raw.decode("ascii", "replace")
    text = text[:-1] if text.endswith("\n") else text
    if not HEX64_RX.fullmatch(text):
        raise SecretError("secret file malformed")
    key = bytes.fromhex(text)
    if hmac.compare_digest(key, DEMO_KEY):
        raise SecretError("secret file holds the demo key")
    return key


# --- signing -------------------------------------------------------------------------------------------------------------
def _mac(key: bytes, ts: str, nonce: str, method: str, path: str, body: bytes) -> str:
    message = b"\0".join((b"mc-req-v1", ts.encode(), nonce.encode(), method.upper().encode(), path.encode("utf-8"),
                          hashlib.sha256(body).hexdigest().encode()))
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def sign_request(key: bytes, method: str, path: str, body: bytes = b"", *, now_ms: int | None = None,
                 nonce: str | None = None) -> str:
    """The X-MC-Auth header value for one request. Clients (A3's server.py, tests, the smoke run) use this."""
    ts = str(int(time.time() * 1000) if now_ms is None else now_ms).zfill(13)
    nonce = nonce or secrets.token_hex(16)
    return f"v1.{ts}.{nonce}.{_mac(key, ts, nonce, method, path, body)}"


def sign_response(key: bytes, request_header: str, status: int, body: bytes) -> str:
    """The server's proof for one answer: binds the request's nonce, the status and the body, so a process squatting on the
    port while the collector is down cannot answer a signed request (a fake "wiped", a forged stage 4 decision)."""
    nonce = request_header.split(".")[2]
    message = b"\0".join((b"mc-resp-v1", nonce.encode(), str(int(status)).encode(), hashlib.sha256(body).hexdigest().encode()))
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify_response(key: bytes, request_header: str, status: int, body: bytes, response_header: str | None) -> bool:
    """Clients MUST call this on every answer to a signed request and treat a False as "no answer"."""
    if not isinstance(response_header, str) or not HEX64_RX.fullmatch(response_header):
        return False
    return hmac.compare_digest(sign_response(key, request_header, status, body), response_header)


class NonceCache:
    """Nonces of accepted requests, each kept until its request could no longer pass the time window (on the wall clock,
    the clock the window uses) plus a margin, AND for at least that long on the monotonic clock, so neither a late replay
    nor a wall-clock step back reopens it. Bounded: when full it refuses (the caller answers 503), never evicts early."""

    def __init__(self, cap: int = NONCE_CAP, *, window_ms: int = WINDOW_MS, wall=lambda: int(time.time() * 1000),
                 mono=time.monotonic):
        self.cap, self.window_ms, self.wall, self.mono = cap, window_ms, wall, mono
        self._seen: dict[str, tuple[int, float]] = {}  # nonce -> (wall expiry ms, monotonic expiry s)
        self._lock = threading.Lock()
        self.full = False  # the last add() was refused because the cache is full

    def _live(self, entry, wall_now, mono_now) -> bool:
        return wall_now <= entry[0] or mono_now <= entry[1]

    def add(self, nonce: str, ts_ms: int, admit=None) -> bool:
        """True if the nonce is new (and is now remembered); False for a replay or when the cache is full. admit (A8): asked
        only for a new nonce with room to keep it; when it says no, the nonce is not kept and add() is False."""
        wall_now, mono_now = self.wall(), self.mono()
        keep_ms = 2 * self.window_ms + NONCE_MARGIN_MS
        with self._lock:
            self.full = False
            old = self._seen.get(nonce)
            if old is not None and self._live(old, wall_now, mono_now):
                return False
            if len(self._seen) >= self.cap:
                self._seen = {n: e for n, e in self._seen.items() if self._live(e, wall_now, mono_now)}
            if len(self._seen) >= self.cap:
                self.full = True
                return False
            if admit is not None and not admit():
                return False
            self._seen[nonce] = (max(wall_now, ts_ms) + keep_ms, mono_now + keep_ms / 1000)
            return True


def verify_request(key: bytes, header: str | None, method: str, path: str, body: bytes, nonces: NonceCache, *,
                   now_ms: int | None = None, window_ms: int = WINDOW_MS) -> bool:
    if not isinstance(header, str):
        return False
    match = AUTH_RX.fullmatch(header)
    if not match:
        return False
    ts, nonce, mac = match.groups()
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if abs(now_ms - int(ts)) > window_ms:
        return False
    if not hmac.compare_digest(_mac(key, ts, nonce, method, path, body), mac):
        return False
    return nonces.add(nonce, int(ts))  # only a request with a VALID mac may consume a nonce slot


# --- principals and routes ---------------------------------------------------------------------------------------------------
@dataclass
class Request:
    method: str
    path: str
    headers: object
    body: bytes = b""
    json: dict | None = None
    authed: bool = False  # set by the principal: a valid app signature was present
    busy: bool = False  # set by the principal: refused only because the nonce cache is full (503, not 401)
    peer: tuple | None = None  # stage 5.1 C1a: (this server's port, the client's port) of the open connection


class AppPrincipal:
    """The dashboard (Tauri app + server.py). A valid X-MC-Auth signature is required."""
    optional = False

    def __init__(self, key: bytes, nonces: NonceCache | None = None):
        self._key = key
        self._nonces = nonces or NonceCache()

    def check(self, request: Request) -> bool:
        ok = verify_request(self._key, request.headers.get(AUTH_HEADER), request.method, request.path, request.body,
                            self._nonces)
        request.authed = ok
        request.busy = not ok and self._nonces.full
        return ok

    def response_proof(self, request: Request, status: int, body: bytes) -> str | None:
        return sign_response(self._key, request.headers.get(AUTH_HEADER), status, body) if request.authed else None


class OptionalAppPrincipal(AppPrincipal):
    """Like AppPrincipal, but a request WITHOUT the header is let through unauthenticated (the handler then answers the
    minimum). A request WITH a bad header is refused like everywhere else."""
    optional = True

    def check(self, request: Request) -> bool:
        if request.headers.get(AUTH_HEADER) is None:
            request.authed = False
            return True
        return super().check(request)


class PresencePrincipal:
    """Stage 4 B1: the app signature PLUS a user-presence proof (a Windows Hello signature) over a challenge, bound to this
    route's purpose. The JSON body carries `nonce` (32 hex, from core.agents.presence.Challenges) and `signature` (canonical
    base64 of exactly 256 bytes); the route supplies what the challenge was bound to (`bind_of(body)`: a launch id, the
    current key's fingerprint) and the message (`message_of(body, bind, nonce)`, without the purpose: the verifier
    prefixes it). Checked in order: the app signature (its nonce cache included), the body's shape, then
    `verifier.proof(purpose, bind, nonce, signature, message)`, which uses the challenge up before verifying. Any failure
    is the router's 401 (unsigned, like every 401). B7's /launch/commit uses it with purpose mc-launch-v1."""
    optional = False

    def __init__(self, app: AppPrincipal, verifier, purpose: str, *, bind_of, message_of):
        self.app, self.verifier, self.purpose = app, verifier, purpose
        self.bind_of, self.message_of = bind_of, message_of

    def check(self, request: Request) -> bool:
        if not self.app.check(request):
            return False
        try:
            body = json.loads(request.body.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return False
        if not isinstance(body, dict) or _depth(body) > MAX_JSON_DEPTH:
            return False
        from . import presence  # (late: presence imports nothing from here at import time either)
        nonce = body.get("nonce")
        if not isinstance(nonce, str) or not presence.NONCE_RX.fullmatch(nonce):
            return False
        # second review item 5: from here on every failure still goes through verifier.proof, which uses the nonce up
        # FIRST, so any attempt with a known nonce burns it (a garbled signature, no bind, a bad message included)
        signature = presence.decode_signature(body.get("signature"))  # None fails the proof after the nonce is used
        try:
            bind = self.bind_of(body)
            message = self.message_of(body, bind, nonce) if isinstance(bind, str) else None
        except (ValueError, KeyError, TypeError):
            bind, message = None, None
        if not isinstance(bind, str) or not isinstance(message, bytes):
            self.verifier.proof(self.purpose, "", nonce, None, b"")  # ("" binds nothing: this only burns the nonce)
            return False
        return self.verifier.proof(self.purpose, bind, nonce, signature, message) is True

    def response_proof(self, request: Request, status: int, body: bytes) -> str | None:
        return self.app.response_proof(request, status, body)


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    principal: object
    handler: object  # callable(Request) -> (status, dict)
    max_body: int = DEFAULT_MAX_BODY
    pool: str = "short"  # A5: a name in POOL_CAPS gives the route its own capped pool, taken right after routing


@dataclass
class Counters:
    requests: int = 0
    rejected: dict = field(default_factory=dict)
    auth_failures: int = 0
    dropped_connections: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def reject(self, rule: str) -> None:
        with self.lock:
            self.rejected[rule] = self.rejected.get(rule, 0) + 1

    def snapshot(self) -> dict:
        with self.lock:
            return {"requests": self.requests, "rejected": dict(self.rejected), "auth_failures": self.auth_failures,
                    "dropped_connections": self.dropped_connections}


def _no_duplicate_keys(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _depth(value, level=1) -> int:
    # b9b B4: iterative, so a body nested past the interpreter's recursion limit (json.loads accepts about 990 levels)
    # is a 400 like any other too-deep body, never a RecursionError and a 500
    deepest, stack = level, [(value, level)]
    while stack:
        item, at = stack.pop()
        deepest = max(deepest, at)
        if isinstance(item, dict):
            stack.extend((v, at + 1) for v in item.values())
        elif isinstance(item, list):
            stack.extend((v, at + 1) for v in item)
    return deepest


ERRORS = {400: "bad request", 401: "unauthorized", 403: "forbidden", 404: "not found", 405: "method not allowed",
          411: "length required", 413: "too large", 414: "too long", 415: "unsupported media type",
          417: "expectation failed", 421: "misdirected request", 431: "headers too large", 500: "internal error",
          501: "not implemented", 503: "unavailable", 505: "version not supported"}


class _Handler(BaseHTTPRequestHandler):
    server_version = "mc-collector"
    sys_version = ""
    protocol_version = "HTTP/1.0"
    timeout = SOCKET_TIMEOUT_S
    server: "ChannelServer"

    # --- stdlib defaults that leak (D3) ---------------------------------------------------------------------------------------
    def version_string(self) -> str:
        return "mc-collector"

    def log_message(self, format, *args) -> None:  # noqa: A002 - the default writes the path and query to stderr
        return

    def log_error(self, format, *args) -> None:  # noqa: A002
        return

    def send_error(self, code, message=None, explain=None) -> None:  # the default echoes the request line in HTML
        self.server.counters.reject(f"http_{int(code)}")
        self._reply(int(code), {"error": ERRORS.get(int(code), "error")})

    def handle_expect_100(self) -> bool:
        self.send_error(417)
        return False

    # --- one request ---------------------------------------------------------------------------------------------------------
    def setup(self) -> None:
        super().setup()
        self._body_read = False
        self._declared = 0
        self._proof = None  # set once a request is authenticated: every answer to it is signed
        self._pool = None  # A5: the route pool slot this request holds
        # S5: shutdown() does not wake a recv that is already blocked on Windows, so reads during the request also time
        # out after READ_RECV_TIMEOUT_S; with the total deadline below, no connection holds a slot much past ~3 s
        self.connection.settimeout(READ_RECV_TIMEOUT_S)
        self._deadline = threading.Timer(READ_DEADLINE_S, self._expire)
        self._deadline.daemon = True
        self._deadline.start()

    def _expire(self) -> None:  # a slow client (a byte now and then): cut it off at the total deadline
        self.server.counters.reject("deadline")
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def finish(self) -> None:
        self._deadline.cancel()
        if self._pool is not None:
            self._pool.release()
            self._pool = None
        try:
            super().finish()
        except OSError:
            pass

    def handle(self) -> None:
        self.close_connection = True
        try:
            self.handle_one_request()
        except (OSError, ValueError):
            pass

    def handle_one_request(self) -> None:
        self.raw_requestline = self.rfile.readline(65537)
        if not self.raw_requestline:
            return
        if len(self.raw_requestline) > 65536:
            self.requestline, self.request_version, self.command = "", "HTTP/1.0", ""
            self.send_error(414)
            return
        if not self.parse_request():  # sends its own (overridden, fixed) error
            return
        with self.server.counters.lock:
            self.server.counters.requests += 1
        try:
            self._dispatch()
        except Exception:  # never leak a traceback; the type is not even needed by the client
            self.server.counters.reject("handler_error")
            self._reply(500, {"error": "internal error"})

    def _drain(self) -> None:
        """Read (never parse) a declared body up to the cap, so an early error is seen as a status, not a reset (D9)."""
        if not self._body_read and 0 < self._declared <= self._cap:
            try:
                self.rfile.read(self._declared)
            except OSError:
                pass
        self._body_read = True

    def _refuse(self, status: int, rule: str) -> None:
        self.server.counters.reject(rule)
        self._drain()
        self._reply(status, {"error": ERRORS.get(status, "error")})

    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        try:
            self.send_response_only(status)
            self.send_header("Server", "mc-collector")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            if self._proof is not None:
                self.send_header(RESPONSE_HEADER, self._proof(status, body))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def _peer(self) -> tuple | None:
        """C1a: (the server's port, the client's port) of this connection, for the launcher's app-port lookup."""
        try:
            local, remote = self.server.server_address[1], self.client_address[1]
        except (AttributeError, IndexError, TypeError):
            return None
        return (local, remote) if type(local) is int and type(remote) is int else None

    def _dispatch(self) -> None:
        headers, server = self.headers, self.server
        self._cap = DEFAULT_MAX_BODY
        length = headers.get("Content-Length")
        self._declared = int(length) if isinstance(length, str) and LENGTH_RX.fullmatch(length) else 0
        # the RAW target from the request line: http.server rewrites a leading "//" in self.path (D8: exact matching)
        words = self.requestline.split()
        target = words[1] if len(words) == 3 else ""
        if not target.startswith("/") or target.startswith("//"):  # absolute-form, garbage, or a doubled slash
            return self._refuse(400, "target")
        if headers.get("Origin") is not None:
            return self._refuse(403, "origin")
        if any(headers.get(name) is not None for name in BROWSER_HEADERS):
            return self._refuse(403, "browser")
        hosts = headers.get_all("Host") or []
        if len(hosts) != 1 or hosts[0].strip().lower() not in server.allowed_hosts:
            return self._refuse(421, "host")
        if any(len(headers.get_all(name) or []) > 1 for name in SINGLE_HEADERS):
            return self._refuse(400, "duplicate_header")
        if sum(len(k) + len(v) + 4 for k, v in headers.items()) > MAX_HEADER_BYTES:
            return self._refuse(431, "header_size")
        path, _, query = target.partition("?")
        methods = server.routes_by_path.get(path)
        if methods is None:
            return self._refuse(404, "not_found")
        route = methods.get(self.command)
        if route is None:
            return self._refuse(405, "method")
        self._cap = route.max_body
        if query or "?" in target:
            return self._refuse(400, "query")
        if headers.get("Transfer-Encoding") is not None:
            return self._refuse(400, "transfer_encoding")
        if length is not None and not LENGTH_RX.fullmatch(length):
            return self._refuse(400, "content_length")
        if self.command == "POST" and length is None:
            return self._refuse(411, "length_required")
        if self._declared > route.max_body:
            return self._refuse(413, "too_large")
        if self.command == "GET" and self._declared:
            return self._refuse(400, "get_body")
        body = self.rfile.read(self._declared) if self._declared else b""
        self._body_read = True
        if len(body) != self._declared:
            return self._refuse(400, "short_body")
        self._deadline.cancel()  # the request is in: the read deadline is over
        self.connection.settimeout(SOCKET_TIMEOUT_S)
        pool = server.pools.get(route.pool)  # A5: after the body is in (a slow sender can't hold a slot, review R3), before the MAC
        if pool is not None:
            if not pool.acquire(blocking=False):
                return self._refuse(503, "pool_full")
            self._pool = pool
        request = Request(self.command, path, headers, body, peer=self._peer())
        if not route.principal.check(request):
            if request.busy:
                return self._refuse(503, "nonce_cache_full")
            with server.counters.lock:
                server.counters.auth_failures += 1
            return self._refuse(401, "auth")
        if request.authed:
            principal = route.principal
            self._proof = lambda status, body: principal.response_proof(request, status, body)
        if self.command == "POST":
            ctype = headers.get("Content-Type")
            if ctype is None or not CONTENT_TYPE_RX.fullmatch(ctype.strip()):
                return self._refuse(415, "content_type")
            try:
                parsed = json.loads(body.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
            except (ValueError, UnicodeDecodeError, RecursionError):
                return self._refuse(400, "json")
            if not isinstance(parsed, dict) or _depth(parsed) > MAX_JSON_DEPTH:
                return self._refuse(400, "json")
            request.json = parsed
        status, payload = route.handler(request)
        self._reply(status, payload)


class ChannelServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 16

    def __init__(self, port: int, routes: list[Route]):
        self.port = port
        self.counters = Counters()
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        self.routes_by_path: dict[str, dict[str, Route]] = {}
        for route in routes:
            self.routes_by_path.setdefault(route.path, {})[route.method] = route
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.pools = {name: threading.BoundedSemaphore(cap) for name, cap in POOL_CAPS.items()}  # A5
        # 5.2 CH: the accept loop's progress, plain counters (the loop thread writes, the watchdog only reads)
        self.loop_beats = 0  # loop turns that made progress: a wait with nothing queued, or a connection taken
        self.accepts = 0  # connections taken off the queue
        self.finished = 0  # connections whose handler thread has ended
        self.busy = 0  # connections being handled now (slots held)
        self.loop_restarts = 0
        self.loop_failed = False  # the loop failed more than LOOP_RESTARTS times and was left stopped
        self._tried = self._taken = 0  # this loop turn: accept attempts, connections taken
        self._busy_lock = threading.Lock()
        self._stopping = False
        self.served = False  # serve() has started the loop at least once
        super().__init__((HOST, port), _Handler)
        self.port = self.server_address[1]  # the bound port (tests bind port 0)
        self.allowed_hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}

    def server_bind(self) -> None:
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = HOST, self.server_address[1]  # no getfqdn(): no DNS lookups

    def server_activate(self) -> None:
        super().server_activate()
        # 5.2 CH: a connect that vanished between select() and accept() must not hold the loop until the next one (an
        # accepted socket is made blocking again by socket.accept(); the handler sets its own timeouts)
        self.socket.settimeout(ACCEPT_TIMEOUT_S)

    # --- 5.2 CH: the accept loop, its progress, and a bounded stop ---------------------------------------------------------
    def get_request(self):
        self._tried += 1
        try:
            pair = super().get_request()
        except OSError:  # (serve_forever drops it; counted here, by rule name only)
            self.counters.reject("accept_error")
            raise
        self._taken += 1
        self.accepts += 1
        return pair

    def service_actions(self) -> None:
        """Once per loop turn: a beat when the turn waited with nothing queued or took a connection. A turn whose
        accept failed is no progress (a loop that keeps failing to accept is as stuck as one that stopped)."""
        if self._tried == 0 or self._taken:
            self.loop_beats += 1
        self._tried = self._taken = 0

    def serve(self, poll_interval: float = 0.5) -> None:
        """serve_forever, started again after a failure (an error from select() ends serve_forever, and a thread that
        dies under pythonw logs nothing): at most LOOP_RESTARTS times in all, each logged by its type name. Returns when
        stopped, or after the last failure with loop_failed set (the watchdog then acts)."""
        while not self._stopping:
            began = time.monotonic()
            try:
                self.served = True
                self.serve_forever(poll_interval)
                return
            except Exception as error:  # noqa: BLE001 - any failure stops accepting; the type name is all that is logged
                if self._stopping:
                    return
                if time.monotonic() - began >= LOOP_HEALTHY_S:  # (review 5) only failures close together add up
                    self.loop_restarts = 0
                if self.loop_restarts >= LOOP_RESTARTS:
                    self.loop_failed = True
                    log.error("channel accept loop stopped (%s) after %d restarts", type(error).__name__,
                              self.loop_restarts)
                    return
                self.loop_restarts += 1
                log.warning("channel accept loop failed (%s); restart %d of %d", type(error).__name__,
                            self.loop_restarts, LOOP_RESTARTS)
                time.sleep(LOOP_RESTART_PAUSE_S)

    def shutdown(self) -> None:
        self._stopping = True  # (before the stdlib's flag: serve() must not start the loop again)
        super().shutdown()

    def stop(self, timeout: float | None = None) -> bool:
        """shutdown() with a bound: True when the loop ended in time. A wedged loop never ends, and shutdown() would
        wait for it forever (the collector's exit after the watchdog fired must not hang there)."""
        self._stopping = True
        if not self.served:  # (review 8) the loop never ran: nothing to wait for (shutdown() would wait forever)
            return True
        waiter = threading.Thread(target=self.shutdown, name="channel-stop", daemon=True)
        waiter.start()
        waiter.join(STOP_WAIT_S if timeout is None else timeout)
        return not waiter.is_alive()

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):  # over the connection cap: close at once
            with self.counters.lock:
                self.counters.dropped_connections += 1
            self.shutdown_request(request)
            return
        with self._busy_lock:
            self.busy += 1
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._free_slot(finished=False)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._free_slot(finished=True)

    def _free_slot(self, *, finished: bool) -> None:
        with self._busy_lock:
            self.busy -= 1
            self.finished += finished
        self._slots.release()

    def handle_error(self, request, client_address) -> None:  # the default prints a traceback with the request to stderr
        self.counters.reject("server_error")


class AcceptWatchdog:
    """5.2 CH: notices a channel that stopped serving. check() runs once per tick and returns a fixed reason, or None:
      * "loop stopped": the accept loop failed past its restarts;
      * "no accept progress": no loop beat for `ticks` ticks in a row (the loop died or is wedged; either way the next
        connect cannot be served, so no pending connect is needed to say so);
      * "every slot held": every connection slot held and none freed for `ticks` ticks in a row while connects were
        turned away (the handlers are wedged).
    Staleness is counted in the watchdog's own ticks, never as a clock difference: after a sleep or a clock step the
    loop beats again within a poll interval, long before `ticks` stale ticks add up."""

    def __init__(self, server: ChannelServer, ticks: int | None = None):
        self.server, self.ticks = server, WATCHDOG_TICKS if ticks is None else ticks
        self.stale = 0  # ticks in a row without a loop beat
        self.saturated = 0  # ticks in a row with every slot held and none freed
        self._seen = None  # (beats, finished) at the last tick
        self._drops_at = 0  # dropped connections when the saturated spell began

    def check(self) -> str | None:
        server = self.server
        if server.loop_failed:
            return "loop stopped"
        seen = (server.loop_beats, server.finished)
        dropped = server.counters.dropped_connections
        last, self._seen = self._seen, seen
        if last is None:
            self._drops_at = dropped
            return None
        self.stale = self.stale + 1 if seen[0] == last[0] else 0
        if server.busy >= MAX_CONNECTIONS and seen[1] == last[1]:
            if self.saturated == 0:
                self._drops_at = dropped
            self.saturated += 1
        else:
            self.saturated = 0
        if self.stale >= self.ticks:
            return "no accept progress"
        if self.saturated >= self.ticks and dropped > self._drops_at:
            return "every slot held"
        return None

    def counts(self) -> dict:
        server = self.server
        return {"ticks": max(self.stale, self.saturated), "accepts": server.accepts, "beats": server.loop_beats,
                "restarts": server.loop_restarts, "busy": server.busy,
                "dropped": server.counters.dropped_connections}

    def run(self, stop: threading.Event, on_stuck, tick_s: float | None = None, on_error=None) -> None:
        """Tick until `stop` is set; on the first reason, call on_stuck(reason, counts) once and return. If on_stuck
        itself fails (a log handler that raises, say), on_error() is called instead of the thread dying silently."""
        while not stop.wait(WATCHDOG_TICK_S if tick_s is None else tick_s):
            reason = self.check()
            if reason is not None:
                try:
                    on_stuck(reason, self.counts())
                except Exception:  # noqa: BLE001 - (review 6) the exit must still happen
                    if on_error is not None:
                        on_error()
                return


def routes_table(server: ChannelServer) -> list[tuple[str, str, object]]:
    """(method, path, principal) for every route: tests assert every route but health needs the app principal."""
    return [(m, p, r.principal) for p, methods in server.routes_by_path.items() for m, r in methods.items()]
