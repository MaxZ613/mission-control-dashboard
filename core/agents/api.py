"""Stage 3 A3: the read side of the agents API, for server.py (which stays thin).

What is here, and why it is here rather than in server.py:
  * the app principal for the Tauri -> server.py hop (`AppAuth`): the same signed construction as the collector channel
    (docs/v3-collector-channel.md section 3.4), X-MC-Auth on the request and X-MC-Auth-Response on every answer to a signed
    request, but with its OWN domain strings (mc-api-req-v1 / mc-api-resp-v1), so a request signed for one hop can never
    verify on the other (review S5);
  * single-use stream tickets (`TicketBook`), because an EventSource cannot send a custom header;
  * the signed client for the collector's channel (`CollectorClient`): every answer is verified, an unverified answer is
    "no answer";
  * an incremental, in-process view of the event store (`AgentsView`): a StoreReader (mode=ro) opened per refresh, short
    statements only, fed by seq, rebuilt when the store says something was deleted (a wipe or a prune), when a pruned run
    that was already counted gets its summary, and on a timer (an in-place reassignment or fill-in is invisible to a reader);
  * the three projections the widgets read (live board, needs attention, usage), with privacy masking and the pricer seam.

Nothing here reads agent files, writes the store, logs a value from the store or echoes a header or a body. Every string
an answer carries is re-checked against the schema's own patterns, so a row planted in the store with free text cannot
reach a response (the API is an allowlist of fields, and each field an allowlist of shapes).
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import http.client
import json
import logging
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import agents_settings, alerts, channel, eta, projects as proj, redact, schema, winsec
from . import projections as pj
from . import hidden_runs  # HR (stage 5.1)
from . import quiet  # 5.2 SN/FO
from . import desk  # 5.2 CM: the desk's log, pairing and open request
from . import family  # 5.2 FE: an idle session's helpers, and the background of a row that is not idle
from .paths import STORE_FILE, STORE_SUBDIR
from .store import StoreError, StoreReader, to_ts

logger = logging.getLogger("server.agents")

PRIVACY_LEVELS = ("off", "semi", "full")
DEFAULT_PRIVACY = "full"  # a request that names no level gets the most masked answer (fail closed)
SECRET_SUBDIR = Path("MissionControl")
# The browser and demo builds sign with this well-known key (frontend/src/api/agentsSigner.ts holds the same bytes). Only the
# demo server accepts it: a real server.py refuses to run its agents routes with it (load_app_key), so a leaked demo build
# can never sign for the real app.
DEMO_KEY = channel.DEMO_KEY  # sha256(b"mission-control demo signer v1 (never a real secret)"); the collector refuses it too

# --- the read path's bounds ---------------------------------------------------------------------------------------------------
BATCH = 2000  # events per SELECT (one short statement each)
MAX_EVENTS_PER_REFRESH = 60_000  # a refresh reads at most this many new events...
MAX_SECONDS_PER_REFRESH = 0.75  # ...and stops after this long; the rest is read by the next refresh (the answer says partial)
REPRICE_SHARE = 0.5  # Antigravity re-pricing after a read gets this share of MAX_SECONDS_PER_REFRESH (the rest: next refresh)
# A shadow rebuild from seq 0 catches in-place changes a reader cannot see. The store's rewrite_gen starts one for every
# fill, reassignment and transcript copy (A5), so the timer is only a backstop (S4-perf F2: 300 s -> 30 min).
REBUILD_EVERY_S = 1800.0
USAGE_KEEP_DAYS = 8  # per-request usage records are kept this long (the widest window is 7 local days)
SHADOW_SHARE = 0.4  # HC-app: a shadow rebuild step reads for this share of MAX_SECONDS_PER_REFRESH (S4-perf: off the lock)
CATCH_UP_SHARE = 0.05  # S4-perf F2: the final catch-up before a swap (under the lock) reads for at most this share
CATCH_UP_BATCH = 500  # ...and at most this many events (review R3: the time is checked between batches only)
MAX_FAILED_STEPS = 3  # review R2: a rebuild whose steps fail this many times in a row is given up
REFRESH_MIN_S = 0.5  # two refreshes closer than this share the first one's work
# s4-fix2: the cold start. While the view is behind (it has read nothing yet, or the last refresh stopped partial), a refresh
# reads for at most this long under the lock (and re-prices for REPRICE_SHARE of it), so a route or the stream poll waits
# for one short slice, not for 0.75 s of reading plus 0.375 s of pricing, then for its own slice. The catch-up loop reads
# the slices back to back off the routes' path (CATCH_UP_RUNNER), letting the lock go CATCH_UP_PAUSE_S between two, for at
# most CATCH_UP_MAX_S; a refresh that waited for another one to finish answers from it (the answer says partial meanwhile).
CATCH_UP_SLICE_S = 0.2
CATCH_UP_PAUSE_S = 0.02
CATCH_UP_MAX_S = 300.0
CATCH_UP_COOLDOWN_S = 60.0  # fix round L1: after a loop gave up at CATCH_UP_MAX_S, no new loop for this long (polls go on)
# wi-m: the first catch-up's guard. A view reads from seq 0 over many refreshes after a start (or a reset: a wipe, a prune,
# the store replaced), and its half-read state is wrong in ways that look real: a run whose waiting_approval has been read,
# but not the event that answered it, is Needs you (and an open alert, so a toast) until the read reaches the answer, and
# the rows and their order change on every poll. A shadow rebuild was already swapped in only once complete; the main
# view's own first catch-up now has the same guard: until it has reached the store's head (and priced its usage), the
# live, attention and usage answers say `warmup: "loading"` and serve an empty state (no rows, no counts, no alerts).
# Bounded: after WARM_MAX_S (counted from the first read, not from when the view was made) still behind, the answers
# say "late" and serve the rows (the page never stays on Loading for ever), still with no alerts. Once "ready", later
# incremental reads, a timer rebuild and a rewrite rebuild never make it loading again (they keep serving, as before).
WARM_MAX_S = 30.0
WARMUP_STATES = ("loading", "late", "ready")
TICKET_TTL_S = 30.0
TICKET_CAP = 64
COLLECTOR_TIMEOUT_S = 5.0
COLLECTOR_WIPE_TIMEOUT_S = 35.0  # the collector waits up to 30 s for its writer
COLLECTOR_SUGGEST_TIMEOUT_S = 2.0  # A3c: the suggestions are an extra on the projects answer, never worth a long wait
COLLECTOR_LAUNCH_TIMEOUT_S = 30.0  # B7: prepare runs git (rev-parse, show, cat-file) in the collector

STREAM_PATH = "/api/agents/stream"
STATUS_PILLS = pj.STATUS_PILLS  # wi-n: moved to projections (shared with the status route's counts)
pill_of = pj.pill_of  # s4-fix2's rule, moved unchanged
COST_LABELS = {"claude-code": "estimate (subscription)", "antigravity": "estimate (API list price)",
               "claude-code-3p": "estimate (API list price)"}  # A3d: the enterprise install is API-billed
# A3d: the kinds whose desktop session id is served (stage 4's jump link). The claude:// handler opens the MAIN desktop app,
# so a session of the enterprise install (claude-code-3p) gets no id: no link that would open the wrong app.
JUMP_KINDS = frozenset({"claude-code"})  # by STORED kind: agent-mode runs (claude-code-3p) get none; Code-tab ones keep it
REPORTED_LABEL = "reported"  # A3d: the usage ledger's own figures (the enterprise install), shown beside the estimate
BILLING_LABELS = {"subscription": "estimate (subscription)", "api": "estimate (API list price)",
                  "credits": "estimate (credits)"}  # A6's billing setting -> the cost label
# A6's cost bases, strongest first. A total shows the label of its WEAKEST priced basis: one assumed-model request makes
# the whole total an assumption. "estimated" takes the billing label (subscription, API list price, credits).
BASIS_ORDER = ("reported", "estimated", "estimated-tier", "estimated-assumed")
BASIS_LABELS = {"estimated-tier": "estimate (tier-mapped)", "estimated-assumed": "estimate (assumed model)"}
NO_PRICE_LABEL = "—"  # nothing in the total is priced
# A8: billed images (Antigravity's generate_image, priced per image) are in the cost; image_note (by cost_view) counts them.
AGENT_KIND_ANTIGRAVITY = "antigravity"  # prices.AGENT_KIND_ANTIGRAVITY
WINDOW_KEYS = ("today", "week", "five_hours")
TOKEN_KEYS = pj.TOKEN_KEYS
MAX_OLDER = 100  # A3b: the "older idle" runs a live answer lists (the count is exact)
MAX_PROJECTS = 500  # A3b: the projects a projects answer lists, most recently seen first
MAX_INHERIT = 8  # A3b: how far up its parents a run without a project of its own looks for one
RUN_CLASSES = frozenset({"orchestrator", "solo", "subagent"})  # prices.RUN_CLASSES
ASSUMED_BASES = frozenset({"assumed", "tier"})


class SecretUnavailable(Exception):
    """The app secret is missing, not private, malformed or the demo key. The message names the check only."""


SECRET_MISSING = "secret file missing"  # the one failure that is looked for again (the collector may not have run yet)
RETRY_MISSING_S = 10.0


# --- the pricer seam: A6's exact contract, `core.agents.prices.price_usage(data, ts, *, kind, table=None)` returning its own
# `Price(cost_usd: float | None, cost_basis: str)`. The merge wiring is `AgentsConfig(pricer=prices.price_usage)`. ----------
@dataclass(frozen=True)
class Price:
    cost_usd: float | None
    cost_basis: str


Pricer = Callable[..., object]  # pricer(data: Mapping, ts: str, *, kind: str) -> an object with cost_usd and cost_basis
BillingFor = Callable[[str], "str | None"]  # agent kind -> "subscription" | "api" | "credits" | None (A6's billing_for)
UNPRICED = Price(None, "unknown")


def _safe_price(pricer: Pricer | None, data: Mapping, ts: str, kind: str, **context) -> tuple[Price, bool]:
    """(the validated price, whether the pricer failed). Duck-typed on purpose (review S1): A6's `Price` is its own class,
    so only the two fields are read and checked: `cost_usd` a finite non-negative number or None, `cost_basis` a string
    matching COST_BASIS_RX. A pricer that raises (a wrong call shape included) counts as unpriced AND as an error, which
    health reports, so a broken seam is visible instead of silently pricing nothing."""
    if pricer is None:
        return UNPRICED, False
    try:
        price = pricer(data, ts, kind=kind, **context)  # context: A6's run_class, chain, settings (Antigravity)
        cost, basis = getattr(price, "cost_usd"), getattr(price, "cost_basis")
    except Exception:  # never take the usage view down; never logged (the text could carry content)
        return UNPRICED, True
    if cost is None:
        return UNPRICED, False
    if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not (0 <= cost < 1e9) or cost != cost:
        return UNPRICED, True
    if not isinstance(basis, str) or not schema.COST_BASIS_RX.fullmatch(basis) or basis == "unknown":
        return UNPRICED, True
    return Price(float(cost), basis), False


# --- the secret -------------------------------------------------------------------------------------------------------------
def default_secret_dir(env: Mapping | None = None) -> Path | None:
    import os
    base = (os.environ if env is None else env).get("LOCALAPPDATA")
    return Path(base) / SECRET_SUBDIR if base else None


def default_store_path(env: Mapping | None = None) -> Path | None:
    import os
    base = (os.environ if env is None else env).get("LOCALAPPDATA")
    return Path(base) / STORE_SUBDIR / STORE_FILE if base else None


def load_app_key(secret_dir: Path | None, *, check=None) -> bytes:
    """Read the collector-made app secret (never create it: only the collector does). The folder and the file must pass
    check_private, the file must hold exactly 64 lower-case hex characters, and it must not be the demo key."""
    check = check or winsec.check_private
    if secret_dir is None:
        raise SecretUnavailable("no secret folder")
    path = Path(secret_dir) / channel.SECRET_FILE
    if not path.is_file():
        raise SecretUnavailable(SECRET_MISSING)
    try:
        check(Path(secret_dir))
        check(path)
    except winsec.NotPrivate:
        raise SecretUnavailable("secret file ACL") from None
    try:
        with open(path, "rb") as handle:
            raw = handle.read(130)
    except OSError as error:
        raise SecretUnavailable(f"secret file unreadable ({type(error).__name__})") from None
    text = raw.decode("ascii", "replace")
    text = text[:-1] if text.endswith("\n") else text
    if not channel.HEX64_RX.fullmatch(text):
        raise SecretUnavailable("secret file malformed")
    key = bytes.fromhex(text)
    if hmac.compare_digest(key, DEMO_KEY):
        raise SecretUnavailable("secret file holds the demo key")
    return key


class KeySource:
    """A second chance for a secret that was only MISSING when server.py started (review S7): the collector creates it,
    and it may start after the dashboard. `poll()` reads it again at most every `every_s` and answers (key, collector)
    once it loads. Any other failure (ACL, malformed, unreadable, the demo key) is final, as at start: fail closed, never
    retried into success. Thread-safe; nothing is logged but the check's name."""

    def __init__(self, load: Callable[[], bytes], make_collector: Callable[[bytes], object], *,
                 every_s: float = RETRY_MISSING_S, mono=time.monotonic):
        self._load, self._make_collector = load, make_collector
        self.every_s, self.mono = every_s, mono
        self._last = mono()  # the load at start was the first try
        self._lock = threading.Lock()
        self.final = False

    def poll(self) -> tuple[bytes, object] | None:
        with self._lock:
            if self.final:
                return None
            now = self.mono()
            if now - self._last < self.every_s:
                return None
            self._last = now
            try:
                key = self._load()
            except SecretUnavailable as error:
                if str(error) != SECRET_MISSING:
                    self.final = True
                    logger.warning("agents routes off: %s", error)
                return None
            self.final = True
            return key, self._make_collector(key)


@dataclass
class AgentsConfig:
    """What server.py needs for the agents routes. `key` None: the routes answer 503 (the rest of the dashboard works);
    `reason` says which check failed (a fixed text). `demo` is set only by tools/demo_server.py: it is the one place the
    demo key is accepted."""
    key: bytes | None = field(repr=False)  # never in a repr, a log line or a traceback's locals
    store_path: Path | None
    collector: object | None = None  # CollectorClient-like: health(), wipe(include_salt)
    reason: str | None = None
    demo: bool = False
    pricer: Pricer | None = None  # prices.price_usage
    billing_for: BillingFor | None = None  # prices.billing_for: (kind) or, with load_settings, (kind, settings)
    context_pricer: Pricer | None = None  # prices.price_usage_in_context: Antigravity usage, priced in its run's context
    contexts: Callable | None = None  # prices.antigravity_contexts: events -> {run_id: (run_class, chain)}
    load_settings: Callable | None = None  # prices.load_billing: read once per refresh
    load_agents_settings: Callable | None = None  # A3b: agents_settings.load of the collector's file, once per refresh
    assumed: Callable | None = None  # A3b: prices.assumed_model (an Antigravity run's assumed model, for its model line)
    local_tz: object = None
    stream_poll_s: float = 1.0
    load_launch_settings: Callable | None = None  # B7: launcher.load_settings of the collector's agents-launch.json
    retry: KeySource | None = field(default=None, repr=False)  # set only when the secret was missing at start


def config_from_environment(env: Mapping | None = None, *, check=None, collector_port: int | None = None) -> AgentsConfig:
    """The real configuration (python server.py at start): the app secret and the store under %LOCALAPPDATA%. A secret
    that fails any check leaves the agents routes off (503) with the check's name logged, never a path or a value."""
    import os
    env = os.environ if env is None else env
    store = default_store_path(env)
    port = collector_port
    if port is None:
        raw = env.get("MC_COLLECTOR_PORT", "")
        port = int(raw) if raw.isascii() and raw.isdigit() and 1024 <= int(raw) <= 65535 else channel.DEFAULT_PORT
    secret_dir = default_secret_dir(env)
    # A3b (fix round 7): the agents settings file sits next to the store, where the collector (--store) writes it
    extras = {**a6_pricing(env), **a3b_settings(path=store.parent / agents_settings.SETTINGS_FILE if store else None),
              **b7_launch_settings(store)}
    try:
        key = load_app_key(secret_dir, check=check)
    except SecretUnavailable as error:
        logger.warning("agents routes off: %s", error)
        retry = None
        if str(error) == SECRET_MISSING:  # the collector may create it later: look again, throttled
            retry = KeySource(lambda: load_app_key(secret_dir, check=check), lambda k: CollectorClient(k, port))
        # (fix round 1) the view is built once from this config: a secret found later must find names and pricing wired
        return AgentsConfig(None, store, None, reason=str(error), retry=retry, **extras)
    return AgentsConfig(key, store, CollectorClient(key, port), **extras)


def a3b_settings(env: Mapping | None = None, path: Path | None = None) -> dict:
    """AgentsConfig's A3b field: the collector's agents settings file (labels, the titles opt-in), read once per refresh
    from `path` (config_from_environment: next to the store), else from %LOCALAPPDATA% under `env`. server.py only ever
    READS it."""
    target = path if path is not None else agents_settings.settings_path(env)
    return {"load_agents_settings": lambda: agents_settings.load(target)}


def a6_pricing(env: Mapping | None = None, billing_path: Path | None = None) -> dict:
    """AgentsConfig's pricing fields wired to A6 (core/agents/prices.py): Claude usage by price_usage; Antigravity usage by
    price_usage_in_context in its run's (run_class, chain) from antigravity_contexts; billing.json read once per refresh
    (from %LOCALAPPDATA% under `env`, or `billing_path`) for the billing labels and the assumed models."""
    from . import prices
    if billing_path is not None:
        load = lambda: prices.load_billing(billing_path)  # noqa: E731
    else:
        load = lambda: prices.load_billing(env=env)  # noqa: E731
    return {"pricer": prices.price_usage, "context_pricer": prices.price_usage_in_context,
            "contexts": prices.antigravity_contexts, "load_settings": load, "billing_for": prices.billing_for,
            "assumed": prices.assumed_model}


# --- the app principal on the Tauri -> server.py hop -------------------------------------------------------------------------
# The same construction as channel.py's (HMAC-SHA256 over NUL-joined fields, the same header shape and window), with this
# hop's own domain strings: the app key signs both hops, and without separate domains a request captured on one hop would
# verify on the other wherever a path matched (review S5). channel.py is left as it is (A5 owns it); the collector hop keeps
# mc-req-v1 / mc-resp-v1. frontend/src-tauri/src/signing.rs and frontend/src/api/agentsSigner.ts use these same strings.
API_REQ_DOMAIN = b"mc-api-req-v1"
API_RESP_DOMAIN = b"mc-api-resp-v1"


def _api_mac(key: bytes, ts: str, nonce: str, method: str, path: str, body: bytes) -> str:
    message = b"\0".join((API_REQ_DOMAIN, ts.encode(), nonce.encode(), method.upper().encode(), path.encode("utf-8"),
                          hashlib.sha256(body).hexdigest().encode()))
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def sign_api_request(key: bytes, method: str, path: str, body: bytes = b"", *, now_ms: int | None = None,
                     nonce: str | None = None) -> str:
    """The X-MC-Auth value for one request on the Tauri -> server.py hop (Rust signs these; tests and the demo use this)."""
    ts = str(int(time.time() * 1000) if now_ms is None else now_ms).zfill(13)
    nonce = nonce or secrets.token_hex(16)
    return f"v1.{ts}.{nonce}.{_api_mac(key, ts, nonce, method, path, body)}"


def verify_api_request(key: bytes, header: str | None, method: str, path: str, body: bytes, nonces: channel.NonceCache, *,
                       now_ms: int | None = None, window_ms: int = channel.WINDOW_MS) -> bool:
    if not isinstance(header, str):
        return False
    match = channel.AUTH_RX.fullmatch(header)
    if not match:
        return False
    ts, nonce, mac = match.groups()
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    if abs(now_ms - int(ts)) > window_ms:
        return False
    if not hmac.compare_digest(_api_mac(key, ts, nonce, method, path, body), mac):
        return False
    return nonces.add(nonce, int(ts))  # only a request with a valid mac may take a nonce slot


def sign_api_response(key: bytes, request_header: str, status: int, body: bytes) -> str:
    nonce = request_header.split(".")[2]
    message = b"\0".join((API_RESP_DOMAIN, nonce.encode(), str(int(status)).encode(), hashlib.sha256(body).hexdigest().encode()))
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def verify_api_response(key: bytes, request_header: str, status: int, body: bytes, response_header: str | None) -> bool:
    if not isinstance(response_header, str) or not channel.HEX64_RX.fullmatch(response_header):
        return False
    return hmac.compare_digest(sign_api_response(key, request_header, status, body), response_header)


class AppAuth:
    """Checks X-MC-Auth on a request (format, +-30 s, MAC over method, raw path with its query, body hash; then a new
    nonce) and makes the X-MC-Auth-Response proof for every answer to a request that passed."""

    def __init__(self, key: bytes, nonces: channel.NonceCache | None = None):
        self._key = key
        self.nonces = nonces or channel.NonceCache()

    def verify(self, header: str | None, method: str, raw_path: str, body: bytes) -> bool:
        return verify_api_request(self._key, header, method, raw_path, body, self.nonces)

    def proof(self, header: str, status: int, body: bytes) -> str:
        return sign_api_response(self._key, header, status, body)

    @property
    def busy(self) -> bool:
        return self.nonces.full


class TicketBook:
    """Single-use, short-lived stream tickets. A ticket is 128 random bits, bound to one path, valid TICKET_TTL_S, and is
    gone the moment it is redeemed (or tried against another path). Bounded: when full, the oldest expired ones go, then
    issuing fails (the route answers 503) rather than evicting a live one."""

    def __init__(self, ttl_s: float = TICKET_TTL_S, cap: int = TICKET_CAP, mono=time.monotonic):
        self.ttl_s, self.cap, self.mono = ttl_s, cap, mono
        self._tickets: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def issue(self, path: str = STREAM_PATH) -> str | None:
        now = self.mono()
        with self._lock:
            self._tickets = {t: v for t, v in self._tickets.items() if v[1] > now}
            if len(self._tickets) >= self.cap:
                return None
            ticket = secrets.token_hex(16)
            self._tickets[ticket] = (path, now + self.ttl_s)
            return ticket

    def valid(self, ticket: str | None, path: str) -> bool:
        """A8 (review): would redeem() take it? Nothing is used up (the stream route asks this before it says busy)."""
        if not isinstance(ticket, str) or len(ticket) != 32:
            return False
        now = self.mono()
        with self._lock:
            entry = None
            for known, value in self._tickets.items():  # constant-time compare against each live ticket
                if hmac.compare_digest(known, ticket):
                    entry = value
            return entry is not None and entry[0] == path and entry[1] > now

    def redeem(self, ticket: str | None, path: str) -> bool:
        if not isinstance(ticket, str) or len(ticket) != 32:
            return False
        now = self.mono()
        with self._lock:
            entry = None
            for known in list(self._tickets):  # constant-time compare against each live ticket
                if hmac.compare_digest(known, ticket):
                    entry = self._tickets.pop(known)
            if entry is None:
                return False
            return entry[0] == path and entry[1] > now


# --- the collector's channel, as a client -----------------------------------------------------------------------------------
@dataclass(frozen=True)
class CollectorAnswer:
    state: str  # "ok" | "down" (no connection) | "unverified" (an answer without a valid proof) | "error" (a verified non-200)
    body: dict | None = None
    status: int = 0


class CollectorClient:
    """Signed calls to the collector (127.0.0.1:<port>). Every answer must carry a valid X-MC-Auth-Response bound to the
    request's nonce, status and body (channel.verify_response); anything else is treated as no answer."""

    def __init__(self, key: bytes, port: int = channel.DEFAULT_PORT, *, timeout_s: float = COLLECTOR_TIMEOUT_S):
        self._key, self.port, self.timeout_s = key, port, timeout_s

    def _call(self, method: str, path: str, payload: dict | None, timeout_s: float,
              max_bytes: int = 65536) -> CollectorAnswer:
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        header = channel.sign_request(self._key, method, path, body)
        headers = {"Host": f"127.0.0.1:{self.port}", channel.AUTH_HEADER: header}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection(channel.HOST, self.port, timeout=timeout_s)
        try:
            conn.request(method, path, body=body if payload is not None else None, headers=headers)
            response = conn.getresponse()
            data = response.read(max_bytes)  # (C5b: loop answers up to LOOP_MAX_ANSWER; every other route 64 KiB)
            proof = response.getheader(channel.RESPONSE_HEADER)
            status = response.status
        except (OSError, http.client.HTTPException):
            return CollectorAnswer("down")
        finally:
            conn.close()
        if not channel.verify_response(self._key, header, status, data, proof):
            return CollectorAnswer("unverified", status=status)
        try:
            parsed = json.loads(data)
        except ValueError:
            return CollectorAnswer("unverified", status=status)
        if not isinstance(parsed, dict):
            return CollectorAnswer("unverified", status=status)
        return CollectorAnswer("ok" if status == 200 else "error", parsed, status)

    def health(self) -> CollectorAnswer:
        return self._call("GET", "/health", None, self.timeout_s)

    def wipe(self, include_salt: bool, hello: dict | None = None) -> CollectorAnswer:
        """5.2 AS: with the user's Hello answer (the collector refuses a wipe without one)."""
        payload = {"include_salt": bool(include_salt)}
        if hello is not None:
            payload["hello"] = hello
        return self._call("POST", "/wipe", payload, COLLECTOR_WIPE_TIMEOUT_S)

    def hello_prepare(self, action: str) -> CollectorAnswer:
        """5.2 AS: a Hello challenge and summary for one gated move (core/agents/hello_gate.py)."""
        return self._call("POST", "/hello/prepare", {"action": action}, self.timeout_s)

    def hello_check(self, action: str, hello: dict) -> CollectorAnswer:
        """5.2 AS: is this the user's Hello answer for `action` (autostart off: server.py runs the switch)? Spent once."""
        return self._call("POST", "/hello/check", {"action": action, "hello": hello}, self.timeout_s)

    def settings(self, change: dict) -> CollectorAnswer:
        """A3b: one settings change (a label, or the titles switch; turning titles off purges the store, so it gets the
        wipe's timeout)."""
        return self._call("POST", "/settings", change, COLLECTOR_WIPE_TIMEOUT_S)

    def suggestions(self) -> CollectorAnswer:
        """A3c: the collector's in-memory folder-name suggestions. Asked for at privacy off only, and the request says so
        (the collector answers none otherwise). A short timeout: the projects answer waits for it."""
        return self._call("POST", "/suggestions", {"privacy": "off"}, COLLECTOR_SUGGEST_TIMEOUT_S)

    # B7: the launcher's routes (core/agents/collector.py launch_routes). Prepare runs a few git calls in the collector.
    def launches(self) -> CollectorAnswer:
        return self._call("GET", "/launch/list", None, self.timeout_s)

    def launch(self, action: str, payload: dict) -> CollectorAnswer:
        """One of prepare, commit, stop, settings (a fixed word: the path is never built from a request)."""
        path = {"prepare": "/launch/prepare", "commit": "/launch/commit", "stop": "/launch/stop",
                "settings": "/launch/settings", "options": "/launch/options",  # B8a: the dialog's options,
                "settings_prepare": "/launch/settings/prepare",  # and settings changes with Hello (H2)
                "settings_commit": "/launch/settings/commit",
                "requests_dismiss": "/launch/requests/dismiss"}[action]  # B8c
        return self._call("POST", path, payload, COLLECTOR_LAUNCH_TIMEOUT_S)
    def loop(self, action: str, payload: dict) -> CollectorAnswer:
        """C5b: one of the loop routes (a fixed word: the path is never built from a request)."""
        path = "/launch/loops/" + LOOP_ACTIONS[action]
        return self._call("POST", path, payload, COLLECTOR_LAUNCH_TIMEOUT_S, LOOP_MAX_ANSWER)

    # --- B1: the presence routes (the collector verifies everything; server.py checks shapes and forwards) ----------------
    def presence_status(self) -> CollectorAnswer:
        return self._call("GET", "/presence", None, self.timeout_s)

    def presence_challenge(self, purpose: str, bind: str) -> CollectorAnswer:
        return self._call("POST", "/presence/challenge", {"purpose": purpose, "bind": bind}, self.timeout_s)

    def presence_enrol(self, body: dict) -> CollectorAnswer:
        return self._call("POST", "/presence/enrol", body, self.timeout_s)

    def presence_remove(self, body: dict) -> CollectorAnswer:
        return self._call("POST", "/presence/remove", body, self.timeout_s)


# --- 5.2 CR: the server's own code, judged when the collector restarts (docs/briefs/s5-2-cr-report.md) ---------------------
# The page's rows are worked out HERE, from the store, by the same rule modules the collector uses (projections, family,
# eta ...), imported once when the server starts. A step that changes those rules is loaded by restarting the collector,
# but this process kept the old rules: the page then disagreed with the collector until the app was reopened (CR's cause:
# WN on 2026-11-30). So at each collector restart (a new process behind the channel) the server checks whether this
# checkout's files it has loaded still match what it loaded; if not, the health answer says `server_code: "stale"` and the
# app restarts its sidecar (frontend/src/api/rebase.ts). Nothing runs in the steady state: the check is one dict read per
# health answer (the page's existing poll), and the files are hashed only when the collector's identity changes.
CODE_ROOT = Path(__file__).resolve().parents[2]  # the checkout server.py runs from (core/agents/api.py -> the repo)
SERVER_CODE_STATES = ("current", "stale")
CODE_RESTART_SLACK_S = 5.0  # a collector whose uptime went back by more than this is a new process, even on the same pid


def loaded_sources(modules: Mapping | None = None, root: Path = CODE_ROOT) -> list[Path]:
    """This checkout's .py files this process has imported (sys.modules), sorted. Third-party modules, the venv and
    anything outside `root` are left out (a change there is not a step's code)."""
    import sys
    root = Path(root).resolve()
    venv = root / ".venv"
    found = set()
    for module in list((sys.modules if modules is None else modules).values()):
        name = getattr(module, "__file__", None)
        if not isinstance(name, str) or not name.endswith(".py"):
            continue
        try:
            path = Path(name).resolve()
        except (OSError, ValueError):
            continue
        if path.is_relative_to(root) and not path.is_relative_to(venv):
            found.add(path)
    return sorted(found)


def code_stamp(paths: list[Path], root: Path = CODE_ROOT) -> str:
    """One hash over each file's path (relative to `root`) and content; a missing or unreadable file counts as changed."""
    digest = hashlib.sha256()
    for path in paths:
        try:
            content = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            content = "missing"
        try:
            name = Path(path).relative_to(root).as_posix()
        except ValueError:
            name = Path(path).as_posix()
        digest.update(f"{name}\0{content}\n".encode())
    return digest.hexdigest()


_PROCESS_STAMP: list = []  # (paths, stamp) of this process's code, taken once (every app in a test process shares it)


def _process_code() -> tuple[list[Path], str, float]:
    """(paths, stamp, monotonic time of the stamp) of this process's code, taken once."""
    if not _PROCESS_STAMP:
        paths = loaded_sources()
        _PROCESS_STAMP.append((paths, code_stamp(paths), time.monotonic()))
    return _PROCESS_STAMP[0]


def _identity_num(value) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e15 else None


class CodeWatch:
    """5.2 CR: is this server's code still the code on disk? Asked only when the collector restarts. `seen(answer)` takes
    each collector health answer (CollectorClient.health) and returns "current" or "stale". The collector's identity is
    its pid, and its uptime going back (a reused pid); only a verified answer counts (an unverified one, a squatter, or
    "down" leaves the identity as it was). The first identity seen is only noted; a later different one re-hashes the
    files this process loaded (`stamp(paths)`) and compares them with the stamp taken at start. The FIRST identity is
    judged too when that collector started after this server's stamp (its uptime shorter than the server's own, review
    finding 1): the server may never have seen the collector before the restart (it was down, or no page polled health).
    "stale" stays (this process cannot load the new code): only a new server process answers "current" again. A failing
    stamp is "current" (never a restart on a guess). Thread-safe (health answers run in the threadpool)."""

    def __init__(self, paths: list[Path] | None = None, loaded: str | None = None, *, stamp=code_stamp,
                 stamped_at: float | None = None, mono=time.monotonic):
        if paths is None or loaded is None or stamped_at is None:
            own_paths, own_stamp, own_at = _process_code()
            paths = own_paths if paths is None else paths
            loaded = own_stamp if loaded is None else loaded
            stamped_at = own_at if stamped_at is None else stamped_at
        self.paths, self.loaded, self._stamp = paths, loaded, stamp
        self._stamped_at, self._mono = stamped_at, mono
        self._lock = threading.Lock()
        self._pid: int | None = None
        self._uptime: float | None = None
        self.stale = False
        self.checks = 0  # how often the files were hashed (tests: none in the steady state)

    def seen(self, answer: "CollectorAnswer | None") -> str:
        with self._lock:
            return self._seen(answer)

    def _seen(self, answer: "CollectorAnswer | None") -> str:
        if self.stale:
            return "stale"
        body = answer.body if answer is not None and answer.state == "ok" and isinstance(answer.body, Mapping) else None
        pid = _identity_num(body.get("pid")) if body is not None else None
        if not isinstance(pid, int) or pid <= 0:
            return "current"  # no identity in this answer: the collector is away, unverified or too old to say
        uptime = _identity_num(body.get("uptime_s"))
        first = self._pid is None
        if first:  # judged only when that collector started after this server's stamp
            restarted = uptime is not None and uptime + CODE_RESTART_SLACK_S < self._mono() - self._stamped_at
        else:
            restarted = pid != self._pid or (uptime is not None and self._uptime is not None
                                             and uptime + CODE_RESTART_SLACK_S < self._uptime)
        self._pid, self._uptime = pid, uptime
        if not restarted:
            return "current"
        self.checks += 1
        try:
            now = self._stamp(self.paths)
        except Exception as error:  # noqa: BLE001 - a broken check must never restart the app (the type only is logged)
            logger.warning("agents code check error %s", type(error).__name__)
            return "current"
        if now != self.loaded:
            self.stale = True
            logger.info("agents: the collector restarted on newer code than this server loaded; asking for a restart")
        return "stale" if self.stale else "current"


# --- the incremental view ---------------------------------------------------------------------------------------------------
@dataclass
class _Usage:
    ts: str
    run_id: str
    kind: str
    model: str
    tokens: tuple  # input, output, cache_read, cache_write
    cost: float | None
    basis: str
    data: dict | None = None  # Antigravity with a context pricer: kept, priced at read time in the run's current context
    images: int = 0  # A8: billed images in this usage event (an image event has zero tokens)


@dataclass
class _State:
    tracker: pj.StatusTracker = field(default_factory=pj.StatusTracker)
    meta: dict = field(default_factory=dict)  # run_id -> {"kind", "project"}
    usage: list = field(default_factory=list)  # [_Usage] within USAGE_KEEP_DAYS
    summary_days: list = field(default_factory=list)  # [(utc day, run_id, kind, model, tokens)] from run.summary events
    reported: list = field(default_factory=list)  # A3d: [_Usage] from usage.reported (the ledger), within USAGE_KEEP_DAYS
    enterprise: set = field(default_factory=set)  # A3d: runs a run.info marked instance "enterprise" (never unmarked)
    seq: int = 0  # highest seq fed
    fed: int = 0  # events fed with seq <= self.seq (the deletion check compares it with the store's count)
    counted: set = field(default_factory=set)  # run ids with fed events (projections.stale_runs)
    skipped: int = 0  # rows that did not have the event shape (counted, never logged)
    started_mono: float = 0.0
    trimmed_mono: float = -1e9
    # Antigravity pricing contexts (A6), kept from the run links as they arrive; see AgentsView._reprice
    ag_parent: dict = field(default_factory=dict)  # run_id -> parent run_id (the first link seen, as A6 does)
    ag_started: dict = field(default_factory=dict)  # run_id -> merged run.started data (non-null values)
    ag_dirty: bool = False  # a link, a run or run.started data changed since the contexts were computed
    ag_ctx: dict = field(default_factory=dict)  # run_id -> (run_class, chain) the run's usage was last priced in
    ag_usage: dict = field(default_factory=dict)  # run_id -> [_Usage] still to price or to re-price
    ag_pending: set = field(default_factory=set)  # run ids with usage not priced yet
    ag_settings: object = None  # the settings the usage was last priced with
    context_runs: int = 0  # how many contexts the last recomputation produced (the 100k numbers)
    launches: dict = field(default_factory=dict)  # B7: launch_id -> its facts from run.launched / launch.* (b7_feed)
    launch_of: dict = field(default_factory=dict)  # B7: run id -> the newest launch id on it
    scores: dict = field(default_factory=dict)  # B8b: run id -> [(ts, eval.score data)], the newest MAX_SCORES_PER_RUN_KEPT
    datasets: dict = field(default_factory=dict)  # B8b: (dataset_id, version) -> {"scores", "holdout", "runs", "last", ...}
    loop_cards: dict = field(default_factory=dict)  # C5b: loop run id -> (card number, status rank, status) of its newest


def _verified(event: Mapping) -> bool:
    """False for an unverified hook claim: `source.claim` present and not "live" (A5's contract for readers)."""
    source = event.get("source")
    if not isinstance(source, Mapping) or "claim" not in source:
        return True
    return source.get("claim") == "live"


def run_inline(step: Callable[[], None]) -> None:
    """A shadow_runner that runs the step in the refreshing caller (after the view lock is let go): deterministic."""
    step()


SHADOW_RUNNER: Callable[[Callable[[], None]], None] | None = None  # None: a daemon thread per step; tests: run_inline


def run_never(_loop: Callable[[], None]) -> None:
    """s4-fix2: a catch_up_runner that drops the loop: a behind view reads one slice per refresh, deterministically."""


CATCH_UP_RUNNER: Callable[[Callable[[], None]], None] | None = None  # None: a daemon thread; tests: run_never


class AgentsView:
    """The store as the API sees it, kept up to date incrementally. Thread-safe. `refresh()` opens a StoreReader, reads the
    new events in short statements within the per-refresh bounds, closes the reader, and returns a summary of the store."""

    def __init__(self, store_path: Path | None, *, pricer: Pricer | None = None, billing_for: BillingFor | None = None,
                 context_pricer: Pricer | None = None, contexts: Callable | None = None,
                 load_settings: Callable | None = None, load_agents_settings: Callable | None = None,
                 assumed: Callable | None = None, clock=None, mono=time.monotonic,
                 local_tz=None, max_events: int = MAX_EVENTS_PER_REFRESH, max_seconds: float = MAX_SECONDS_PER_REFRESH,
                 rebuild_every_s: float = REBUILD_EVERY_S, opener=StoreReader.open,
                 shadow_runner: Callable[[Callable[[], None]], None] | None = None,
                 catch_up_runner: Callable[[Callable[[], None]], None] | None = None):
        self.store_path = store_path
        self.pricer = pricer
        self.billing_for = billing_for
        self.context_pricer = context_pricer if contexts is not None else None
        self.contexts = contexts
        self.load_settings = load_settings
        self._settings = None  # load_settings() of the latest refresh
        self.load_agents_settings = load_agents_settings
        self.assumed = assumed
        self.agent_settings = agents_settings.DEFAULTS  # A3b: the labels and the titles switch of the latest refresh
        # 5.2 CM: the desk file (beside the settings file, next to the store), read once per refresh; `load_desk` (a
        # test, the demo) replaces the reader
        self.load_desk: Callable | None = None
        self.desk_doc: dict = {"paired": False, "recent": [], "open": None}
        self.context_recomputes = 0  # how often the Antigravity contexts were recomputed (tests, the 100k numbers)
        self.pricer_errors = 0  # pricer calls that raised or answered something invalid (health shows it)
        self._labels: dict[str, str] = {}  # kind -> cost label, cached per refresh (billing_for may read a file)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.mono = mono
        self.local_tz = local_tz
        self.max_events, self.max_seconds, self.rebuild_every_s = max_events, max_seconds, rebuild_every_s
        self.opener = opener
        self._lock = threading.RLock()
        self._state = _State(started_mono=mono())
        self._shadow: _State | None = None
        self._shadow_dirty = False  # HC-app: a rewrite came while the shadow was building (another follows the swap)
        self.swaps = 0  # HC-app: shadow swaps so far; the change notices compare it (a swap may keep seq and generation)
        self._store_id: str | None = None
        self._rewrite_gen: int | None = None  # the store's rewrite counter last seen (see _read)
        self._caught_up = True
        self._warm = False  # wi-m: the state served has been read to the store's head once since the last reset
        self._warm_since: float | None = None  # wi-m: when its first read since the last reset ended (WARM_MAX_S)
        self._present = False
        self._last_refresh = -1e9
        self._refresh_done = -1e9  # s4-fix2: when the latest refresh let the lock go (a refresh that waited for it shares it)
        # s4-fix2: how the catch-up loop runs while the view is behind: a daemon thread by default, one at a time per view
        self.catch_up_runner = catch_up_runner or CATCH_UP_RUNNER or self._catch_up_in_background
        self._catch_up_lock = threading.Lock()
        self.catch_ups = 0  # catch-up loops started (tests, the profile tool)
        self.catch_up_give_ups = 0  # fix round L1: loops that hit CATCH_UP_MAX_S still behind (health shows the count)
        self.catch_up_errors = 0  # fix round L3: loops that raised (logged by type: the first, then every 100th)
        self._catch_up_gave_up = -1e9  # when the last loop gave up (mono): no new loop for CATCH_UP_COOLDOWN_S
        self._slice_used = MAX_SECONDS_PER_REFRESH  # fix round L2: the slice the latest read used (its re-pricing share)
        self.rebuilds: dict[str, int] = {}  # reason -> count (tests, health)
        # S4-perf F2: how a shadow rebuild step is run, always after the view lock is let go: on a daemon thread by
        # default (no route or stream poll waits on a rebuild); tests pass `lambda step: step()` to run it in the caller.
        self.shadow_runner = shadow_runner or SHADOW_RUNNER or self._run_in_background
        self._kick_shadow = False  # a rebuild is under way and the main view is caught up: run one more step
        self._step_lock = threading.Lock()  # one step at a time per view
        self.shadow_errors = 0  # steps that raised something other than a store error (logged by type only)
        self.resets = 0  # S4-perf F4: resets so far, and re-pricings of the served state (both part of the usage key)
        self.reprices = 0
        self._usage_cache: dict[str, _UsageCache] = {}  # S4-perf F4: per privacy level, the last answer's windows
        self._failed_in_a_row = 0  # shadow steps that raised in a row (review R2)
        self._step_shadow: _State | None = None  # the shadow the last step picked up (second review)

    # --- reading -------------------------------------------------------------------------------------------------------
    def reset(self, reason: str) -> None:
        with self._lock:
            self.rebuilds[reason] = self.rebuilds.get(reason, 0) + 1
            self.resets += 1
            self._state = _State(started_mono=self.mono())
            self._shadow = None
            self._shadow_dirty = False
            self._warm, self._warm_since = False, None  # wi-m: the replay from seq 0 is as half-read as a cold start

    def cost_label(self, kind: str) -> str:
        """The label for one kind's estimates: from A6's billing setting when there is one, else the per-kind default.
        Cached until the next refresh (billing_for may read a settings file)."""
        with self._lock:
            if kind not in self._labels:
                billing = None
                if self.billing_for is not None:
                    try:
                        billing = (self.billing_for(kind, self._settings) if self.load_settings is not None
                                   else self.billing_for(kind))
                    except Exception:
                        billing = None
                label = BILLING_LABELS.get(billing) if isinstance(billing, str) else None
                self._labels[kind] = label or COST_LABELS.get(kind, "estimate")
            return self._labels[kind]

    def refresh(self, *, force: bool = False) -> dict:
        status = self._refresh(force)
        if (status["partial"] and status["present"] and not self._catch_up_lock.locked()
                and self.mono() - self._catch_up_gave_up >= CATCH_UP_COOLDOWN_S):
            self.catch_up_runner(self._catch_up)  # s4-fix2: read the rest back to back, off the routes' path
        # S4-perf F2: set under the lock by _read; the step runs after the lock is let go. Read and cleared without the
        # lock on purpose: a lost or doubled kick costs one step more or less, and _step_lock keeps steps one at a time.
        if self._kick_shadow:
            self._kick_shadow = False
            self.shadow_runner(self._shadow_step)
        return status

    def _refresh(self, force: bool) -> dict:
        entered = self.mono()
        with self._lock:
            now_mono = self.mono()
            # s4-fix2: a refresh that finished while this one waited for the lock is as fresh as this one would be. If that
            # refresh raised, its finally still stamped _refresh_done, so the waiter answers the status from before it
            # (review N1); the next refresh reads again.
            if not force and (now_mono - self._last_refresh < REFRESH_MIN_S or self._refresh_done > entered):
                return self._status()
            self._last_refresh = now_mono
            try:
                return self._refresh_locked()
            finally:
                self._refresh_done = self.mono()

    def _slice_s(self) -> float:
        """s4-fix2: how long this refresh reads under the lock: one short slice while the view is behind, else the whole
        MAX_SECONDS_PER_REFRESH (a caught-up view reads a few new events)."""
        behind = not self._caught_up or not self._state.seq
        return min(self.max_seconds, CATCH_UP_SLICE_S) if behind else self.max_seconds

    def _refresh_locked(self) -> dict:
        """The refresh itself, under the lock (see refresh)."""
        slice_s = self._slice_s()
        self._labels = {}  # the billing setting is read again (at most once per kind) after each refresh
        if self.load_settings is not None:
            try:
                self._settings = self.load_settings()  # A6's billing.json: once per refresh, never per event
            except Exception:
                self._settings = None
        self.agent_settings = self._load_agent_settings()
        self.desk_doc = self._load_desk()  # 5.2 CM
        reader = None
        try:
            reader = self.opener(self.store_path) if self.store_path is not None else None
        except StoreError:
            reader = None
        if reader is None:  # the collector never ran (or the file is not readable yet): a normal, empty state
            if self._present or self._state.seq:
                self.reset("store_absent")
            self._present, self._store_id, self._caught_up = False, None, True
            self._rewrite_gen = None
            return self._status()
        self._slice_used = slice_s
        if self._warm_since is None:
            self._warm_since = self.mono()  # wi-m: the cap counts from the first read (R-M-5: even one that fails)
        try:
            self._present = True
            self._read(reader, slice_s)
        finally:
            reader.close()
        slice_s = self._slice_used  # fix round L2: a reset in the read replays from seq 0 in the short slice
        if not self._reprice(self._state, self.mono() + slice_s * REPRICE_SHARE):
            self._caught_up = False  # usage left to price: the answer says partial until the next refresh
        if self._warm_since is None:
            self._warm_since = self.mono()  # wi-m: a reset in the read starts the cap again (from its end)
        if self._caught_up:
            self._warm = True  # wi-m: read to the head and priced: the served state is whole from now on
        return self._status()

    def _load_agent_settings(self) -> agents_settings.AgentsSettings:
        """A3b: the collector's settings file, once per refresh. Anything wrong is the defaults: no labels, titles off."""
        if self.load_agents_settings is None:
            return agents_settings.DEFAULTS
        try:
            value = self.load_agents_settings()
        except Exception:
            return agents_settings.DEFAULTS
        return value if isinstance(value, agents_settings.AgentsSettings) else agents_settings.DEFAULTS

    def _load_desk(self) -> dict:
        """5.2 CM: the collector's desk file (paired, the newest log entries, the open request), once per refresh. A
        missing or bad file is "not paired, nothing logged" (desk.load_view never raises)."""
        empty = {"paired": False, "recent": [], "open": None}
        try:
            if self.load_desk is not None:
                value = self.load_desk()
            elif self.store_path is not None:
                value = desk.load_view(Path(self.store_path).parent / desk.DESK_FILE, self.clock())
            else:
                return empty
        except Exception:  # noqa: BLE001 - a test's or the demo's reader: never an error page
            return empty
        return value if isinstance(value, dict) else empty

    def _status(self) -> dict:
        return {"present": self._present, "partial": not self._caught_up, "seq": self._state.seq,
                "rewrite_gen": self._rewrite_gen or 0, "warmup": self.warmup()}

    def warmup(self) -> str:
        """wi-m: "loading" while the served state has not been read to the store's head since the last reset (serve none
        of it), "late" when that has taken WARM_MAX_S since the first read (serve the rows, with a note, never alerts),
        else "ready". An absent store is "ready": there is nothing to wait for. O(1): flags and the clock, no read."""
        if not self._present or self._warm:
            return "ready"
        if self._warm_since is not None and self.mono() - self._warm_since >= WARM_MAX_S:
            return "late"
        return "loading"

    def served_state(self, warmup: str) -> _State:
        """wi-m: the state an answer may show (call under the lock), given the warmup it read in the same lock block (a
        second warmup() call could pass the cap in between and serve rows in an answer that says loading)."""
        return _State() if warmup == "loading" else self._state

    def _catch_up_in_background(self, loop: Callable[[], None]) -> None:
        threading.Thread(target=loop, name="agents-catch-up", daemon=True).start()

    def _catch_up(self) -> None:
        """s4-fix2: a behind view's slices, back to back, until a refresh answers caught up (or the store goes, or
        CATCH_UP_MAX_S passed). The lock is let go between two slices, so a waiting route or poll gets it at once; a
        shadow rebuild step is kicked as by any refresh. One loop at a time per view."""
        if not self._catch_up_lock.acquire(blocking=False):
            return
        try:
            self.catch_ups += 1
            began = self.mono()
            while self.mono() - began < CATCH_UP_MAX_S:
                status = self.refresh(force=True)
                if not status["partial"] or not status["present"]:
                    return
                time.sleep(CATCH_UP_PAUSE_S)
            # fix round L1: still behind after CATCH_UP_MAX_S: no new loop for CATCH_UP_COOLDOWN_S (the polls and routes
            # still read a slice each), so a view that never catches up costs one loop per cool-down, not a loop for ever
            self.catch_up_give_ups += 1
            self._catch_up_gave_up = self.mono()
        except Exception as exc:  # a bug here must not vanish with its thread: the type only (no store content)
            self.catch_up_errors += 1
            if self.catch_up_errors == 1 or self.catch_up_errors % 100 == 0:  # fix round L3: rate-limited
                logger.warning("agents catch-up stopped (%s), %d so far", type(exc).__name__, self.catch_up_errors)
        finally:
            self._catch_up_lock.release()

    def _read(self, reader: StoreReader, slice_s: float | None = None) -> None:
        store_id = reader.meta("store_id")
        if self._store_id is not None and store_id != self._store_id:
            self.reset("store_replaced")
        self._store_id = store_id
        # The store rewrites some rows in place, keeping their seq (A1's fill of a run.started's null fields, A1's
        # reassignment, A5's transcript copy replacing a hook claim) and bumps `meta.rewrite_gen` in the same
        # transaction. `seq > cursor` cannot see those, so a new generation rebuilds. Until A5 is merged a reader
        # without `rewrite_gen()` counts as generation 0 (the timer rebuild still covers it).
        gen = self._rewrite_gen_of(reader)
        rewritten = self._rewrite_gen is not None and gen != self._rewrite_gen and bool(self._state.seq)
        self._rewrite_gen = gen
        state = self._state
        max_seq = reader.max_seq()
        if state.seq and (max_seq < state.seq or self._count_through(reader, state.seq) != state.fed):
            self.reset("deleted")  # a wipe or a prune removed events this view already counted
            state = self._state
        elif rewritten:
            # HC-app: a rewrite only changes rows in place (counts are unchanged, the check above saw to that), so the view
            # keeps serving and advancing what it has while a shadow rebuild from seq 0 picks the change up and is swapped
            # in once caught up. Resetting here instead left every answer without the newest events until the whole store
            # was read again, seconds on a big store, and never while rewrites kept coming (each new session fills its
            # run.started). A shadow already under way may have read the rows before this rewrite, so another starts
            # as soon as it is swapped in. It is not restarted: under steady rewrites it would never finish, and it is
            # never worse than the state it replaces. Fills and reassignments are then at most about two rebuilds late.
            # (`rebuilds["rewritten"]` counts the rebuilds a rewrite started, not the rewrites.)
            if self._shadow is None:
                self._start_shadow("rewritten")
            else:
                self._shadow_dirty = True
        elif self._shadow is None and self.mono() - state.started_mono >= self.rebuild_every_s:
            self.rebuilds["timer"] = self.rebuilds.get("timer", 0) + 1
            self._shadow = _State(started_mono=self.mono())
        if slice_s is not None:  # fix round L2: chosen again after the reset checks above (a replay starts behind)
            slice_s = self._slice_used = self._slice_s()
        start = self.mono()
        deadline = start + (self.max_seconds if slice_s is None else slice_s)
        budget = [self.max_events]
        self._caught_up = self._advance(reader, state, max_seq, deadline, budget)
        if self._state is not state:  # a stale run during the advance: reset, start again next refresh
            self._caught_up = False
            return
        if self._shadow is not None and self._caught_up:
            self._kick_shadow = True  # S4-perf F2: one more rebuild step, run off the lock (refresh -> shadow_runner)

    def _start_shadow(self, reason: str) -> None:
        self.rebuilds[reason] = self.rebuilds.get(reason, 0) + 1
        self._shadow = _State(started_mono=self.mono())

    def _run_in_background(self, step: Callable[[], None]) -> None:
        """The default shadow_runner: the step on its own daemon thread, at most one at a time per view (a kick while one
        runs is dropped: the next refresh kicks again)."""
        if self._step_lock.locked():
            return
        threading.Thread(target=self._logged_step, args=(step,), name="agents-shadow", daemon=True).start()

    def _logged_step(self, step: Callable[[], None]) -> None:
        try:
            step()
            self._failed_in_a_row = 0
        except Exception as exc:  # a bug in a step must not vanish with its thread; the type only (no store content)
            self.shadow_errors += 1
            self._failed_in_a_row += 1
            if self.shadow_errors == 1 or self.shadow_errors % 100 == 0:
                logger.warning("agents shadow rebuild step failed (%s), %d so far", type(exc).__name__,
                               self.shadow_errors)
            if self._failed_in_a_row >= MAX_FAILED_STEPS:  # review R2: give the rebuild up rather than hold it for good
                with self._lock:  # (the next rewrite or the timer starts a fresh one); only the shadow that failed:
                    if self._shadow is self._step_shadow:  # a fresh one started since is kept (second review)
                        self._shadow, self._shadow_dirty = None, False
                self._failed_in_a_row = 0

    def _shadow_step(self) -> None:
        """S4-perf F2: one step of a shadow rebuild, OUTSIDE the view lock. A rebuild step reads 8k-20k events in 0.3-0.5 s
        on a big store; under the lock (HC-app) every route and the stream poll waited behind each of its 7-15 steps. The
        shadow is private until it is swapped in, so it is read and priced on its own reader with no lock held. The lock is
        taken twice, briefly: to pick up the shadow, and at the end to check that it is still the view's shadow (a reset
        drops it: a wipe, a prune, the store replaced or gone), to read the few events the main view read meanwhile (the
        final catch-up, bounded), and to swap it in once it has caught up and its Antigravity usage is priced (HC-app: the
        first answer after a swap never shows costs as unknown). A rewrite the main refresh saw meanwhile set
        `_shadow_dirty`, so another rebuild follows the swap, as before. One step at a time per view (`_step_lock`)."""
        if not self._step_lock.acquire(blocking=False):
            return
        try:
            with self._lock:
                shadow, store_id = self._shadow, self._store_id
            self._step_shadow = shadow  # the shadow this step works on (a give-up drops only this one)
            if shadow is None or self.store_path is None:
                return
            try:
                reader = self.opener(self.store_path)
            except StoreError:
                return
            if reader is None:
                return  # the store went: the next refresh resets
            try:
                if reader.meta("store_id") != store_id:
                    return  # replaced under it: the next refresh resets, which drops this shadow
                shadow_deadline = self.mono() + SHADOW_SHARE * self.max_seconds
                if not (self._advance(reader, shadow, reader.max_seq(), shadow_deadline, [self.max_events])
                        and self._reprice(shadow, shadow_deadline)):
                    return  # more to read or to price: the next step goes on
                with self._lock:
                    state = self._state
                    if self._shadow is not shadow:
                        return  # dropped by a reset while it was read
                    catch_up = self.mono() + CATCH_UP_SHARE * self.max_seconds
                    if shadow.seq < state.seq:  # the final catch-up: what the main view read since (a few events)
                        if not self._advance(reader, shadow, state.seq, catch_up, [CATCH_UP_BATCH]):
                            return
                    if not self._reprice(shadow, catch_up):  # always, under the lock: billing may have changed since
                        return  # the off-lock pricing (second review), even with the shadow level
                    if shadow.seq >= state.seq:
                        self._state, self._shadow = shadow, None  # the rebuilt view is caught up: swap it in
                        self.swaps += 1
                        if self._shadow_dirty:  # a rewrite it may have missed: rebuild once more
                            self._shadow_dirty = False
                            self._start_shadow("rewritten")
            except (sqlite3.Error, OSError, StoreError):
                return  # a busy or locked store: the next step tries again
            finally:
                reader.close()
        finally:
            self._step_lock.release()

    @staticmethod
    def _rewrite_gen_of(reader) -> int:
        method = getattr(reader, "rewrite_gen", None)
        if not callable(method):
            return 0
        try:
            value = method()
        except StoreError:
            return 0
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    @staticmethod
    def _rows(reader: StoreReader, after_seq: int, limit: int) -> list[tuple[int, object]]:
        """Like `StoreReader.events`, but a row whose body is not JSON is passed on as `None` (skipped and counted by
        `_feed`, seq still advances) instead of failing every request (review R2)."""
        rows = reader._conn.execute("SELECT seq, body FROM events WHERE seq > ? ORDER BY seq LIMIT ?",
                                    (after_seq, limit)).fetchall()
        out: list[tuple[int, object]] = []
        for seq, body in rows:
            try:
                out.append((seq, json.loads(body)))
            except (TypeError, ValueError, RecursionError):
                out.append((seq, None))
        return out

    @staticmethod
    def _count_through(reader: StoreReader, seq: int) -> int:
        """The events with seq <= `seq` (the deletion check). S4-perf F1: `COUNT(*) WHERE seq <= ?` walked the rowid
        b-tree, whose pages hold the bodies: the whole file (85-340 ms on a 190 MB store, about once a second). A plain
        COUNT(*) uses the smallest index, and `seq > ?` walks only the new tail. Both counts are in ONE statement, so one
        read snapshot: a commit between two statements would add rows to the second count only and look like a deletion."""
        return reader._conn.execute("SELECT (SELECT COUNT(*) FROM events) - (SELECT COUNT(*) FROM events WHERE seq > ?)",
                                    (seq,)).fetchone()[0]

    def _advance(self, reader: StoreReader, state: _State, max_seq: int, deadline: float, budget: list) -> bool:
        while state.seq < max_seq:
            if budget[0] <= 0 or self.mono() > deadline:
                return False
            rows = self._rows(reader, state.seq, min(BATCH, budget[0]))
            if not rows:
                return True
            # No reset on a run.summary for a counted run here (review R1): a run pruned twice leaves two summaries,
            # and a replay from 0 would reset on the second one forever. A prune deletes events in the same
            # transaction that writes its summary, so the count check at the start of the next refresh
            # (`_count_through`) sees it and rebuilds; a summary read in this batch only double counts until then.
            for seq, event in rows:
                self._feed(state, event)
                state.seq = seq
                state.fed += 1
            budget[0] -= len(rows)
        self._trim(state)
        return True

    def _feed(self, state: _State, event) -> None:
        try:
            run_id, etype, kind = event["run_id"], event["type"], event["agent"]["kind"]
            data, ts = event["data"], event["ts"]
            if not isinstance(run_id, str) or not isinstance(ts, str) or not isinstance(data, dict):
                raise TypeError
            verified = _verified(event)
            # an unverified hook claim (A5) never feeds the board, attention, labels or usage; the one exception is a
            # loop claim (C9 fix), which the tracker takes for its loop link only, never its status
            if verified or pj.is_loop_claim(event):
                state.tracker.feed([event])
        except Exception:  # a row that is not an event (planted, corrupt): skipped and counted, never logged
            state.skipped += 1
            return
        state.counted.add(run_id)
        if not verified:
            return
        if etype in schema.LAUNCH_TYPES:  # B7: the launcher's facts, kept apart (never a board row, usage or a label)
            b7_feed(state, run_id, etype, data, ts)
            return
        if etype == "usage.reported":  # A3d: the ledger's numbers, kept apart: never a run, never added to the estimate
            try:
                tokens = tuple(int(data[k]) for k in TOKEN_KEYS)
                cost = data.get("cost_usd") if data.get("cost_basis") == "reported" else None
                cost = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
            except (KeyError, TypeError, ValueError):
                state.skipped += 1
                return
            state.reported.append(_Usage(ts, run_id, kind, "other", tokens, cost, "reported" if cost is not None
                                         else "unknown"))
            return
        meta = state.meta.setdefault(run_id, {"kind": kind, "project": None, "last": ts, "parent": None, "title": None,
                                              "info_title": None, "auto_title": None})
        if etype == "eval.score":  # B8b: a score (kept per run, and counted per dataset)
            b8b_feed_score(state, run_id, data, ts, event.get("source"))
        if etype == "loop.card":  # C5b: a loop's promotion card (only the launcher's own: the loop wiring emits them)
            c5b_feed_card(state, run_id, data, event.get("source"))
        if etype == "loop.started" and pj.launcher_made(event.get("source")):
            meta["loop"] = True  # wi-o: a loop's run (its link-"loop" sessions are named by its project, _named_project)
        if etype == "run.started" and kind == schema.AGENT_KIND_SCRIPT and _rx(data.get("script_name"), schema.LABEL_RX):
            meta["script_name"] = data["script_name"]  # B8b: a script run's own name (served like a title)
        if kind == schema.AGENT_KIND_SCRIPT and isinstance(event.get("source"), dict) \
                and event["source"].get("kind") == CLIENT_SCRIPT_SOURCE:
            meta["client_script"] = True  # b9b S1: made through /ingest/report (any token holder): never alerts
        if etype == "run.started" and data.get("project_label") and meta["project"] is None:
            meta["project"] = data.get("project_label")
        if etype == "run.started" and meta.get("agent_type") in (None, CUSTOM_AGENT_TYPE):  # hand checks
            found = agent_type_word(data)
            if found is not None:
                meta["agent_type"] = found
        if ts > meta["last"]:  # A3b: the projects list's "last seen"
            meta["last"] = ts
        parent = event.get("parent_run_id")
        if meta["parent"] is None and isinstance(parent, str) and parent != run_id:
            meta["parent"] = parent
        if etype == "run.title":  # A3b: the latest title observation (opt-in only; re-checked when served)
            title = _event_title(event)
            slot = "auto_title" if data.get("title_source") in schema.AUTO_TITLE_SOURCES else "title"  # A8: ai-title
            if title is not None and (meta[slot] is None or (ts, state.fed) >= meta[slot][:2]):
                meta[slot] = (ts, state.fed, title)
        elif etype == "run.info" and (meta["info_title"] is None or (ts, state.fed) >= meta["info_title"][:2]):
            meta["info_title"] = (ts, state.fed, _event_title(event))  # the desktop app's current title, or None
        if etype == "run.info" and data.get("instance") == "enterprise":
            state.enterprise.add(run_id)  # A3d: sticky: a later entry without it, or none at all, never unmarks the run
        in_context = self.context_pricer is not None and kind == AGENT_KIND_ANTIGRAVITY
        if in_context:
            self._link(state, event, run_id, etype, data)
        if etype == "usage":
            try:
                tokens = tuple(int(data[k]) for k in TOKEN_KEYS)
            except (KeyError, TypeError, ValueError):
                state.skipped += 1
                return
            images = data.get("images")
            images = images if type(images) is int and 0 < images <= schema.MAX_IMAGES else 0
            if in_context:  # priced by _reprice, in the run's context as it is when the usage is read
                record = _Usage(ts, run_id, kind, data.get("model") or "other", tokens, None, "unknown", data, images)
                state.usage.append(record)
                state.ag_usage.setdefault(run_id, []).append(record)
                state.ag_pending.add(run_id)
                return
            price, failed = _safe_price(self.pricer, data, ts, kind)
            if failed:
                self.pricer_errors += 1
            state.usage.append(_Usage(ts, run_id, kind, data.get("model") or "other", tokens, price.cost_usd,
                                      price.cost_basis, images=images))
        elif etype == "run.summary":
            for row in data.get("days") or []:
                try:
                    day, *vals = row
                    state.summary_days.append((str(day), run_id, kind, data.get("model") or "other",
                                               tuple(int(v) for v in vals[:4])))
                except (TypeError, ValueError):
                    state.skipped += 1

    def _trim(self, state: _State) -> None:
        """Drop per-request records older than every window (at most once a minute: one pass over a list)."""
        if self.mono() - state.trimmed_mono < 60.0:
            return
        state.trimmed_mono = self.mono()
        cutoff = to_ts(self.clock() - timedelta(days=USAGE_KEEP_DAYS))
        state.usage = [u for u in state.usage if u.ts >= cutoff]
        state.reported = [u for u in state.reported if u.ts >= cutoff]
        state.summary_days = [d for d in state.summary_days if d[0] >= cutoff[:10]]
        if state.ag_usage:
            state.ag_usage = {}
            for u in state.usage:
                if u.data is not None:
                    state.ag_usage.setdefault(u.run_id, []).append(u)

    # --- Antigravity pricing in context (A6) -----------------------------------------------------------------------------
    @staticmethod
    def _link(state: _State, event: Mapping, run_id: str, etype: str, data: Mapping) -> None:
        """Keep what A6's antigravity_contexts reads (the first parent link, the merged run.started data), and mark the
        contexts stale when it changes: a solo run becomes an orchestrator when its first subagent's link arrives."""
        if run_id not in state.ag_started:
            state.ag_started[run_id] = {}
            state.ag_dirty = True
        parent = event.get("parent_run_id")
        if isinstance(parent, str) and parent and run_id not in state.ag_parent:
            state.ag_parent[run_id] = parent
            state.ag_dirty = True
        if etype == "run.started":
            merged = state.ag_started[run_id]
            update = {k: v for k, v in data.items() if v is not None and merged.get(k) != v}
            if update:
                merged.update(update)
                state.ag_dirty = True

    def _context_events(self, state: _State) -> list[dict]:
        """One synthetic run.started per Antigravity run, carrying its link and merged data: what antigravity_contexts needs
        of the events, without keeping the events (bounded by the number of runs, not of events)."""
        return [{"type": "run.started", "agent": {"kind": AGENT_KIND_ANTIGRAVITY}, "run_id": run,
                 "parent_run_id": state.ag_parent.get(run), "data": dict(data)}
                for run, data in state.ag_started.items()]

    def _reprice(self, state: _State, deadline: float = float("inf")) -> bool:
        """Price Antigravity usage at read time, in each run's CURRENT context. The contexts are recomputed only when a link,
        a run or run.started data changed; then only the runs whose (run_class, chain) changed are re-priced (all of
        them when the billing settings changed), plus usage that was never priced. So a solo run that turns
        orchestrator when its first subagent appears re-prices all its earlier usage, and totals are never built from a
        stale context. Bounded: runs are priced until `deadline` (at least one run per call); the rest stay pending for the
        next refresh, and False is returned (the view is partial meanwhile)."""
        if self.context_pricer is None:
            return True
        settings_changed = state.ag_settings != self._settings
        runs = set(state.ag_pending)
        if state.ag_dirty or settings_changed:
            try:
                contexts = self.contexts(self._context_events(state))
            except Exception:  # a broken seam prices nothing in context, and shows in health
                self.pricer_errors += 1
                contexts = {}
            self.context_recomputes += 1
            state.context_runs = len(contexts)
            for run in state.ag_usage:
                if settings_changed or contexts.get(run) != state.ag_ctx.get(run):
                    runs.add(run)
            state.ag_ctx = contexts if isinstance(contexts, dict) else {}
            state.ag_dirty = False
            state.ag_settings = self._settings
        left = sorted(runs)
        done = 0
        for run in left:
            if done and self.mono() > deadline:
                break
            done += 1
            run_class, chain = self._context_of(state.ag_ctx.get(run))
            for u in state.ag_usage.get(run, ()):
                price, failed = _safe_price(self.context_pricer, u.data, u.ts, u.kind, run_class=run_class,
                                            chain=chain, settings=self._settings)
                if failed:
                    self.pricer_errors += 1
                u.cost, u.basis = price.cost_usd, price.cost_basis
        state.ag_pending = set(left[done:])
        if done and state is self._state:  # S4-perf F4: served costs changed with seq unmoved (the usage cache's key)
            self.reprices += 1
        return not state.ag_pending

    @staticmethod
    def _context_of(context) -> tuple[str | None, tuple]:
        if isinstance(context, tuple) and len(context) == 2 and isinstance(context[1], tuple):
            return (context[0] if isinstance(context[0], str) else None), context[1]
        return None, ()

    # --- views ---------------------------------------------------------------------------------------------------------
    def snapshot(self, now: datetime | None = None) -> dict:
        with self._lock:
            return self._state.tracker.snapshot(now or self.clock(), relevant_only=True)

    def state(self) -> _State:
        return self._state

    def full_rows(self, now: datetime | None = None) -> dict:
        """The full snapshot (tests: incremental == rebuild)."""
        with self._lock:
            return self._state.tracker.snapshot(now or self.clock())


# --- masking and the safe shape of every string an answer carries --------------------------------------------------------------
def privacy_level(value) -> str:
    return value if value in PRIVACY_LEVELS else DEFAULT_PRIVACY


def _rx(value, pattern):
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _enum(value, allowed, default=None):
    return value if isinstance(value, str) and value in allowed else default


def _project_text(label, settings: agents_settings.AgentsSettings | None = None) -> str | None:
    """A stored project label as the UI shows it: a user label as written ("l:" + its constrained text); a salted hash as
    the user's name for it (A3b: the settings file's label, applied at read time, so a rename never rewrites the store),
    else "#" + its first 6 hex digits. Anything else (planted, malformed) is no label."""
    label = _rx(label, schema.HASH_RX)
    if label is None:
        return None
    if label.startswith("l:"):
        return label[2:]
    name = pj.clean_label_of(settings, label)
    if name is not None:
        return name
    return "#" + label[2:8]


def _clean_label_of(settings: agents_settings.AgentsSettings, project_hash) -> str | None:
    """The user's label for a project hash, only if it passes the label rule (a planted settings value never is served)."""
    return pj.clean_label_of(settings, project_hash)


def _event_title(event: Mapping) -> str | None:
    """A3b: an event's title, only if the event says it carries one (content_level names `title`) and it has the shape the
    adapters write (projects.clean_title is idempotent on it). A planted row with free text fails one or the other."""
    level = event.get("content_level")
    data = event.get("data")
    if not isinstance(level, str) or not level.startswith("opt-in:") or not isinstance(data, Mapping):
        return None
    if "title" not in level[len("opt-in:"):].split(","):
        return None
    title = data.get("title")
    if not isinstance(title, str) or proj.clean_title(title)[0] != title:
        return None
    return title


def _launch_project(state: _State, run_id: str) -> str | None:
    """(display fix round) the project of the launch that owns this run or its nearest owned parent: run.launched's
    `project`, the launch repo's salted hash. None for a run no launch owns, or a launch stored before the field."""
    node = run_id
    for _ in range(MAX_INHERIT):
        item = state.launches.get(state.launch_of.get(node))
        if item is not None:
            project = item["data"].get("project")
            if agents_settings.valid_project_hash(project):
                return project
        meta = state.meta.get(node)
        node = meta.get("parent") if meta is not None else None
        if node is None:
            return None
    return None


def _project_of(state: _State, run_id: str) -> str | None:
    """A3b: the run's own project label, else its nearest parent's (an Antigravity subagent the DB row did not name).
    (display fix round) A launched run, its resume and their subagents: the launch repo's project first (the worktree
    under %LOCALAPPDATA% is no project of the user's, and a forked transcript may name none)."""
    launched = _launch_project(state, run_id) if state.launch_of else None
    if launched is not None:
        return launched
    node = run_id
    for _ in range(MAX_INHERIT):
        meta = state.meta.get(node)
        if meta is None:
            return None
        if meta.get("project"):
            return meta["project"]
        node = meta.get("parent")
        if node is None:
            return None
    return None


def _title_of(meta: Mapping) -> str | None:
    """A3b: the desktop app's current title (its latest run.info) wins; else the latest run.title the user set
    (custom-title, agent-name, Antigravity's DB); A8: else the latest automatic one (Claude's ai-title)."""
    info = meta.get("info_title")
    if info is not None and info[2] is not None:
        return info[2]
    title = meta.get("title") or meta.get("auto_title")
    return title[2] if title is not None else None


def _loop_run(state: _State, run_id: str) -> bool:
    """wi-o: a loop's own run (a script run that started a loop), as status_route.row_kind calls a row "loop"."""
    meta = state.meta.get(run_id)
    return meta is not None and meta.get("kind") == schema.AGENT_KIND_SCRIPT and meta.get("loop") is True


def _named_project(state: _State, run_id: str, settings, row: "pj.RunStatus | None") -> str | None:
    """wi-o: the project a run is named by (pj.named_project, the status list's rule too): a loop's link-"loop" session
    takes its loop's project, unless the user renamed its own. `row`: the run's row as the answer has it (its resolved
    family edge); without one (an alert), the tracker's first edge for the run."""
    if row is None:
        held = state.tracker._runs.get(run_id)
        link, parent = (held.first_link, held.first_parent) if held is not None else (None, None)
    else:
        link, parent = row.link, row.parent_run_id
    path = row.grader_path if row is not None else ()  # 5.2 D8x: a grader's subagent (no row, an alert: its own project, see the D8x report)
    return pj.named_project(run_id, link, parent, lambda r: _project_of(state, r), lambda r: _loop_run(state, r),
                            lambda label: pj.user_renamed(label, settings), path)


def _names(view: "AgentsView", state: _State, run_id: str, level: str, row: "pj.RunStatus | None" = None) -> dict:
    """A3b: how a run is named in an answer. `project` is the user's label, else "#" + 6 hex; `project_hash` (needed to
    rename it) and `title` (the opt-in) are served at privacy off only; semi masks names, full masks everything but counts.
    A title is served only while the titles opt-in is on, whatever the store holds. wi-o: a loop's link-"loop" session
    is named by its loop's project (_named_project), masked as the loop's own row is; its title stays its own."""
    settings = view.agent_settings
    label = _named_project(state, run_id, settings, row)
    text = _project_text(label, settings)
    hidden = mask_names(level)
    meta = state.meta.get(run_id, {})
    title = _title_of(meta) if settings.titles and not hidden else None
    if title is None and settings.titles and not hidden and _rx(meta.get("script_name"), schema.LABEL_RX):  # B8b: a
        title = meta["script_name"]  # script's own name, like a title: the titles opt-in, privacy off only
    project_hash = label if isinstance(label, str) and agents_settings.valid_project_hash(label) else None
    return {"project": None if hidden else text, "project_masked": hidden and text is not None,
            "project_hash": None if hidden else project_hash, "title": title}


# --- Stage 4 hand checks: a subagent's agent type, for its name when there is no title -----------------------------------
CUSTOM_AGENT_TYPE = "custom"  # a user-defined agent type (stored only as its salted hash): this neutral word, never the hash


def agent_type_word(data: Mapping) -> str | None:
    """The agent type a run.started names, as a word that is safe to show: an Antigravity subagent's type (a closed enum),
    a built-in Claude Code agent type by name, any other type (a salted hash, "other") as CUSTOM_AGENT_TYPE; else None."""
    sub = data.get("subagent_type")
    if isinstance(sub, str) and sub in schema.SUBAGENT_TYPES and sub != schema.OTHER:
        return sub
    kind = data.get("agent_type")
    if isinstance(kind, str) and kind in schema.BUILTIN_AGENT_TYPES:
        return kind
    return CUSTOM_AGENT_TYPE if isinstance(kind, str) and kind else None


def _agent_type(state: _State, run_id: str, level: str) -> dict:
    """The served `agent_type` (the frontend names a subagent by it when it has no title): masked at full, like the model."""
    found = state.meta.get(run_id, {}).get("agent_type")
    ok = isinstance(found, str) and (found == CUSTOM_AGENT_TYPE or found in schema.BUILTIN_AGENT_TYPES
                                     or found in schema.SUBAGENT_TYPES)
    return {"agent_type": found if ok and not mask_full(level) else None}


def _run_class(view: "AgentsView", state: _State, run_id: str, kind: str, model, level: str) -> dict:
    """A3b: an Antigravity run's class and assumed model (A6's contexts and assumed_model), for its model line, as fields
    (the UI words them). Only when the source reported no model; masked at full."""
    empty = {"run_class": None, "assumed_model": None, "assumed_basis": None}
    if kind != AGENT_KIND_ANTIGRAVITY or mask_full(level) or (model and model != schema.OTHER):
        return empty
    run_class, chain = AgentsView._context_of(state.ag_ctx.get(run_id))
    if run_class not in RUN_CLASSES:
        return empty
    assumed, basis = None, None
    if view.assumed is not None:
        try:
            assumed, basis = view.assumed(run_class, chain, view._settings)
        except Exception:
            assumed, basis = None, None
    assumed = _model(assumed)
    return {"run_class": run_class, "assumed_model": assumed,
            "assumed_basis": _enum(basis, ASSUMED_BASES) if assumed else None}


def _model(value) -> str | None:
    return _rx(value, schema.MODEL_RX)


def mask_names(level: str) -> bool:
    return level != "off"


def mask_full(level: str) -> bool:
    return level == "full"


def _ts_or_none(value) -> str | None:
    return value if isinstance(value, str) and len(value) == 24 and value.endswith("Z") and value[4] == "-" else None


# --- the projections the routes serve ---------------------------------------------------------------------------------------
def _local_bounds(now: datetime, local_tz) -> dict[str, str]:
    local = now.astimezone(local_tz) if local_tz is not None else now.astimezone()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return {"today": to_ts(midnight), "week": to_ts(midnight - timedelta(days=6)),
            "five_hours": to_ts(now - timedelta(hours=5))}


def view_kind(state: _State, run_id: str, kind) -> str:
    """A3d: the agent kind a run is SERVED as. A claude-code run that an enterprise index entry marked (run.info instance
    "enterprise"), or whose parent chain reaches one (its subagents, its side sessions), is the enterprise install's:
    "claude-code-3p" for the label, the cost label and the usage split. Its stored kind and run id stay claude-code (the
    transcript lives in the shared ~/.claude), so its jump link stays (the desktop app opens it: user-tested 2026-11-17)."""
    kind = _enum(kind, schema.AGENT_KINDS, "other")
    if kind != "claude-code" or not state.enterprise:
        return kind
    node, hops = run_id, 0
    while isinstance(node, str) and hops < 16:  # bounded: a parent cycle in planted data cannot loop
        if node in state.enterprise:
            return schema.AGENT_KIND_3P
        node, hops = state.meta.get(node, {}).get("parent"), hops + 1
    return kind


def _tokens_today(state: _State, since: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for u in state.usage:
        if u.ts >= since:
            out[u.run_id] = out.get(u.run_id, 0) + sum(u.tokens)
    return out


def live(view: AgentsView, level: str, now: datetime | None = None) -> dict:
    level = privacy_level(level)
    now = now or view.clock()
    status = view.refresh()
    with view._lock:
        warmup = view.warmup()  # wi-m: judged with the state it serves (a reset may have come since the refresh)
        state = view.served_state(warmup)
        every = state.tracker.snapshot(now, relevant_only=True)
        every = user_marks(view, every)  # 5.3 E2b items 5, 7: Mark finished and Seen on a failure, before any judgement
        activity = state.tracker._meaningful_activity()  # HR: meaningful activity, the whole family (R1, M1)
        marks = hidden_runs.hidden_marks(every, view.agent_settings.hidden_runs, activity)  # HR: off the board while quiet
        hidden = hidden_runs.hidden_ids(every, marks, activity)
        rows = hidden_runs.visible(every, hidden)
        board = pj.live_board(rows)
        older_rows = pj.older_idle(rows)
        today = _tokens_today(state, _local_bounds(now, view.local_tz)["today"])

        memo: dict = {}
        kids = family.children_of(rows)  # 5.2 FE: the family edges the summaries walk, once per answer

        def fields(row, stale: bool) -> dict:  # B6b: a row's fields, built once per answer (the rows and the tree)
            key = (id(row), stale)
            if key not in memo:
                memo[key] = _run_fields(view, state, row, today, now, level, stale=stale,
                                        family_of=lambda r: family.family_of(r.run_id, rows, kids, state.tracker, now)
                                        if rows.get(r.run_id) is r else None)
            return memo[key]

        def node(n: dict) -> dict:  # B6b: the row's fields are shared with the tree's nodes (_run_fields)
            return {**fields(rows[n["run_id"]], n.get("stale") is True), "children": [node(c) for c in n["children"]]}

        groups = [{"root_run_id": _rx(g["root_run_id"], schema.UUID_RX) or "other", "runs": [node(n) for n in g["runs"]]}
                  for g in board]
        older = [node({"run_id": r.run_id, "stale": True, "children": []}) for r in older_rows[:MAX_OLDER]]
        finished_rows = pj.finished_runs(rows)  # 5.2 SY: the done sessions off the board (the page's Finished fold)
        finished = [node({"run_id": r.run_id, "stale": False, "children": []}) for r in finished_rows[:MAX_OLDER]]
        tree = b6b_tree(view, state, rows, board, older_rows[:MAX_OLDER], today, now, level,  # B6b (Draft 2 M5)
                        fields=fields, hidden=hidden)
        # HR: the hidden runs themselves (not the runs under them), newest hide first, named like the board's rows
        hidden_list = [{**fields(every[r], every[r].stale), "children": [], "hidden_at": _ts_or_none(at)}
                       for r, at in marks[:hidden_runs.MAX_LISTED]]
        counts = pj.board_counts(board, rows)  # A3b: a stale parent is shown, not counted (wi-n: shared with C3's counts)
    counts["older_idle"] = len(older_rows)
    return {"store": "ok" if status["present"] else "absent", "partial": status["partial"] or warmup != "ready",
            "privacy": level, "generated_at": to_ts(now), "counts": counts, "groups": groups, "older": older,
            "stale_after_s": pj.STALE_IDLE_S, "tree": tree, "warmup": warmup,  # wi-m
            "finished": finished, "finished_total": len(finished_rows),  # 5.2 SY (at most MAX_OLDER; total exact)
            "hidden": hidden_list, "hidden_total": len(marks)}  # HR: the Hidden list (at most MAX_LISTED; total exact)


def user_marks(view: AgentsView, rows: dict) -> dict:
    """5.3 E2b items 5 and 7: the user's Mark finished and Seen marks applied to the rows (projections.apply_marks, the
    one rule the collector's status answer applies too)."""
    settings = view.agent_settings
    return pj.apply_marks(rows, settings.finished_runs, settings.seen_map())


CLIENT_SCRIPT_SOURCE = "script.client"  # (script_report.SOURCE_KIND; not imported: api reads no ingest module)
MAX_ATTENTION_ITEMS = 500  # b9b S1: like the alerts' bound; waiting runs first, then the newest failures


def _attention_rows(state: _State, rows: Mapping) -> dict:
    """b9b S1 (planner code review): the rows attention and alerts are derived from. Script runs made through
    /ingest/report (a loop and its iterations; any ingest-token holder can make them) never raise "failed" or a toast:
    a failing iteration is a loop's normal work, and its progress is stage 5's loop view. They never wait for approval
    or input either, so they are left out whole. The dashboard's own stage-end checks (source launcher) still alert."""
    # C5b (item 11): a loop's own Claude sessions (link "loop") and their subagents are the loop's work: left out too
    # (wi-n: the rule is projections.attention_rows, shared with the status route)
    return pj.attention_rows(rows, lambda r: state.meta.get(r, {}).get("client_script"))


def _cap_attention(found: list, reason_of, ts_of, limit: int | None = None) -> list:
    """b9b S1: at most `limit` (MAX_ATTENTION_ITEMS by default, read at the call), oldest first: every waiting item before
    any failure, and the NEWEST of each (a flood of failures never hides an approval, nor an old item the one that just
    came). wi-n: the cut is projections.cap_attention, shared with the status route."""
    return pj.cap_attention(found, reason_of, ts_of, MAX_ATTENTION_ITEMS if limit is None else limit)


PRIORITY_ALERT_KINDS = frozenset({"approval", "input", "cost"})  # b9b V2: never pushed out of the answer by a flood


def attention(view: AgentsView, level: str, now: datetime | None = None) -> dict:
    level = privacy_level(level)
    now = now or view.clock()
    status = view.refresh()
    with view._lock:
        warmup = view.warmup()  # wi-m: judged with the state it serves (a reset may have come since the refresh)
        state = view.served_state(warmup)
        every = state.tracker.snapshot(now, relevant_only=True)
        every = user_marks(view, every)  # 5.3 E2b items 5, 7: Mark finished and Seen on a failure, before any judgement
        # HR: a hidden run (and every run under it) is off the count, the badge, the toasts, Your turn and the stuck list
        # (judged on the same rows as the board's, so both answers agree)
        hidden = hidden_runs.hidden_ids(every, view.agent_settings.hidden_runs, state.tracker._meaningful_activity())
        rows = _attention_rows(state, hidden_runs.visible(every, hidden))
        items = []
        found = _cap_attention(pj.needs_attention(rows, now), lambda i: i["reason"], lambda i: (i["since"], i["run_id"]))
        for item in found:  # never filtered by the stale rule (A3b)
            meta = state.meta.get(item["run_id"], {})
            stored = _enum(meta.get("kind"), schema.AGENT_KINDS, "other")
            kind = view_kind(state, item["run_id"], stored)
            model = None if mask_full(level) else _model(rows[item["run_id"]].model)
            items.append({
                "run_id": _rx(item["run_id"], schema.UUID_RX) or "other",
                "group_key": _rx(item["group_key"], schema.UUID_RX) or "other",
                "reason": _enum(item["reason"], ("waiting_approval", "waiting_input", "failed"), "failed"),
                "waiting_for": _enum(item["waiting_for"], schema.WAITING_FOR),
                "since": _ts_or_none(item["since"]),
                "seconds": round(item["seconds"], 1),
                "kind": kind,
                "model": model,
                **_names(view, state, item["run_id"], level, rows[item["run_id"]]),
                **_run_class(view, state, item["run_id"], kind, model, level),
                "desktop_id": None if mask_full(level) or stored not in JUMP_KINDS else _rx(item["desktop_id"],
                                                                                           schema.DESKTOP_ID_RX),
                "transitions": [[_ts_or_none(ts), _enum(st, schema.STATUS, "unknown"), _enum(w, schema.WAITING_FOR)]
                                for ts, st, w in item["transitions"]],
            })
        open_now = _cap_attention(alerts.open_alerts(rows, now), lambda a: "failed" if a.kind == "failed" else "waiting",
                                  lambda a: (a.raised_at, a.run_id))  # b9b S1: waiting kinds first, then the newest
        served_alerts = [alert_view(view, state, a, level) for a in open_now]
        turns, stuck_items, b4_alerts = b4_attention(view, state, rows, now, level)  # B4
        waiting_cards = cards_waiting(state)  # C5b
        # 5.2 SN: a snoozed row is off the lists, the count, the alerts (so the toasts, the chime and the taskbar dot)
        # until its time is up or it rises again; it is listed apart, with its wake time
        items, turns, stuck_items, served_alerts, b4_alerts, snoozed, woke = quiet_split(
            view, state, rows, now, level, items, turns, stuck_items, served_alerts, b4_alerts)
        b4_alerts = b4_alerts + b7_cost_alerts(view, state, now, level)  # B7: a launched run's cost rate
    # B4 defaults (user, 2026-11-18): `count` (the sidebar badge, the card header) is what needs the user plus what may be
    # stuck; a finished "your turn" row is listed and alerted but not counted (about 500 of them in 3.6 days: review R9)
    # b9b second review V2: the final cut keeps S1's priority: approvals, input and the cost alert first, then the newest
    # of the rest (a flood of "your turn", stuck or forged idle hooks never pushes out an approval)
    by_time = lambda a: (a["raised_at"] or "", a["run_id"])  # noqa: E731
    served_alerts = _cap_attention(sorted(served_alerts + b4_alerts, key=by_time),  # (sorted first: the cut keeps the
                                   lambda a: "waiting" if a["kind"] in PRIORITY_ALERT_KINDS else "failed",  # newest)
                                   by_time, limit=alerts.MAX_ALERTS)
    if warmup != "ready":
        # wi-m: no alert from a view that has not read the store to its head: a wait read before its answer would be
        # a toast for something already answered. The first ready answer carries the waits still open (the frontend's
        # scheduler then applies its own rules: ids already handled, the start-up summary, the cool-down).
        served_alerts = []
    if warmup == "late":
        # wi-m (second review R-M-1): past the cap the board's rows are served, but what needs the user is not: a wait
        # read before its answer would be a false Needs you and a badge that jumps, the very bug. Count 0 is "no
        # number" everywhere (the badge and the card header show nothing; the page's count and Overnight read `warmup`).
        items, turns, stuck_items, waiting_cards = [], [], [], 0
        snoozed, woke = [], []  # 5.2 SN: nothing that needs the user is served while late, the snoozed rows neither
    return {"store": "ok" if status["present"] else "absent", "partial": status["partial"] or warmup != "ready",
            "privacy": level, "generated_at": to_ts(now), "count": len(items) + len(stuck_items) + waiting_cards,
            "items": items, "your_turn": turns, "stuck": stuck_items, "alerts": served_alerts,
            "cards_waiting": waiting_cards,  # C5b: loops with a promotion card waiting (in the count, never an item)
            "snoozed": snoozed,  # 5.2 SN: the snoozed rows in force, soonest wake first (names as the lists mask them)
            "woke": woke,  # 5.2 SN: run ids woken by time and back on a list (the app's wake chime)
            # 5.2 FO: focus mode, served as "hold" (test_focus_seen: no served key says "focus", the window-focus guard)
            "hold": quiet.served_focus(view.agent_settings.quiet, now),  # {"since", "until"} or None
            "hold_all": view.agent_settings.quiet.hold_all is True,  # 5.2 FO: "hold everything"
            "desk": desk_served(view.desk_doc, now),  # 5.2 CM: pairing, the newest commands, the open request
            "warmup": warmup}  # wi-m  (fix round L7: the newest, oldest first; b9b V2: after the priority ones)


def desk_served(doc, now: datetime) -> dict:
    """5.2 CM: the attention answer's `desk`: {"paired", "recent": at most desk.LOG_SERVED entries, newest first (fixed
    words, numbers and command ids only: never a label or a run id), "open": {"id", "run_id", "until"} while the desk's
    open request lasts, else null, "reply": 5.2 RP's {"id", "until"} while a desk reply waits for the user, else null
    (never its words: the app asks for them through the signed settings route)}. Every field is checked again here (the
    file is the collector's, read at refresh)."""
    from . import desk_reply
    doc = doc if isinstance(doc, dict) else {}
    recent = doc.get("recent") if isinstance(doc.get("recent"), list) else []
    return {"paired": doc.get("paired") is True,
            "recent": [e for e in (desk.valid_entry(x) for x in recent[:desk.LOG_SERVED]) if e is not None],
            "open": desk.valid_open(doc.get("open"), now), "reply": desk_reply.valid_marker(doc.get("reply"), now)}


MAX_SNOOZED_LISTED = quiet.MAX_SNOOZES  # 5.2 SN: every snooze in force can be listed (and woken)


def quiet_split(view: AgentsView, state: _State, rows: Mapping, now: datetime, level: str, items: list, turns: list,
                stuck_items: list, served_alerts: list, b4_alerts: list) -> tuple:
    """5.2 SN: the attention lists without the snoozed rows in force, and those rows apart. A row's anchor is the newest
    source time of what puts it on its list now (its alert's raised_at, its wait's start, its turn's end, its streak's
    start): a snooze is in force while its time is not up and that anchor is at or before its mark (quiet.snoozed_now),
    so a new approval, turn end or failure wakes the row at once. The cost alert is never snoozed (it is about money,
    not a row). Returns (items, turns, stuck, alerts, b4 alerts, snoozed, woke): each snoozed row is named like the
    lists' rows (_b4_fields: masked per privacy) with its level ("needs" | "turn"), its mark and its wake time; `woke`
    lists the run ids woken by time and back on a list (quiet.woken_now: the app chimes once when a row moves there
    from its snoozed list)."""
    state_quiet = view.agent_settings.quiet
    if not state_quiet.snoozes:
        return items, turns, stuck_items, served_alerts, b4_alerts, [], []
    # 5.3 E2b item 6: the rule is quiet.split, shared with the status answer (status_route.judge)
    entries = [*((i["run_id"], i["since"], "needs") for i in items), *((s["run_id"], s["since"], "needs") for s in stuck_items),
               *((t["run_id"], t["ended_at"], "turn") for t in turns),
               *((a["run_id"], a["raised_at"], None) for a in (*served_alerts, *b4_alerts))]
    held, woke, levels = quiet.split(state_quiet, entries, now)
    woke = woke[:MAX_SNOOZED_LISTED]
    if not held:
        return items, turns, stuck_items, served_alerts, b4_alerts, [], woke
    snoozed = [{**_b4_fields(view, state, rows, run_id, level), "level": levels[run_id], "snoozed_at": at,
                "until": until}
               for run_id, (at, until) in sorted(held.items(), key=lambda kv: (kv[1][1], kv[0]))
               if run_id in levels and run_id in rows][:MAX_SNOOZED_LISTED]
    keep = lambda entry: entry["run_id"] not in held  # noqa: E731
    return ([i for i in items if keep(i)], [t for t in turns if keep(t)], [s for s in stuck_items if keep(s)],
            [a for a in served_alerts if keep(a)], [a for a in b4_alerts if keep(a)], snoozed, woke)


LOOP_CARD_RANK = pj.LOOP_CARD_RANK  # wi-n: the card rules moved to projections (shared with the status route's count)


def c5b_feed_card(state: _State, run_id: str, data: Mapping, source) -> None:
    """C5b: keep each loop's newest card state: the highest card number, and for one card its closing over its pending."""
    pj.feed_loop_card(state.loop_cards, run_id, data, source)


def cards_waiting(state: _State) -> int:
    """C5b: how many loops have a promotion card waiting for the user (their newest card is still pending)."""
    return pj.cards_waiting(state.loop_cards)


def alert_view(view: AgentsView, state: _State, alert: alerts.Alert, level: str) -> dict:
    """A4: one open alert as served. Fixed fields only: ids, an enum kind, a source ts, and the project exactly as the
    attention item names it (the label at privacy off, nothing at semi and full). `actions` is empty in stage 3; stage 4a
    adds approve / deny entries here, on the same object (docs/briefs/s3-a4-report.md). A project label that redaction
    would touch (a key-shaped user label planted past the collector) is no project here: a toast is shown on the lock
    screen, so it gets this second line of defence on top of the label rule."""
    project = _names(view, state, alert.run_id, level)["project"]
    if project is not None and redact.contains_secret(project):
        project = None
    return {"alert_id": _rx(alert.alert_id, schema.UUID_RX) or "other",
            "run_id": _rx(alert.run_id, schema.UUID_RX) or "other",
            "kind": _enum(alert.kind, alerts.KIND_ORDER, "failed"),
            "raised_at": _ts_or_none(alert.raised_at),
            "project": project,
            "actions": []}


# --- B4: "your turn" and stuck runs on the attention answer (core/agents/your_turn.py, stuck.py) -------------------------------
from . import stuck as stuck_mod, your_turn as your_turn_mod  # noqa: E402  (B4: kept in this block)
STUCK_RULES = stuck_mod.RULES
B4_ACTIONS = ("mark-seen", "open-session")  # data only: rendering and wiring "open-session" is B5's (the brief's Integration)


def _b4_fields(view: AgentsView, state: _State, rows: dict, run_id: str, level: str) -> dict:
    """The fields a "your turn" or stuck row names its run by: the same rules (and masking) as an attention item."""
    meta = state.meta.get(run_id, {})
    stored = _enum(meta.get("kind"), schema.AGENT_KINDS, "other")
    kind = view_kind(state, run_id, stored)
    row = rows[run_id]
    model = None if mask_full(level) else _model(row.model)
    return {"run_id": _rx(run_id, schema.UUID_RX) or "other", "group_key": _rx(row.root_run_id, schema.UUID_RX) or "other",
            "kind": kind, "model": model, **_names(view, state, run_id, level, row),
            **_run_class(view, state, run_id, kind, model, level),
            "desktop_id": None if mask_full(level) or stored not in JUMP_KINDS else _rx(row.desktop_id,
                                                                                       schema.DESKTOP_ID_RX)}


def _b4_actions(fields: dict, seen_at: str | None) -> list[dict]:
    """`mark-seen` (a "your turn" row: the end it marks) and `open-session` (when the row has a desktop id)."""
    out = []
    if seen_at is not None and fields["run_id"] != "other":
        out.append({"id": "mark-seen", "run_id": fields["run_id"], "turn_ended_at": seen_at})
    if fields["desktop_id"] is not None:
        out.append({"id": "open-session", "desktop_id": fields["desktop_id"]})
    return out


def _b4_alert(view: AgentsView, state: _State, alert: alerts.Alert, actions: list, level: str) -> dict:
    served = alert_view(view, state, alert, level)
    served["actions"] = actions
    return served


def b4_attention(view: AgentsView, state: _State, rows: dict, now: datetime, level: str) -> tuple[list, list, list]:
    """(your_turn rows newest first, stuck rows longest first, their alerts). A run is in one list only: needs you
    (approval, input) first, then stuck, then finished. Runs on the attention list never reach either (their statuses
    are excluded by both projections)."""
    kinds = {run_id: meta.get("kind") for run_id, meta in state.meta.items()}
    # wi-n: the stuck runs (never a script run) and Your turn (never a stuck run), the rule shared with the status route
    stuck_found, turns_found = your_turn_mod.needs_you_lists(rows, now, kinds, view.agent_settings.seen_map(),
                                                             view.agent_settings.side_sessions is True)
    turns, stuck_items, served = [], [], []
    for item in turns_found:
        fields = _b4_fields(view, state, rows, item.run_id, level)
        ended = _ts_or_none(item.ended_at)
        actions = _b4_actions(fields, ended)
        turns.append({**fields, "ended_at": ended,
                      "seconds": round(max(0.0, now.timestamp() - pj._parse_ts(item.ended_at)), 1),
                      "approximate": item.approximate, "actions": actions,
                      **your_turn_mod.served_work(item.work_ended_at, item.work_label)})  # 5.2 BW
        served.append(_b4_alert(view, state, alerts.finished_alert(item.run_id, item.ended_at), actions, level))
    for item in stuck_found:
        fields = _b4_fields(view, state, rows, item.run_id, level)
        actions = _b4_actions(fields, None)
        tool = item.tool if item.tool in schema.BUILTIN_TOOLS and not mask_full(level) else None
        stuck_items.append({**fields, "rule": _enum(item.rule, STUCK_RULES, "no_activity"),
                            "since": _ts_or_none(item.since),
                            "seconds": round(max(0.0, now.timestamp() - pj._parse_ts(item.since)), 1),
                            "count": max(0, min(int(item.count), 10 ** 9)), "tool": tool, "actions": actions})
        served.append(_b4_alert(view, state, alerts.stuck_alert(item.run_id, item.rule, item.since), actions,
                                level))
    return turns, stuck_items, served


PROJECT_KINDS =("claude-code", "claude-code-3p", "antigravity", "codex",
                 "dashboard-sdk")  # A3c: the kinds a projects row may list, in order (A3d: the enterprise install)


def _suggestions_of(raw, wanted) -> dict[str, str]:
    """A3c: the collector's suggestions as served: a project hash in `wanted` -> text that passes the label rule unchanged,
    at most MAX_PROJECTS of them. Anything else (an older collector, a planted answer) is dropped, never shown."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for key, text in raw.items():
        if len(out) >= MAX_PROJECTS:
            break
        if key in wanted and agents_settings.valid_project_hash(key) and isinstance(text, str) and agents_settings.clean_label(text) == text:
            out[key] = text
    return out


def projects(view: AgentsView, level: str, now: datetime | None = None, *,
             suggestions: Callable[[], Mapping] | None = None) -> dict:
    """A3b: Settings -> Agents data -> Projects. Every project the store knows (by its salted hash) and every project the
    settings file names or hides, with its current label, last seen and run count, most recently seen first. Names are
    private: at semi and full the list is empty and `masked` is true (the titles switch, a boolean, is answered at every
    level).
    A3c: each row also has `kinds` (the agent kinds of its runs, a fixed list), `hidden` (the user hid it from the Settings
    list: nothing else changes) and `suggestion` (a folder name for a project with no label: `suggestions()` is the
    collector's in-memory answer, asked for at privacy off ONLY; anything it says that fails the label rule is dropped)."""
    level = privacy_level(level)
    now = now or view.clock()
    status = view.refresh()
    with view._lock:
        settings = view.agent_settings
        known: dict[str, dict] = {}
        if not mask_names(level):
            state = view.state()
            for run_id, meta in state.meta.items():
                label = (_launch_project(state, run_id) if state.launch_of else None) or meta.get("project")
                if not agents_settings.valid_project_hash(label):
                    continue  # a user label ("l:") has no hash to rename, and anything else is not a project
                entry = known.setdefault(label, {"runs": 0, "last": "", "kinds": set()})
                entry["runs"] += 1
                entry["last"] = max(entry["last"], meta.get("last") or "")
                entry["kinds"].add(view_kind(state, run_id, meta.get("kind")))
            for label in (*settings.labels, *sorted(settings.hidden)):
                known.setdefault(label, {"runs": 0, "last": "", "kinds": set()})
    offered: dict[str, str] = {}
    unnamed = [label for label in known if _clean_label_of(settings, label) is None]
    if level == "off" and suggestions is not None and unnamed:  # nothing to suggest for: no call (review)
        try:
            offered = _suggestions_of(suggestions(), set(unnamed))
        except Exception:  # an extra: the list is served without it
            offered = {}
    items = []
    for label, entry in known.items():
        name = _clean_label_of(settings, label)
        items.append({"project_hash": label, "label": name, "name": _project_text(label, settings),
                      "last_seen": _ts_or_none(entry["last"]), "runs": entry["runs"],
                      "kinds": [kind for kind in PROJECT_KINDS if kind in entry["kinds"]],
                      "hidden": settings.is_hidden(label),
                      "suggestion": offered.get(label) if name is None else None})
    items.sort(key=lambda i: (i["last_seen"] or "", i["project_hash"]), reverse=True)
    # hidden rows first in the cut (they keep their order), so a hidden project can always be unhidden (review R4); the
    # answer itself stays in last-seen order
    keep = {id(i) for i in [*(i for i in items if i["hidden"]), *(i for i in items if not i["hidden"])][:MAX_PROJECTS]}
    items_out = [i for i in items if id(i) in keep]
    return {"store": "ok" if status["present"] else "absent", "partial": status["partial"], "privacy": level,
            "generated_at": to_ts(now), "masked": mask_names(level), "titles": bool(settings.titles),
            "side_sessions": settings.side_sessions is True,  # CS: a boolean, answered at every level like titles
            "projects": items_out, "total": len(items)}


def _empty_total() -> dict:
    return {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "total": 0, "requests": 0, "priced": 0,
            "cost_usd": 0.0, "bases": set(), "unpriced_tokens": 0, "images": 0}


def basis_family(basis) -> str:
    """A6's cost basis without its table version: "reported", "estimated", "estimated-tier", "estimated-assumed" or
    "unknown" (anything else)."""
    if basis == "reported":
        return "reported"
    family = basis.split(":", 1)[0] if isinstance(basis, str) and ":" in basis else "unknown"
    return family if family in BASIS_ORDER else "unknown"


def weakest_basis(bases) -> str | None:
    """The weakest family among priced bases (None when nothing is priced)."""
    families = [f for f in (basis_family(b) for b in bases) if f != "unknown"]
    return max(families, key=BASIS_ORDER.index) if families else None


def _add_usage(total: dict, tokens: tuple, cost: float | None, basis: str, requests: int = 1, images: int = 0) -> None:
    if cost is not None:  # (review) the note says the cost includes them: an unpriced image is not in it
        total["images"] += images
    for key, value in zip(TOKEN_KEYS, tokens):
        total[key] += value
    total["total"] += sum(tokens)
    total["requests"] += requests
    if cost is not None:
        total["priced"] += requests
        total["cost_usd"] += cost
        total["bases"].add(basis)
    else:
        total["unpriced_tokens"] += sum(tokens)


def image_note(images: int) -> str | None:
    """A8: the cost note for a total with priced images ("incl. 2 images"); None without. It replaces A6's "text only;
    images not included", which is no longer true now that successful images are usage events of their own."""
    return None if images <= 0 else f"incl. {images} image{'' if images == 1 else 's'}"


def cost_view(total: dict, kind: str, level: str, label: str | None = None) -> dict:
    """The "fully priced or shown as at least" rule: `complete` only when every request (and every token: pruned history
    in a run.summary is never priced) in the total is priced; a partly priced total keeps its priced sum with
    complete=false (the UI shows it as ">= $x"); nothing priced is cost_usd null with basis unknown. Amounts are masked
    at full privacy."""
    priced, requests = total["priced"], total["requests"]
    complete = requests > 0 and priced == requests and total["unpriced_tokens"] == 0
    if priced == 0:
        usd, basis = None, "unknown"
    else:
        usd = round(total["cost_usd"], 6)
        bases = total["bases"]
        basis = next(iter(bases)) if len(bases) == 1 else "mixed"
    weakest = weakest_basis(total["bases"]) if priced else None
    if weakest is None:
        label = NO_PRICE_LABEL
    elif weakest == "reported":
        label = "reported"
    elif weakest == "estimated":
        label = label or COST_LABELS.get(kind, "estimate")
    else:
        label = BASIS_LABELS[weakest]
    if mask_full(level):
        usd = None
    return {"usd": usd, "complete": complete, "basis": basis, "label": label,
            "note": image_note(total["images"]),
            "priced_requests": priced, "requests": requests, "masked": mask_full(level) and priced > 0}


def _finish(total: dict, kind: str, level: str, label: str | None = None) -> dict:
    out = {k: total[k] for k in ("input", "output", "cache_read", "cache_write", "total", "requests", "images")}
    out["cost"] = cost_view(total, kind, level, label)
    return out


@dataclass
class _UsageCache:
    """S4-perf F4: one usage answer's windows (without the moving `since` of five_hours), and what it was built from."""
    key: tuple
    kinds: tuple  # the kinds whose cost labels the answer carries (their labels are in the key)
    windows: dict
    five_hours: str  # the five-hour window's start it was built with (a clock that went back builds again)
    oldest_five_hours: str | None  # the oldest record counted in the five-hour window (None: none was)


def _usage_key(view: AgentsView, state: _State, level: str, bounds: dict, now: datetime, kinds: tuple) -> tuple:
    """What a usage answer depends on besides the clock's five-hour edge (see `usage`): the state (its seq, plus the
    resets, swaps and Antigravity re-pricings that change it with seq unmoved), the local day (today's and the week's
    bounds) and the UTC day (run.summary days count up to it), the billing setting (the cost labels of `kinds`, the kinds
    the answer carries; cost_label caches them per refresh) and the privacy level. Read under the view lock."""
    labels = tuple(view.cost_label(kind) for kind in kinds)
    return (view.resets, view.swaps, state.seq, view.reprices, bounds["today"], to_ts(now)[:10], labels, level)


def _usage_windows(view: AgentsView, state: _State, level: str, bounds: dict,
                   now: datetime) -> tuple[dict, str | None, tuple]:
    """The usage totals per window (under the view lock). The cost labels are read once per kind, in the same lock block
    (cost_label is cached per refresh; reading it once per row after the block took the lock again each time)."""
    windows: dict[str, dict] = {w: {"kinds": {}, "models": {}, "reported": {}} for w in WINDOW_KEYS}
    oldest = None
    for u in state.usage:
        kind = view_kind(state, u.run_id, u.kind)
        model = _model(u.model) or "other"
        for w in WINDOW_KEYS:
            if u.ts >= bounds[w]:
                _add_usage(windows[w]["kinds"].setdefault(kind, _empty_total()), u.tokens, u.cost, u.basis,
                           images=u.images)
                _add_usage(windows[w]["models"].setdefault(kind, {}).setdefault(model, _empty_total()), u.tokens,
                           u.cost, u.basis, images=u.images)
        if u.ts >= bounds["five_hours"] and (oldest is None or u.ts < oldest):
            oldest = u.ts
    for u in state.reported:  # A3d: the ledger's own numbers, per kind, beside (never inside) the estimate
        kind = _enum(u.kind, schema.AGENT_KINDS, "other")
        for w in WINDOW_KEYS:
            if u.ts >= bounds[w]:
                _add_usage(windows[w]["reported"].setdefault(kind, _empty_total()), u.tokens, u.cost, u.basis)
        if u.ts >= bounds["five_hours"] and (oldest is None or u.ts < oldest):
            oldest = u.ts
    for day, _run, kind, model, tokens in state.summary_days:  # pruned history: UTC days, never priced
        kind = view_kind(state, _run, kind)
        model = _model(model) or "other"
        for w in ("today", "week"):
            if day >= bounds[w][:10] and day <= to_ts(now)[:10]:
                _add_usage(windows[w]["kinds"].setdefault(kind, _empty_total()), tokens, None, "unknown", 0)
                _add_usage(windows[w]["models"].setdefault(kind, {}).setdefault(model, _empty_total()), tokens,
                           None, "unknown", 0)
    kinds = tuple(sorted({kind for parts in windows.values() for part in ("kinds", "models") for kind in parts[part]}))
    labels = {kind: view.cost_label(kind) for kind in kinds}
    out = {}
    for w, parts in windows.items():
        out[w] = {
            "kinds": {kind: _finish(total, kind, level, labels.get(kind)) for kind, total in sorted(parts["kinds"].items())},
            "reported": {kind: _finish(total, kind, level, REPORTED_LABEL)
                         for kind, total in sorted(parts["reported"].items())},
            "models": {kind: {("other" if mask_full(level) else model): _finish(total, kind, level, labels.get(kind))
                              for model, total in sorted(models.items())}
                       for kind, models in sorted(parts["models"].items())},
        }
        if mask_full(level):  # every model folds into one row: names are not shown at full
            for kind, models in parts["models"].items():
                merged = _empty_total()
                for total in models.values():
                    for key in ("input", "output", "cache_read", "cache_write", "total", "requests", "priced",
                                "unpriced_tokens", "images"):
                        merged[key] += total[key]
                    merged["cost_usd"] += total["cost_usd"]
                    merged["bases"] |= total["bases"]
                out[w]["models"][kind] = {"other": _finish(merged, kind, level, labels.get(kind))}
    return out, oldest, kinds


def usage(view: AgentsView, level: str, now: datetime | None = None) -> dict:
    """The usage widget's answer. S4-perf F4: it walks every usage record of the last 8 days (22k on the profiled store,
    105-160 ms under the lock), and it runs on notices and on its own poll; so the windows are cached per `_usage_key`.
    The five-hour window also moves with the clock: the cache holds while no record it counted has left it (records
    only leave it as the clock moves; a new record moves seq). `since` and `generated_at` are always this call's."""
    level = privacy_level(level)
    now = now or view.clock()
    status = view.refresh()
    bounds = _local_bounds(now, view.local_tz)
    with view._lock:
        warmup = view.warmup()  # wi-m: judged with the state it serves (a reset may have come since the refresh)
        # wi-m: an empty state while loading. Its cached windows (seq 0) never stand for a ready state: one with seq 0 has
        # read an empty store (the same empty windows), and a reset that makes it loading again bumps `resets` (the key)
        state = view.served_state(warmup)
        cached = view._usage_cache.get(level)
        if cached is None or cached.key != _usage_key(view, state, level, bounds, now, cached.kinds) \
                or bounds["five_hours"] < cached.five_hours \
                or (cached.oldest_five_hours is not None and cached.oldest_five_hours < bounds["five_hours"]):
            windows, oldest, kinds = _usage_windows(view, state, level, bounds, now)
            cached = view._usage_cache[level] = _UsageCache(_usage_key(view, state, level, bounds, now, kinds), kinds, windows,
                                                     bounds["five_hours"], oldest)
        out = {w: {"since": bounds[w], **copy.deepcopy(cached.windows[w])} for w in WINDOW_KEYS}
    return {"store": "ok" if status["present"] else "absent", "partial": status["partial"] or warmup != "ready",
            "privacy": level, "generated_at": to_ts(now), "windows": out, "plan_limit": None,
            "warmup": warmup}  # wi-m


HEALTH_LIVE_KEYS = ("working", "idle", "waiting_approval", "waiting_input", "unknown")
INSTANCE_STATES = ("watching", "absent", "off")


def _instances(raw) -> dict:
    """A3d: the collector's per-instance source status, as served: {"claude-code-3p": {"state", "sessions", "skipped"}}
    with a fixed state word (from the collector's numbers: watched 0 -> "off", present 1 -> "watching", else "absent")
    and numbers only. Anything else (an older collector, a planted answer) is dropped."""
    out = {}
    entry = raw.get(schema.AGENT_KIND_3P) if isinstance(raw, Mapping) else None
    if isinstance(entry, Mapping):
        state = "off" if entry.get("watched") != 1 else ("watching" if entry.get("present") == 1 else "absent")
        out[schema.AGENT_KIND_3P] = {"state": state, "sessions": _num(entry.get("sessions")),
                                     "skipped": _num(entry.get("skipped"))}
    return out


def health(view: AgentsView, collector, now: datetime | None = None, watch: CodeWatch | None = None) -> dict:
    """What Settings shows: the collector (running, not running, or answering without a valid proof), the store (present,
    events, size on disk) and the collector's own numbers. Only numbers and fixed labels. 5.2 CR: `server_code` is
    `watch.seen(answer)` ("current" | "stale"; "current" without a watch)."""
    now = now or view.clock()
    status = view.refresh()
    events = max_seq = 0
    size = 0
    if status["present"] and view.store_path is not None:
        try:
            reader = view.opener(view.store_path)
        except StoreError:
            reader = None
        if reader is not None:
            try:
                events, max_seq = reader.count(), reader.max_seq()
            finally:
                reader.close()
        for suffix in ("", "-wal"):
            try:
                size += Path(str(view.store_path) + suffix).stat().st_size
            except OSError:
                pass
    answer = collector.health() if collector is not None else CollectorAnswer("down")
    collector_state = {"ok": "running", "down": "not_running"}.get(answer.state, "unverified")
    detail = None
    if answer.state == "ok" and isinstance(answer.body, dict):
        body = answer.body
        store = body.get("store") if isinstance(body.get("store"), dict) else {}
        live_counts = body.get("live") if isinstance(body.get("live"), dict) else {}
        detail = {"uptime_s": _num(body.get("uptime_s")),
                  "store_events": _num(store.get("events")), "store_runs": _num(store.get("runs")),
                  "live": {k: _num(live_counts.get(k)) for k in HEALTH_LIVE_KEYS}}
        instances = _instances(body.get("instances"))
        if instances:  # A3d: only from a collector that reports them
            detail["instances"] = instances
    return {"generated_at": to_ts(now), "collector": collector_state, "collector_detail": detail,
            "store": {"present": status["present"], "events": events, "max_seq": max_seq, "bytes": size,
                      "partial": status["partial"]},
            "pricer_errors": view.pricer_errors,  # > 0: the pricer seam is broken (review S1), not silently empty
            "shadow_errors": view.shadow_errors,  # S4-perf: failed rebuild steps (a count only; the log has the type)
            "catch_up_give_ups": view.catch_up_give_ups,  # s4-fix2: cold-start catch-up loops that gave up (counts only)
            "catch_up_errors": view.catch_up_errors,
            # 5.2 CR: the collector restarted on newer code than this server loaded (the app restarts its sidecar)
            "server_code": watch.seen(answer) if watch is not None else "current",
            "cost_note": "Costs are estimates from list prices, not bills."}


def _num(value) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e15 else None


# --- B6a: the run detail (GET /api/agents/run?id=<run_id>; docs/briefs/s4-b5-b6a-agents-page.md) ---------------------------
# One run as the Agents page's detail panel shows it: its status history, the tools it used (by name or salted hash) with
# counts and failures, its tokens and cost, its subagents and side sessions (one level), and the permission decisions
# recorded for it (by source and decision: counts and times, never an input). The same fields stage 3 already serves,
# aggregated per run, masked per privacy level exactly as `live` masks them, and bounded. No content, ever: every string
# is an id, an enum, a timestamp or a name `live` would show at the same level.
MAX_DETAIL_TRANSITIONS = 50
MAX_DETAIL_TOOLS = 50
MAX_DETAIL_CHILDREN = 50
MAX_DETAIL_APPROVALS = 50
MAX_DETAIL_EVENTS = 10_000  # the run's newest tool / approval / summary events read per request (`events_capped`)
DETAIL_TYPES = ("tool.started", "tool.ended", "approval.decided", "run.summary")
DETAIL_DECISIONS = frozenset({"allow", "deny", "ask", "defer", "timeout", "other"})
OTHER_TOOL = "other"


def valid_run_id(value) -> str | None:
    """A run id as the detail route accepts it: a UUID (lower-case hex, the store's own shape), else None."""
    return _rx(value, schema.UUID_RX)


def _tool_key(tool, level: str) -> str:
    """How a tool is named in the detail: a built-in name (Bash, Read...) at off and semi; a salted hash (an MCP or other
    tool the adapter would not name) at off only, like a project hash; at full every tool folds into one "other" row."""
    if mask_full(level):
        return OTHER_TOOL
    if isinstance(tool, str) and tool in schema.BUILTIN_TOOLS:
        return tool
    hashed = _rx(tool, schema.HASH_RX)
    if hashed is not None and hashed.startswith("h:") and not mask_names(level):
        return hashed
    return OTHER_TOOL


def _family_rows(tracker: pj.StatusTracker, run_id: str, now: datetime) -> dict:
    """The derived rows of `run_id`, its ancestors (so its parent and root resolve as in the full snapshot) and its
    candidate children: a cheap parent check per run, a derivation only for these (never the whole history)."""
    runs = tracker._runs
    by_desktop = pj._desktop_map(runs)
    wanted, node = {run_id}, run_id
    for _ in range(pj.MAX_FAMILY_DEPTH):
        node = pj._parent_candidate(runs[node], by_desktop) if node in runs else None
        if node is None or node in wanted or node not in runs:
            break
        wanted.add(node)
    for other, state in runs.items():
        if other not in wanted and pj._parent_candidate(state, by_desktop) == run_id:
            wanted.add(other)
    rows = {r: tracker._derive(r, runs[r], now) for r in runs if r in wanted}  # (review R3) the snapshot's order
    pj.finish_rows(rows, runs, now, tracker._family_activity)  # the snapshot's own finishing steps (5.2 BG: + exit)
    return rows


def _detail_events(view: "AgentsView", run_id: str) -> tuple[list[dict], str | None, bool, bool]:
    """The run's newest DETAIL_TYPES events in seq order (at most MAX_DETAIL_EVENTS), its first event's time, whether
    they could be read at all, and whether the run had more than one request reads (capped: the counts cover the newest
    MAX_DETAIL_EVENTS only, for good). One reader (mode=ro), two short statements; a row that is not JSON is skipped."""
    if view.store_path is None:
        return [], None, False, False
    try:
        reader = view.opener(view.store_path)
    except StoreError:
        reader = None
    if reader is None:
        return [], None, False, False
    try:
        marks = ",".join("?" for _ in DETAIL_TYPES)
        rows = reader._conn.execute(f"SELECT body FROM events WHERE run_id = ? AND type IN ({marks}) "
                                    "ORDER BY seq DESC LIMIT ?", (run_id, *DETAIL_TYPES, MAX_DETAIL_EVENTS + 1)).fetchall()
        first = _first_ts(view, reader._conn, run_id)
    except Exception:  # a locked or broken store: the detail is served without the audit part, marked partial
        return [], None, False, False
    finally:
        reader.close()
    capped = len(rows) > MAX_DETAIL_EVENTS
    events = []
    for (body,) in reversed(rows[:MAX_DETAIL_EVENTS]):
        try:
            event = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            continue
        if isinstance(event, dict) and isinstance(event.get("data"), dict) and _verified(event):
            events.append(event)
    return events, first, True, capped


MAX_STARTED_CACHE = 1024


def _first_ts(view: "AgentsView", conn, run_id: str) -> str | None:
    """MIN(ts) of the run's events, without scanning them all on every poll (fix round): the view keeps per run the last
    seq it has looked at and the minimum so far, and each request reads only the run's newer events, a range of the
    events_run(run_id, seq) index. The same answer as a full MIN(ts); after a prune deletes the run's old rows it keeps
    their earlier time, which the run's summary `first_ts` gives anyway (`started` takes the earliest of both). If the
    run's newest seq went down (the store was wiped or replaced), the entry starts again from nothing."""
    cache = view.__dict__.setdefault("_detail_first_ts", {})
    seen, low = cache.get(run_id, (0, None))
    (newest,) = conn.execute("SELECT MAX(seq) FROM events WHERE run_id = ?", (run_id,)).fetchone()
    if newest is None:
        cache.pop(run_id, None)
        return None
    if newest < seen:
        seen, low = 0, None
    if newest > seen:
        (fresh,) = conn.execute("SELECT MIN(ts) FROM events WHERE run_id = ? AND seq > ?", (run_id, seen)).fetchone()
        if isinstance(fresh, str) and (low is None or fresh < low):
            low = fresh
        if len(cache) >= MAX_STARTED_CACHE and run_id not in cache:
            cache.clear()
        cache[run_id] = (newest, low)
    return low


def _tools_and_approvals(events: list[dict], level: str) -> tuple[list, list, str | None, int]:
    """Tools: calls per tool (tool.started), failures (tool.ended ok false, matched by tool_use_id) and denials (its
    error_kind "denied"); the most used first. Approvals: approval.decided counted by (source, decision class) with the
    first and last time; nothing else of the event is read. Also the earliest first_ts of the run's summaries (pruned
    history) and the tool calls they replaced."""
    by_use: dict[str, str] = {}
    tools: dict[str, dict] = {}
    approvals: dict[tuple, dict] = {}
    first_pruned, pruned_calls = None, 0
    for event in events:
        etype, data, ts = event.get("type"), event["data"], _ts_or_none(event.get("ts"))
        if etype == "tool.started":
            key = _tool_key(data.get("tool"), level)
            entry = tools.setdefault(key, {"tool": key, "calls": 0, "failed": 0, "denied": 0})
            entry["calls"] += 1
            use = _rx(data.get("tool_use_id"), schema.ID_RX)
            if use is not None:
                by_use[use] = key
        elif etype == "tool.ended" and data.get("ok") is False:
            key = by_use.get(_rx(data.get("tool_use_id"), schema.ID_RX) or "", OTHER_TOOL)
            entry = tools.setdefault(key, {"tool": key, "calls": 0, "failed": 0, "denied": 0})
            entry["failed"] += 1
            if data.get("error_kind") == "denied":
                entry["denied"] += 1
        elif etype == "approval.decided":
            source = _enum(data.get("source"), schema.PERMISSION_SOURCE, "other")
            decision = _enum(pj.decision_class(_enum(data.get("decision"), schema.DECISION, "other")), DETAIL_DECISIONS,
                             "other")
            entry = approvals.setdefault((source, decision), {"source": source, "decision": decision, "count": 0,
                                                              "first": None, "last": None})
            entry["count"] += 1
            if ts is not None:
                entry["first"] = ts if entry["first"] is None else min(entry["first"], ts)
                entry["last"] = ts if entry["last"] is None else max(entry["last"], ts)
        elif etype == "run.summary":
            calls = data.get("tool_calls")
            if type(calls) is int and 0 <= calls <= schema.MAX_COUNT:
                pruned_calls += calls
            start = _ts_or_none(data.get("first_ts"))
            if start is not None and (first_pruned is None or start < first_pruned):
                first_pruned = start
    tool_list = sorted(tools.values(), key=lambda t: (-t["calls"], -t["failed"], t["tool"]))
    approval_list = sorted(approvals.values(), key=lambda a: (-a["count"], a["source"], a["decision"]))
    return tool_list, approval_list, first_pruned, pruned_calls


def _history(row: pj.RunStatus, now: datetime) -> list[dict]:
    """The last MAX_DETAIL_TRANSITIONS transitions, oldest first, each with how long it lasted (to the next one; the
    current one until now; an end has no length)."""
    shown = row.transitions[-MAX_DETAIL_TRANSITIONS:]
    out = []
    for i, (ts, status, waiting) in enumerate(shown):
        end = shown[i + 1][0] if i + 1 < len(shown) else None
        seconds = None
        try:
            if end is not None:
                seconds = round(max(0.0, pj._parse_ts(end) - pj._parse_ts(ts)), 1)
            elif status != "ended":
                seconds = round(max(0.0, now.timestamp() - pj._parse_ts(ts)), 1)
        except (TypeError, ValueError):
            seconds = None
        out.append({"at": _ts_or_none(ts), "status": _enum(status, schema.STATUS, "unknown"),
                    "waiting_for": _enum(waiting, schema.WAITING_FOR), "seconds": seconds})
    return out


def _desktop_of(row: pj.RunStatus, stored_kind: str, level: str) -> str | None:
    """B5: the jump id exactly as `live` serves it: null at full, null for a kind the desktop app does not open."""
    if mask_full(level) or stored_kind not in JUMP_KINDS:
        return None
    return _rx(row.desktop_id, schema.DESKTOP_ID_RX)


def _child_item(view: "AgentsView", state: _State, child: pj.RunStatus, level: str) -> dict:
    stored = _enum(state.meta.get(child.run_id, {}).get("kind"), schema.AGENT_KINDS, "other")
    st = _enum(child.status, schema.STATUS, "unknown")
    return {"run_id": _rx(child.run_id, schema.UUID_RX) or "other",
            "kind": view_kind(state, child.run_id, stored),
            "model": None if mask_full(level) else _model(child.model),
            **_names(view, state, child.run_id, level, child),
            **_agent_type(state, child.run_id, level),
            "link": _enum(child.link, schema.LINK),
            "status": st,
            "pill": pill_of(st, child.outcome),
            **({"pill": "done"} if pj.done_row(child) else {}),  # 5.2 SY: a done child (its place in the dict stays)
            "since": _ts_or_none(child.since),
            "background": pj.background_of(child),  # 5.2 BG: the board's own rule (None when stale)
            "desktop_id": _desktop_of(child, stored, level)}


def run_detail(view: "AgentsView", run_id, level: str, now: datetime | None = None) -> dict | None:
    """B6a: one run's detail, or None when `run_id` is not a UUID or the store does not know the run (the route answers
    one fixed "not found" for both). Bounded: at most MAX_DETAIL_TRANSITIONS transitions, MAX_DETAIL_TOOLS tools,
    MAX_DETAIL_CHILDREN children and MAX_DETAIL_APPROVALS decision rows; `partial` also says when the store held more
    events than one request reads."""
    level = privacy_level(level)
    run_id = valid_run_id(run_id)
    if run_id is None:
        return None
    now = now or view.clock()
    status = view.refresh()
    with view._lock:
        state = view.state()
        if run_id not in state.meta or run_id not in state.tracker._runs:
            return None
        rows = user_marks(view, _family_rows(state.tracker, run_id, now))  # 5.3 E2b: a marked run's pill is "done"
        row = rows[run_id]
        stored = _enum(state.meta[run_id].get("kind"), schema.AGENT_KINDS, "other")
        kind = view_kind(state, run_id, stored)
        model = None if mask_full(level) else _model(row.model)
        st = _enum(row.status, schema.STATUS, "unknown")
        total = _empty_total()
        for u in state.usage:
            if u.run_id == run_id:
                _add_usage(total, u.tokens, u.cost, u.basis, images=u.images)
        for _day, owner, _kind, _model_name, tokens in state.summary_days:  # pruned history: never priced
            if owner == run_id:
                _add_usage(total, tokens, None, "unknown", 0)
        children = sorted((r for r in rows.values() if r.run_id != run_id and r.parent_run_id == run_id),
                          key=lambda r: (r.since, r.run_id))
        child_items = [_child_item(view, state, child, level) for child in children[:MAX_DETAIL_CHILDREN]]
        run = {
            "run_id": run_id,
            "kind": kind,
            "model": model,
            **_names(view, state, run_id, level, row),
            **_agent_type(state, run_id, level),
            **_run_class(view, state, run_id, kind, model, level),
            "status": st,
            "pill": pill_of(st, row.outcome),
            **({"pill": "done"} if pj.done_row(row) else {}),  # 5.2 SY: a done run (its place in the dict stays)
            "waiting_for": _enum(row.waiting_for, schema.WAITING_FOR),
            "since": _ts_or_none(row.since),
            "seconds_in_status": round(row.seconds_in_status(now), 1),
            "outcome": _enum(row.outcome, schema.OUTCOME, "unknown"),
            "link": _enum(row.link, schema.LINK),
            "parent_run_id": _rx(row.parent_run_id, schema.UUID_RX),
            "desktop_id": _desktop_of(row, stored, level),
            "stale": row.stale is True,
            "last_active": _ts_or_none(row.last_active),
            "background": pj.background_of(row),  # 5.2 BG: the board's own rule (None when stale)
            "eta": eta.run_eta(row, state.tracker),  # 5.2 ETA: the board's own estimate (None unless tests)
        }
        history = _history(row, now)
        transitions_total = len(row.transitions)
        usage_total = _finish(total, kind, level, view.cost_label(kind))
        launch = b7_launch_of(state, run_id, level)  # B7: the launch facts of an owned run, else None
        scores = b8b_run_scores(state, run_id, level)  # B8b: its scores and the holdout counts of their datasets
    events, first, read, capped = _detail_events(view, run_id)
    tools, approvals, first_pruned, pruned_calls = _tools_and_approvals(events, level)
    started = min((t for t in (_ts_or_none(first), first_pruned) if t is not None), default=None)
    return {"store": "ok" if status["present"] else "absent", "partial": status["partial"] or not read,
            "events_capped": capped, "privacy": level, "generated_at": to_ts(now),
            "run": {**run, "started": started},
            "transitions": history, "transitions_total": transitions_total,
            "tools": tools[:MAX_DETAIL_TOOLS], "tools_total": len(tools),
            "tool_calls": sum(t["calls"] for t in tools), "tool_calls_pruned": pruned_calls,
            "usage": usage_total, "usage_since": to_ts(now - timedelta(days=USAGE_KEEP_DAYS)),
            "children": child_items, "children_total": len(children),
            "approvals": approvals[:MAX_DETAIL_APPROVALS], "launch": launch, **scores}


# --- B6b: the run tree (docs/briefs/s4-b6b-tree.md, Draft 2: a `tree` field on /api/agents/live) --------------------------
# Nodes plus typed edges, never a nested list only: the frontend builds the indented tree (and later a pan-and-zoom graph)
# from them. Built per call inside live()'s one lock block (H2: no cache; statuses move with the clock, names with
# settings), from the rows live() already derived plus the runs of the launches this view keeps (H1: never a full-history
# snapshot). Bounded: at most MAX_TREE_NODES nodes, the board's families first, then pipelines, Older, the rest, each
# newest first; `cut.left_out` says how many were left out. Privacy as the board: the same masked fields, nothing new.
MAX_TREE_NODES = 500
MAX_TREE_PIPELINES = 100  # the newest pipelines served (at most MAX_LAUNCHES_KEPT launches exist)
MAX_STEP_CHILDREN = 200  # review R1: a launch run's own children served (ended subagents of a pipeline step)
MAX_PIPELINE_STEPS = 50  # a pipeline's newest steps served
FAMILY_KINDS = {"subagent": "subagent", "side-session": "side_session", "fork": "fork", "resume": "resume",
                "iteration": "iteration"}  # B8b: a script loop's iterations
EDGE_KINDS = ("subagent", "side_session", "fork", "resume", "pipeline_next", "iteration")
STEP_STATES = ("running", "finished", "stopped", "error")


def _run_fields(view: AgentsView, state: _State, row: pj.RunStatus, today: Mapping, now: datetime, level: str, *,
                stale: bool, family_of=None) -> dict:
    """A run as the board serves it (the live rows' fields without `children`): ids, enums, times and masked names.
    `family_of(row)` (5.2 FE): live()'s family summary of the row (family.family_of over the board's rows), else null."""
    work = (None, None) if stale else family.open_work(row, state.tracker, now)  # 5.2 FE: also a non-idle live row's
    meta = state.meta.get(row.run_id, {})
    st = _enum(row.status, schema.STATUS, "unknown")
    stored = _enum(meta.get("kind"), schema.AGENT_KINDS, "other")
    kind = view_kind(state, row.run_id, stored)
    model = None if mask_full(level) else _model(row.model)
    return {
        "run_id": _rx(row.run_id, schema.UUID_RX) or "other",
        "kind": kind,
        "model": model,
        **_names(view, state, row.run_id, level, row),
        **_agent_type(state, row.run_id, level),
        **_run_class(view, state, row.run_id, kind, model, level),
        "status": st,
        "pill": pill_of(st, row.outcome),
        "waiting_for": _enum(row.waiting_for, schema.WAITING_FOR),
        "since": _ts_or_none(row.since),
        "seconds_in_status": round(row.seconds_in_status(now), 1),
        "tokens_today": today.get(row.run_id, 0),
        "link": _enum(row.link, schema.LINK),
        "desktop_id": None if mask_full(level) or stored not in JUMP_KINDS else _rx(row.desktop_id, schema.DESKTOP_ID_RX),
        "stale": stale,
        # 5.2 BG: an idle run's open background work ("tests" | "other" | null), the status route's rule (a fixed enum,
        # at every privacy level: it names nothing). 5.2 FE: a working or waiting run's too (family.open_work, the
        # status route's function; an ended, failed or stale run: null)
        "background": work[0],
        # 5.2 ETA: an idle tests row's estimate ({started, usual_s, range_s, runs} or null: a time and numbers, at every
        # privacy level, since it names nothing), eta.run_eta, the status route's function too (5.2 FE: on any row whose
        # open work is a test run, through family.row_eta)
        "eta": None if stale else family.row_eta(row, state.tracker, now, work),
        # 5.2 FE: an idle session's helpers (family.family_of: counts, fixed words and times only, at every level)
        "family": None if stale or family_of is None else family_of(row),
        # 5.2 SY: a done row's pill (the Finished fold); a later key keeps the first one's place in the dict
        **({"pill": "done"} if pj.done_row(row) else {}),
    }


def _own_launch(state: _State, run_id: str) -> dict | None:
    """The launch whose run.launched names this run (Draft 2 H3: never the second run a forked resume records)."""
    item = state.launches.get(state.launch_of.get(run_id))
    return item if item is not None and item["run_id"] == run_id and item["data"] else None


def _step_fields(item: Mapping | None) -> dict:
    """Draft 2 L11: the pipeline facts a node adds (the verdict is the reviewer agent's own claim)."""
    if item is None:
        return {"pipeline_id": None, "step": None, "fix_round": None, "verdict": None}
    data = item["data"]
    fix_round = data.get("fix_round")
    return {"pipeline_id": _rx(data.get("pipeline_id"), schema.UUID_RX),
            "step": _rx(data.get("step"), schema.TEMPLATE_ID_RX),
            "fix_round": fix_round if type(fix_round) is int and 0 <= fix_round <= 100 else 0,
            "verdict": _enum((item.get("verdict") or {}).get("verdict"), schema.VERDICT)}


def _step_state(item: Mapping) -> str:
    ended = item["ended"]
    if ended is None:
        return "running"
    reason = ended.get("end_reason")
    if reason in ("stopped", "limit"):
        return "stopped"
    if reason == "completed" and ended.get("outcome") != "fail" and ended.get("is_error") is not True:
        return "finished"
    return "error"


def _step_seconds(item: Mapping, now: datetime) -> float | None:
    ended = item["ended"] or {}
    ms = ended.get("duration_ms")
    if type(ms) is int and 0 <= ms <= 10 ** 12:
        return round(ms / 1000, 1)
    start, end = _ts_or_none(item["launched_at"]), _ts_or_none(item["ended_at"])
    if start is None:
        return None
    try:
        stop = pj._parse_ts(end) if end is not None else (now.timestamp() if item["ended"] is None else None)
        return None if stop is None else round(max(0.0, stop - pj._parse_ts(start)), 1)
    except ValueError:
        return None


def _launch_edges(state: _State) -> tuple[list[tuple[str, str, str]], int]:
    """(from launch, to launch, kind) for each `parent_launch` (pipeline_next) and `resumed_from_launch` (resume) between
    kept launches, and how many were cut to break a cycle (Draft 2 M6: planted data can loop these chains; family edges
    cannot). Launches are taken oldest first, so the edge that would close a cycle is always the newest one."""
    order = sorted(state.launches.values(), key=lambda i: (i["launched_at"] or "", i["launch_id"]))
    into: dict[str, list[str]] = {}  # accepted edges, by their target: launch -> its sources
    edges, cycles = [], 0
    for item in order:
        to = item["launch_id"]
        for field_, kind in (("parent_launch", "pipeline_next"), ("resumed_from_launch", "resume")):
            src = _rx(item["data"].get(field_), schema.UUID_RX)
            if src is None or src not in state.launches:
                continue
            seen, stack, loops = set(), [src], False  # does `to` already lead to `src`? (walk src's sources)
            while stack:
                node = stack.pop()
                if node == to:
                    loops = True
                    break
                if node not in seen and len(seen) < MAX_LAUNCHES_KEPT:
                    seen.add(node)
                    stack.extend(into.get(node, ()))
            if loops:
                cycles += 1
                continue
            into.setdefault(to, []).append(src)
            edges.append((src, to, kind))
    return edges, cycles


def _extra_rows(state: _State, wanted: set, rows: Mapping, now: datetime) -> tuple[dict, set]:
    """Derived rows for the served pipelines' step runs the relevant snapshot left out (ended steps), their ancestors and
    (review R1) the steps' own children (a step's subagents, ended or not): a derivation each, bounded, never the whole
    history. Returns (rows, the children found). With no step run at all this costs nothing; otherwise one desktop map
    and one cheap parent check per run (the same check _family_rows makes for one run), shared by every walk here."""
    runs = state.tracker._runs
    steps = {r for r in wanted if r in runs}
    if not steps:
        return {}, set()
    by_desktop = pj._desktop_map(runs)  # second review M1: built once, for the walks and _resolve_families
    need, todo = set(), [r for r in steps if r not in rows]
    while todo:  # the ancestors, by the parent the families resolve (second review L3: parent desktop ids too)
        run = todo.pop()
        if run in need or run in rows or run not in runs or len(need) >= MAX_LAUNCHES_KEPT * 2:
            continue
        need.add(run)
        parent = pj._parent_candidate(runs[run], by_desktop)
        if isinstance(parent, str):
            todo.append(parent)
    kids: set = set()
    for other, run_state in runs.items():
        if len(kids) >= MAX_STEP_CHILDREN:
            break
        if other not in steps and pj._parent_candidate(run_state, by_desktop) in steps:
            kids.add(other)
            if other not in rows:
                need.add(other)
    if not need:
        return {}, kids
    # the tracker's order (B6a R3), by each run's feed position: no second pass over the store (second review M1)
    extra = {r: state.tracker._derive(r, runs[r], now) for r in sorted(need, key=lambda r: runs[r].born)}
    pj.finish_rows(extra, runs, now, state.tracker._family_activity, by_desktop)  # the snapshot's steps
    return extra, kids


def b6b_tree(view: AgentsView, state: _State, rows: Mapping, board: list, older_rows: list, today: Mapping,
             now: datetime, level: str, fields=None, hidden: frozenset = frozenset()) -> dict:
    """The live answer's `tree`: {nodes, edges, pipelines, cut}. Called under view._lock. `fields(row, stale)`, when
    given, is live()'s memo of _run_fields (a run on the board is built once for both). `hidden` (HR): the runs the hide
    marks take off; `rows` already lacks them, and a pipeline step among them is never derived back in."""
    if fields is None:
        def fields(row, stale: bool) -> dict:
            return _run_fields(view, state, row, today, now, level, stale=stale)
    on_board: set = set()

    def walk(nodes):
        for n in nodes:
            on_board.add(n["run_id"])
            walk(n["children"])

    for g in board:
        walk(g["runs"])
    older = {r.run_id for r in older_rows}
    # pipelines: the newest MAX_TREE_PIPELINES, each step in launch order (its run named only once the store knows it)
    by_pipeline: dict[str, list] = {}
    for item in state.launches.values():
        pid = _rx(item["data"].get("pipeline_id"), schema.UUID_RX) if item["data"] else None
        if pid is not None and _rx(item["run_id"], schema.UUID_RX) is not None:
            by_pipeline.setdefault(pid, []).append(item)
    known = lambda run: run in state.meta and run in state.tracker._runs  # noqa: E731 (what run_detail answers for)
    pipelines = []
    for pid, items in by_pipeline.items():
        items.sort(key=lambda i: (i["launched_at"] or "", i["launch_id"]))
        items = items[-MAX_PIPELINE_STEPS:]
        steps = [{"launch_id": i["launch_id"], "run_id": i["run_id"] if known(i["run_id"]) else None,
                  **{k: v for k, v in _step_fields(i).items() if k != "pipeline_id"},
                  "checks_passed": b8b_checks_passed(i),  # B8b: a stage-end checks step's result (else None)
                  "state": _step_state(i), "launched_at": _ts_or_none(i["launched_at"]),
                  "ended_at": _ts_or_none(i["ended_at"]), "seconds": _step_seconds(i, now)} for i in items]
        runs_known = [s for s in steps if s["run_id"] is not None]
        head = next((s for s in runs_known if s["step"] == "implementer"), runs_known[0] if runs_known else None)
        pipelines.append({"pipeline_id": pid, "root": head["run_id"] if head else None, "steps": steps,
                          "newest": max(i["launched_at"] or "" for i in items)})
    pipelines.sort(key=lambda p: (p["newest"], p["pipeline_id"]), reverse=True)
    pipelines = pipelines[:MAX_TREE_PIPELINES]
    # second review M1: only the served pipelines' steps (a plain launch's run is drawn only when it is on the board or
    # in Older, which seed it anyway)
    launch_runs = {s["run_id"] for p in pipelines for s in p["steps"] if s["run_id"] is not None}
    every = dict(rows)
    extra, step_kids = _extra_rows(state, launch_runs, rows, now)
    every.update((r, row) for r, row in extra.items() if r not in hidden)  # HR: a hidden step or step child stays out
    # the nodes: the board, the pipelines' steps and (review R1) their own children, and every ancestor of those; Older's
    # runs alone (second review L2: the client nests an Older run only under another Older run, never draws its other
    # ancestors)
    chosen = {r for r in older if r in every}
    for run in on_board | {r for r in launch_runs | step_kids if r in every}:
        node = run
        for _ in range(pj.MAX_FAMILY_DEPTH):
            if node is None or node in chosen or node not in every:
                break
            chosen.add(node)
            node = every[node].parent_run_id
    # the tree's parent is the family edge (Draft 2 H3); one that would close a loop across the snapshot and the extra
    # rows (forged data only: each set alone is cycle-free) is dropped and counted
    parent_of: dict[str, str] = {}
    cycles = 0
    for r in sorted(chosen):
        parent = every[r].parent_run_id
        if parent not in chosen or parent == r:
            continue
        node, hops = parent, 0
        while node in parent_of and node != r and hops < pj.MAX_FAMILY_DEPTH:
            node, hops = parent_of[node], hops + 1
        if node == r:
            cycles += 1
            continue
        parent_of[r] = parent
    # families (a pipeline's steps and their families are one), each placed whole: the board's first, then pipelines,
    # Older and the rest, each newest first
    joined: dict[str, str] = {}

    def find(run: str) -> str:
        while joined.get(run, run) != run:
            joined[run] = joined.get(joined[run], joined[run])
            run = joined[run]
        return run

    for r, parent in parent_of.items():
        joined[find(r)] = find(parent)
    piped_runs = {s["run_id"] for p in pipelines for s in p["steps"] if s["run_id"] in chosen}
    for p in pipelines:
        heads = [s["run_id"] for s in p["steps"] if s["run_id"] in chosen]
        for other in heads[1:]:
            joined[find(other)] = find(heads[0])
    units: dict[str, list] = {}
    for r in chosen:
        units.setdefault(find(r), []).append(r)

    def tier(u):
        members = units[u]
        place = 0 if any(r in on_board for r in members) else 1 if any(r in piped_runs for r in members) \
            else 2 if any(r in older for r in members) else 3
        # b9b B1, S5: families of client script runs only (made through /ingest/report by any ingest-token holder; open
        # ones are on the board) come after every other family, so a flood of them never pushes the user's runs or
        # pipeline steps (the stage-end checks included: their source is the launcher) out of the cut
        return all(state.meta.get(r, {}).get("client_script") is True for r in members), place

    newest = {u: max(max(every[r].last_active or "", every[r].since or "") for r in members)
              for u, members in units.items()}
    ordered = sorted(units, key=lambda u: (newest[u], u), reverse=True)
    ordered.sort(key=tier)  # stable: newest first within each tier
    children: dict[str, list] = {}
    for r, parent in parent_of.items():
        children.setdefault(parent, []).append(r)
    kept: list[str] = []
    for u in ordered:
        if kept and len(kept) + len(units[u]) > MAX_TREE_NODES:
            continue  # second review L1: never part of a family; a smaller one further on may still fit
        todo = sorted((r for r in units[u] if r not in parent_of), key=lambda r: (every[r].since or "", r))
        while todo and len(kept) < MAX_TREE_NODES:  # parents before children: a cut never orphans a kept node
            r = todo.pop(0)
            kept.append(r)
            todo.extend(sorted(children.get(r, ()), key=lambda c: (every[c].since or "", c)))
        if len(kept) >= MAX_TREE_NODES:
            break
    kept_set = set(kept)
    nodes = [{**fields(every[r], every[r].stale is True),
              **_step_fields(_own_launch(state, r))} for r in kept]
    rid = lambda run: _rx(run, schema.UUID_RX) or "other"  # noqa: E731 (the nodes' own check, second review nit)
    edges = [{"from": rid(parent_of[r]), "to": rid(r), "kind": FAMILY_KINDS.get(every[r].link, "subagent")}
             for r in kept if r in parent_of]
    has_family = {r for r in kept if r in parent_of}
    launch_edges, launch_cycles = _launch_edges(state)
    cycles += launch_cycles
    for src, to, kind in launch_edges:
        a, b = state.launches[src]["run_id"], state.launches[to]["run_id"]
        if a in kept_set and b in kept_set and a != b and not (kind == "resume" and b in has_family):
            edges.append({"from": rid(a), "to": rid(b), "kind": kind})
    for p in pipelines:
        del p["newest"]
    return {"nodes": nodes, "edges": edges, "pipelines": pipelines,
            "cut": {"left_out": len(chosen) - len(kept), "cycles": cycles}}


# --- B7: launched runs (core/agents/launcher.py; the cost rule core/agents/cost_rate.py) ----------------------------------------
# The collector's launcher owns the runs and their live status (/launch/list); the store holds its content-free facts
# (run.launched, launch.stop_requested, launch.ended), which this view keeps per launch for the run detail and the cost
# rule. Everything served is re-checked here against fixed patterns, like every other answer.
import re  # noqa: E402  (B7: kept in this block)
from . import cost_rate as cost_rate_mod  # noqa: E402

MAX_LAUNCHES_KEPT = 500  # launches this view remembers (the oldest go first)
MAX_LAUNCHES_SERVED = 50
LAUNCH_STATUSES = ("starting", "running", "stopping", "ended")
BREAKAWAY_STATES = ("not in a job", "silent", "allowed", "not allowed")
LAUNCH_SETTINGS_TTL_S = 5.0
COST_DEFAULT_PER_HOUR = 30.0


def b7_launch_settings(store: Path | None) -> dict:
    """AgentsConfig's B7 field: the collector's launch settings file (agents-launch.json, next to the store), read only."""
    from . import launcher
    if store is None:
        return {}
    path = store.parent / launcher.SETTINGS_FILE
    return {"load_launch_settings": lambda: launcher.load_settings(path)}


def b7_feed(state: _State, run_id: str, etype: str, data: Mapping, ts: str) -> None:
    if etype in schema.REQUEST_TYPES:  # B8c: a launch request's history (the launcher serves the open ones): no launch item
        return
    launch_id = data.get("launch_id")
    if not isinstance(launch_id, str) or not schema.UUID_RX.fullmatch(launch_id):
        state.skipped += 1
        return
    item = state.launches.get(launch_id)
    if item is None:
        if len(state.launches) >= MAX_LAUNCHES_KEPT:
            oldest = min(state.launches.values(), key=lambda i: i["launched_at"] or "")
            state.launches.pop(oldest["launch_id"], None)
            if state.launch_of.get(oldest["run_id"]) == oldest["launch_id"]:
                state.launch_of.pop(oldest["run_id"], None)
        item = state.launches[launch_id] = {"launch_id": launch_id, "run_id": None, "launched_at": None, "data": {},
                                            "stop_by": None, "ended": None, "ended_at": None,
                                            "verdict": None, "fix": None}  # B8a: the agent's claims
    if etype == "run.launched":
        item.update(run_id=run_id, launched_at=ts, data=dict(data))
        current = state.launches.get(state.launch_of.get(run_id))
        if current is None or (current["launched_at"] or "") <= ts:
            state.launch_of[run_id] = launch_id
    elif etype == "launch.stop_requested":
        item["stop_by"] = data.get("by")
    elif etype == "launch.ended":
        item.update(ended=dict(data), ended_at=ts)
        if run_id != item["run_id"]:
            state.launch_of.setdefault(run_id, launch_id)  # a resume that forked: the new session's run names it too
    elif etype == "review.verdict":  # B8a: a reviewer's verdict (the agent's claim)
        item["verdict"] = dict(data)
    elif etype == "fix.reported":  # B8a: a fix round's counts (the agent's claim)
        item["fix"] = dict(data)
    elif etype == "checks.command":  # B8b: one command of a stage-end-checks launch
        commands = item.setdefault("commands", {})
        if isinstance(data.get("index"), int) and (data["index"] in commands or len(commands) < 16):
            commands[data["index"]] = dict(data)
    elif etype == "job.result":  # C2: the collector restart's result, as the next collector read it
        item["restart"] = {"state": "done", "word": data.get("word"), "seconds": data.get("seconds")}


def _cost_threshold(view: AgentsView) -> float:
    """The cost-rate threshold ($/h) from the launch settings file, read at most every LAUNCH_SETTINGS_TTL_S."""
    cached = getattr(view, "_b7_cost", None)
    now = view.mono()
    if cached is not None and now - cached[0] < LAUNCH_SETTINGS_TTL_S:
        return cached[1]
    value = COST_DEFAULT_PER_HOUR
    loader = getattr(view, "load_launch_settings", None)
    if loader is not None:
        try:
            found = loader().cost_per_hour
            if isinstance(found, (int, float)) and not isinstance(found, bool) and found > 0:
                value = float(found)
        except Exception:  # noqa: BLE001 - an unreadable file is the default threshold
            pass
    view._b7_cost = (now, value)
    return value


def _running_launches(state: _State) -> dict[str, str]:
    """Launched runs without a launch.ended: run id -> its launch's source ts."""
    out: dict[str, str] = {}
    for item in state.launches.values():
        if item["run_id"] and item["launched_at"] and item["ended"] is None:
            if item["launched_at"] >= out.get(item["run_id"], ""):
                out[item["run_id"]] = item["launched_at"]
    return out


def _launch_owner(state: _State, runs) -> dict[str, str]:
    owner = {run_id: run_id for run_id in runs}
    for run_id, meta in state.meta.items():
        parent = meta.get("parent")
        if parent in owner and run_id not in owner:
            owner[run_id] = owner[parent]
    return owner


def _usage_rows(state: _State, owner: Mapping[str, str]):
    for u in state.usage:
        if u.run_id in owner:
            try:
                yield pj._parse_ts(u.ts), u.run_id, u.cost
            except ValueError:
                continue


def b7_cost_alerts(view: AgentsView, state: _State, now: datetime, level: str) -> list[dict]:
    launched = _running_launches(state)
    if not launched:
        return []
    owner = _launch_owner(state, launched)
    found = cost_rate_mod.over(_usage_rows(state, owner), owner, launched, now.timestamp(), _cost_threshold(view))
    return [alert_view(view, state, alerts.cost_alert(item.run_id, item.launched_at), level) for item in found]


def _denied_view(value) -> dict:
    if not isinstance(value, Mapping):
        return {}
    out: dict[str, int] = {}
    for name, count in list(value.items())[:64]:
        if type(count) is not int or not 0 < count <= 10 ** 6 or not isinstance(name, str):
            continue
        key = name if name in schema.BUILTIN_TOOLS else "other"
        out[key] = out.get(key, 0) + count
    return out


def _num_or_none(value, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not 0 <= value <= hi:
        return None
    return value


def b7_launch_of(state: _State, run_id: str, level: str) -> dict | None:
    """The run detail's `launch`: the facts of the newest launch on this run, or None (not an owned run)."""
    item = state.launches.get(state.launch_of.get(run_id))
    if item is None or not item["data"]:
        return None
    data, ended = item["data"], item["ended"] or {}
    params = data.get("params") if isinstance(data.get("params"), Mapping) else {}
    return {
        "launch_id": item["launch_id"],
        "template_id": _rx(data.get("template_id"), schema.TEMPLATE_ID_RX),
        "template_version": _rx(data.get("template_version"), schema.SHA256_HEX_RX),
        "launched_at": _ts_or_none(item["launched_at"]),
        "ended_at": _ts_or_none(item["ended_at"]),
        "status": "ended" if item["ended"] is not None else ("stopping" if item["stop_by"] else "running"),
        "stop_by": _enum(item["stop_by"], schema.STOP_BY),
        "outcome": _enum(ended.get("outcome"), schema.OUTCOME) if ended else None,
        "end_reason": _enum(ended.get("end_reason"), schema.END_REASON) if ended else None,
        "num_turns": _num_or_none(ended.get("num_turns"), 10 ** 6) if type(ended.get("num_turns")) is int else None,
        "total_cost_usd": _num_or_none(ended.get("total_cost_usd"), 10 ** 6),
        "duration_ms": ended.get("duration_ms") if type(ended.get("duration_ms")) is int
        and 0 <= ended["duration_ms"] <= 10 ** 12 else None,
        "is_error": ended.get("is_error") if type(ended.get("is_error")) is bool else None,
        "subtype": _enum(ended.get("subtype"), schema.RESULT_SUBTYPE),
        "denied": _denied_view(ended.get("denied")),
        "report_path": None if mask_full(level) else _rx(ended.get("report_path"), schema.REL_PATH_RX),
        "report_exists": ended.get("report_exists") if type(ended.get("report_exists")) is bool else None,
        "base_commit": _rx(data.get("base_commit"), schema.COMMIT_RX),
        "permission_mode": _enum(data.get("permission_mode"), schema.PERMISSION_MODE),
        "max_turns": data.get("max_turns") if type(data.get("max_turns")) is int else None,
        "may_run_commands": data.get("may_run_commands") is True,
        "resumed_from_launch": _rx(data.get("resumed_from_launch"), schema.UUID_RX),
        "fix_round": data.get("fix_round") if type(data.get("fix_round")) is int else 0,
        "brief_path": None if mask_full(level) else _rx(params.get("brief_path"), schema.BRIEF_PATH_RX),
        "slot": params.get("slot") if type(params.get("slot")) is int and 1 <= params["slot"] <= 9 else None,
        **b8a_pipeline_facts(data, ended, item.get("verdict") or {}, item.get("fix") or {}),
        **b8b_launch_facts(item),
        # C5b (C1b's follow-up b): a saved job's run: its id, env, where its code came from and its typed params
        "job": ({"id": _rx(data.get("template_id"), schema.TEMPLATE_ID_RX), "env": data["job"]["env"],
                 "where": data["job"]["where"], "params": dict(data["job"]["params"])}
                if schema._job_launch(data.get("job")) else None),
    }


# --- B8a: pipelines (core/agents/launcher.py; docs/briefs/s4-b8-templates.md B8a) ------------------------------------------
def _findings_view(value) -> dict | None:
    return {k: value[k] for k in ("high", "medium", "low")} if schema._findings(value) else None


def _count_view(value):
    return value if type(value) is int and 0 <= value <= schema.MAX_FINDINGS else None


def b8a_pipeline_facts(data: Mapping, ended: Mapping, verdict: Mapping, fix: Mapping) -> dict:
    """The run detail's pipeline facts: ids, the step, the commits, and the agent's claims (numbers and enums only)."""
    return {
        "pipeline_id": _rx(data.get("pipeline_id"), schema.UUID_RX),
        "step": _rx(data.get("step"), schema.TEMPLATE_ID_RX),
        "parent_launch": _rx(data.get("parent_launch"), schema.UUID_RX),
        "diff_base": _rx(data.get("diff_base"), schema.COMMIT_RX),
        "snapshot_commit": _rx(ended.get("snapshot_commit"), schema.COMMIT_RX),
        "verdict": _enum(verdict.get("verdict"), schema.VERDICT),
        "findings": _findings_view(verdict.get("findings")),
        "fix_status": _enum(fix.get("status"), schema.FIX_STATUS),
        "fixed": _count_view(fix.get("fixed")),
        "skipped": _count_view(fix.get("skipped")),
    }


def _launch_settings_view(view: AgentsView, level: str) -> dict:
    from . import launcher
    loader = getattr(view, "load_launch_settings", None)
    try:
        settings = loader() if loader is not None else launcher.LaunchSettings()
    except Exception:  # noqa: BLE001
        settings = launcher.LaunchSettings(status="invalid")
    if not isinstance(settings, launcher.LaunchSettings):
        settings = launcher.LaunchSettings(status="invalid")
    names = not mask_names(level)
    repos = [{"id": r.id, "name": r.name if names and agents_settings.clean_label(r.name) == r.name else None,
              "path": r.path if level == "off" and not redact.contains_secret(r.path) else None}
             for r in settings.repos if agents_settings.valid_project_hash(r.id)]
    ref = settings.template_ref
    return {"status": settings.status, "max_runs": settings.max_runs, "wall_s": settings.wall_s,
            "cost_per_hour": settings.cost_per_hour,
            "template_ref": ref if isinstance(ref, str) and launcher.REF_RX.fullmatch(ref) else None,
            "repos": repos, "requests": settings.requests is True,  # B8c: the file's switch (requests_on: approved too)
            # B8c second review L5: the last Hello approval still allows requests, so an "off" in the file is not locked
            # (a hand edit could turn it back on without Hello) until the next Hello-approved change re-signs without it
            "requests_in_approval": settings.approved is not None and isinstance(settings.approved.doc, dict)
            and settings.approved.doc.get("requests") is True,
            "bounds": {"max_runs": [launcher.MAX_RUNS_MIN, launcher.MAX_RUNS_MAX],
                       "wall_s": [launcher.WALL_MIN_S, launcher.WALL_MAX_S],
                       "cost_per_hour": [launcher.COST_MIN, launcher.COST_MAX], "repos": launcher.MAX_REPOS}}


def _launch_item(raw: Mapping, level: str, names: dict, costs: dict, rates: dict) -> dict | None:
    launch_id = _rx(raw.get("launch_id"), schema.UUID_RX)
    run_id = _rx(raw.get("run_id"), schema.UUID_RX)
    if launch_id is None or run_id is None:
        return None
    status = _enum(raw.get("status"), LAUNCH_STATUSES, "ended")
    repo = raw.get("repo") if agents_settings.valid_project_hash(raw.get("repo")) else None
    final = _num_or_none(raw.get("total_cost_usd"), 10 ** 6)
    estimate = costs.get(run_id)
    return {
        "launch_id": launch_id, "run_id": run_id,
        "template_id": _rx(raw.get("template_id"), schema.TEMPLATE_ID_RX),
        "template_version": _rx(raw.get("template_version"), schema.SHA256_HEX_RX),
        "status": status, "stop_by": _enum(raw.get("stop_by"), schema.STOP_BY),
        "started_at": _ts_or_none(raw.get("started_at")), "ended_at": _ts_or_none(raw.get("ended_at")),
        "elapsed_s": _num_or_none(raw.get("elapsed_s"), 10 ** 7) or 0.0,
        "wall_s": raw.get("wall_s") if type(raw.get("wall_s")) is int and 0 < raw["wall_s"] <= 86_400 else None,
        "outcome": _enum(raw.get("outcome"), schema.OUTCOME), "end_reason": _enum(raw.get("end_reason"), schema.END_REASON),
        "repo": repo, "repo_name": names.get(repo),
        "base_commit": _rx(raw.get("base_commit"), schema.COMMIT_RX),
        "model": None if mask_full(level) else _model(raw.get("model")),
        "permission_mode": _enum(raw.get("permission_mode"), schema.PERMISSION_MODE),
        "may_run_commands": raw.get("may_run_commands") is True,
        "resumed_from_launch": _rx(raw.get("resumed_from_launch"), schema.UUID_RX),
        "fix_round": raw.get("fix_round") if type(raw.get("fix_round")) is int and 0 <= raw["fix_round"] <= 100 else 0,
        "report_path": None if mask_full(level) else _rx(raw.get("report_path"), schema.REL_PATH_RX),
        "report_exists": raw.get("report_exists") if type(raw.get("report_exists")) is bool else None,
        "num_turns": raw.get("num_turns") if type(raw.get("num_turns")) is int and raw["num_turns"] >= 0 else None,
        "cost_usd": round(final, 6) if final is not None else (round(estimate, 6) if estimate is not None else None),
        "cost_basis": "reported" if final is not None else ("estimated" if estimate is not None else "unknown"),
        "cost_rate_per_hour": round(rates[run_id], 4) if status != "ended" and run_id in rates else None,
        "denied": _denied_view(raw.get("denied")),
        **b8a_pipeline_facts(raw, raw, {"verdict": raw.get("verdict"), "findings": raw.get("findings")},
                             {"status": raw.get("fix_status"), "fixed": raw.get("fixed"), "skipped": raw.get("skipped")}),
        "next": _next_view(raw.get("next")),
        # B8b: a script launch (the stage-end checks): its kind, the checks verdict and each command's facts
        "kind": _enum(raw.get("kind"), schema.LAUNCH_KIND, "agent"),
        "checks_passed": raw.get("checks_passed") if type(raw.get("checks_passed")) is bool else None,
        "commands": _commands_view(raw.get("commands")),
        "job": c1a_job_view(raw.get("job")),  # C1a: a saved job's env, params and summary (re-checked; else None)
        "restart": c2_restart_view(raw.get("restart")),  # C2: the collector restart's state and result
    }


def c1a_job_view(value) -> dict | None:
    """C1a: a launch's job facts as served, every field re-checked against the schema's job shapes; anything off: None."""
    if not isinstance(value, Mapping) or _rx(value.get("id"), schema.TEMPLATE_ID_RX) is None \
            or not schema._job_launch({k: value.get(k) for k in ("env", "where", "params")}):
        return None
    summary = value.get("summary")
    return {"id": value["id"], "env": value["env"], "where": value["where"], "params": dict(value["params"]),
            "summary": dict(summary) if summary is not None and schema._job_summary(summary) else None,
            "summary_state": _enum(value.get("summary_state"), schema.JOB_SUMMARY_STATE),
            # 5.3 E2b item 4: the job's own limit, its commands' computed timeouts (jobs.timeouts, summed at launch), so a
            # running row reads "of 1h 5m" for a 60-minute soak, not the 2 h launch cap (wall_s); None when not known
            "limit_s": value.get("limit_s") if type(value.get("limit_s")) is int and 0 < value["limit_s"] <= 86_400
            else None}


C2_SPECIAL = "collector-restart"  # (jobs.SPECIAL_RESTART)
C2_RESTART_STATES = ("starting", "handed", "done", "ended")


def c2_restart_view(value) -> dict | None:
    """C2: the collector restart's facts as served (the same at every privacy level: a state, a fixed word and a whole
    number of seconds, nothing else), each re-checked; anything off: None."""
    if not isinstance(value, Mapping):
        return None
    word, seconds = value.get("word"), value.get("seconds")
    return {"state": _enum(value.get("state"), C2_RESTART_STATES),
            "word": _enum(word, schema.RESTART_WORD),
            "seconds": seconds if type(seconds) is int and 0 <= seconds <= 3600 else None}


def c1a_job_options(raw) -> list:
    """C1a: the saved jobs the options list (the dashboard's own launch repo only), each re-checked field by field."""
    out = []
    for j in raw[:32] if isinstance(raw, list) else []:
        if isinstance(j, Mapping) and j.get("special") is not None:  # C2: the collector restart (no params, no code)
            if j.get("special") == C2_SPECIAL and j.get("where") == "special" and j.get("env") == "real" \
                    and j.get("params") == [] and _rx(j.get("id"), schema.TEMPLATE_ID_RX) is not None \
                    and isinstance(j.get("title"), str) and LABEL_TITLE_RX.fullmatch(j["title"]) \
                    and _rx(j.get("version"), schema.SHA256_HEX_RX) is not None:
                out.append({"id": j["id"], "title": j["title"], "version": j["version"], "env": "real",
                            "where": "special", "special": C2_SPECIAL, "params": []})
            continue
        if not isinstance(j, Mapping) or _rx(j.get("id"), schema.TEMPLATE_ID_RX) is None \
                or not isinstance(j.get("title"), str) or not LABEL_TITLE_RX.fullmatch(j["title"]) \
                or _rx(j.get("version"), schema.SHA256_HEX_RX) is None or j.get("env") not in schema.JOB_ENV \
                or j.get("where") not in schema.JOB_WHERE or not isinstance(j.get("params"), list) \
                or len(j["params"]) > 8:
            continue
        params = [p for p in (_c1a_param_view(p) for p in j["params"]) if p is not None]
        if len(params) != len(j["params"]):
            continue
        out.append({"id": j["id"], "title": j["title"], "version": j["version"], "env": j["env"],
                    "where": j["where"], "params": params})
    return out


def _c1a_param_view(p) -> dict | None:
    if not isinstance(p, Mapping) or _rx(p.get("name"), schema.JOB_PARAM_NAME_RX) is None:
        return None
    kind = p.get("type")
    view = {"name": p["name"], "type": kind}
    if kind == "int":
        lo, hi, default = p.get("min"), p.get("max"), p.get("default")
        if not all(type(v) is int and 0 <= v <= 1_000_000 for v in (lo, hi, default)) or not lo <= default <= hi:
            return None
        view.update(min=lo, max=hi, default=default)
    elif kind == "choice":
        choices = p.get("choices")
        if not isinstance(choices, list) or not 1 <= len(choices) <= 16 or not all(
                isinstance(c, str) and schema.JOB_LABEL_RX.fullmatch(c) for c in choices) or p.get("default") not in choices:
            return None
        view.update(choices=list(choices), default=p["default"])
    elif kind == "bool":
        if type(p.get("default")) is not bool:
            return None
        view["default"] = p["default"]
    elif kind == "commit":
        choices = p.get("choices")
        if not isinstance(choices, list) or len(choices) > 60 or not all(
                isinstance(c, str) and schema.COMMIT_RX.fullmatch(c) for c in choices):
            return None
        view["choices"] = list(choices)
        info = p.get("choice_info")  # C5b (C1b's follow-up c): {commit, age_s, subject} per choice, in the same order
        if isinstance(info, list) and len(info) == len(choices):
            view["choice_info"] = [_choice_info(i, c) for i, c in zip(info, choices)]
    elif kind != "app_port":
        return None
    return view


CHOICE_SUBJECT_RX = re.compile(r"^[\x20-\x7e]{1,80}$")


def _choice_info(value, commit: str) -> dict:
    """C5b: one commit choice's age and (privacy off only: the collector sends null otherwise) its subject, re-checked."""
    value = value if isinstance(value, Mapping) else {}
    age = value.get("age_s")
    subject = value.get("subject")
    return {"commit": commit,
            "age_s": age if type(age) is int and 0 <= age <= 10 ** 10 and value.get("commit") == commit else None,
            "subject": subject if isinstance(subject, str) and CHOICE_SUBJECT_RX.fullmatch(subject)
            and value.get("commit") == commit and not redact.contains_secret(subject) else None}


B8A_NEXT_STEPS = ("second-reviewer", "fix-round", "stage-end-checks")


def _next_view(value) -> dict | None:
    """B8a: the step "Next step" pre-fills (a template id and the launch it follows), re-checked; else None."""
    if not isinstance(value, Mapping) or set(value) != {"template_id", "parent_launch"} \
            or value.get("template_id") not in B8A_NEXT_STEPS or _rx(value.get("parent_launch"), schema.UUID_RX) is None:
        return None
    return {"template_id": value["template_id"], "parent_launch": value["parent_launch"]}


def launches(view: AgentsView, level: str, answer: "CollectorAnswer | None", now: datetime | None = None) -> dict:
    """GET /api/agents/launches: the launcher's runs (from the collector, verified), the launch settings (from the file,
    read only), and the estimated cost so far of each run (this view's usage). Collector down: no runs, and `collector`
    says so (the UI: the wall-clock limit is not enforced while it is down)."""
    level = privacy_level(level)
    now = now or view.clock()
    status = view.refresh()
    body = answer.body if answer is not None and answer.state == "ok" and isinstance(answer.body, dict) else None
    collector = "ok" if body is not None else ("down" if answer is None or answer.state == "down" else "unverified")
    if answer is not None and answer.state == "error" and isinstance(answer.body, dict) \
            and answer.body.get("error") == "launcher unavailable":
        collector = "no launcher"
    settings = _launch_settings_view(view, level)
    names = {r["id"]: r["name"] for r in settings["repos"]}
    raw_items = [x for x in (body.get("launches") if body and isinstance(body.get("launches"), list) else [])
                 if isinstance(x, Mapping)][:MAX_LAUNCHES_SERVED]
    with view._lock:
        state = view.state()
        runs = {x.get("run_id") for x in raw_items if isinstance(x.get("run_id"), str)}
        owner = _launch_owner(state, runs)
        costs: dict[str, float] = {}
        for _ts, run_id, cost in _usage_rows(state, owner):
            if cost is not None:
                costs[owner[run_id]] = costs.get(owner[run_id], 0.0) + cost
        rates = cost_rate_mod.rates(_usage_rows(state, owner), owner, now.timestamp())
        asks = b8c_request_items(body, level, names, state)  # B8c: the open launch requests (the claim looked up here)
    items = [i for i in (_launch_item(x, level, names, costs, rates) for x in raw_items) if i is not None]
    running = body.get("running") if body and type(body.get("running")) is int and body["running"] >= 0 else 0
    breakaway = _enum(body.get("breakaway"), BREAKAWAY_STATES) if body else None
    return {"store": "ok" if status["present"] else "absent", "privacy": level, "generated_at": to_ts(now),
            "collector": collector, "presence": bool(body.get("presence")) if body else False,
            "breakaway": breakaway, "running": running, "settings": settings, "launches": items,
            # B8a H1: whether the settings in force carry a valid Hello proof (unknown while the collector is down)
            "settings_approved": body.get("settings_approved") is True if body else None,
            "settings_alert": body.get("settings_alert") is True if body else False,
            # B8c: requests count as on only when the settings file and its Hello approval both say so
            "requests": asks, "requests_on": body.get("requests_on") is True if body else False}


# what server.py forwards: the shapes only (the collector checks every value again, and is the only writer)
LAUNCH_ERROR_RX = re.compile(r"[a-z][a-z ]{0,39}")
LAUNCH_MESSAGE_RX = re.compile(r"[A-Za-z0-9 _.,:;'()/>$&-]{1,200}")  # (B8b: "&", Settings -> Launch & approvals)
SUMMARY_RX = re.compile(r"[\x20-\x7e]{1,300}(?:\n[\x20-\x7e]{1,300}){0,199}")  # one rule per line (B8a: safety rules too)


def launch_request(action: str, value) -> dict | None:
    """The body server.py forwards for one launch action, or None (400). Only top-level shapes are checked here."""
    if not isinstance(value, dict):
        return None
    if action == "prepare":
        from . import launcher
        if "request_id" in value:  # B8c (Draft 2 H6): a request's launch is exactly {request_id, privacy}
            return value if set(value) <= launcher.REQUEST_PREPARE_KEYS and isinstance(value["request_id"], str) \
                else None
        if "job_id" in value:  # C1a: a saved job (its own keys: no template, model, base, resume or parent)
            return value if not set(value) - launcher.JOB_PREPARE_KEYS and launcher.JOB_PREPARE_REQUIRED <= set(value) \
                and isinstance(value.get("params"), dict) and len(value["params"]) <= 8 else None
        required = launcher.PREPARE_REQUIRED - ({"model"} if value.get("template_id") == launcher.CHECKS else set())
        if set(value) - launcher.PREPARE_KEYS or not required <= set(value):  # (B8b: a script runs no model)
            return None
        if not isinstance(value.get("params"), dict) or len(value["params"]) > 8:
            return None
        return value
    if action == "commit":
        return value if set(value) == {"launch_id", "nonce", "signature"} and all(
            isinstance(v, str) for v in value.values()) else None
    if action == "stop":
        return value if set(value) == {"launch_id"} and isinstance(value["launch_id"], str) else None
    if action == "settings":
        return value if len(value) == 1 else None
    if action == "options":  # B8a M4
        return value if "repo" in value and set(value) <= {"repo", "privacy", "base"} else None
    if action == "settings_prepare":  # B8a H2
        return value if "change" in value and set(value) <= {"change", "privacy"} \
            and isinstance(value["change"], dict) and len(value["change"]) == 1 else None
    if action == "settings_commit":
        return value if set(value) == {"change_id", "nonce", "signature"} and all(
            isinstance(v, str) for v in value.values()) else None
    if action == "requests_dismiss":  # B8c: one request, or all of them (no Hello: it only takes something away)
        return value if (set(value) == {"all"} and value["all"] is True) or (set(value) == {"request_id"} and isinstance(value["request_id"], str)
                                                   and schema.UUID_RX.fullmatch(value["request_id"])) else None
    return None


def launch_reply(answer: "CollectorAnswer", action: str) -> tuple[int, dict]:
    """The collector's answer to a launch action as server.py serves it: a verified success re-shaped field by field, a
    verified refusal with its status, fixed error code and fixed message; anything else a 502/503."""
    if answer.state == "down":
        return 503, {"detail": {"message": "the collector is not running", "error": "collector down"}}
    if answer.state == "error" and isinstance(answer.body, dict):
        error, message = answer.body.get("error"), answer.body.get("message")
        error = error if isinstance(error, str) and LAUNCH_ERROR_RX.fullmatch(error) else "refused"
        message = message if isinstance(message, str) and LAUNCH_MESSAGE_RX.fullmatch(message) \
            else "The launcher refused the request."
        status = answer.status if answer.status in (400, 403, 404, 409, 500, 503) else 502
        return status, {"detail": {"message": message, "error": error}}
    body = answer.body if answer.state == "ok" and isinstance(answer.body, dict) else None
    if body is None or body.get("ok") is not True:
        return 502, {"detail": {"message": "the collector's answer could not be verified", "error": "collector unverified"}}
    if action == "prepare":
        summary = body.get("summary")
        # (the summary is built by the launcher from checked values only: a commit, labels, names from the template; a
        # 40-hex commit looks like a key to redact.contains_secret, so the check here is the shape: printable ASCII lines)
        if not isinstance(summary, str) or not SUMMARY_RX.fullmatch(summary) \
                or _rx(body.get("launch_id"), schema.UUID_RX) is None \
                or not isinstance(body.get("nonce"), str) or not re.fullmatch(r"[0-9a-f]{32}", body["nonce"]):
            return 502, {"detail": {"message": "the collector's answer could not be verified",
                                    "error": "collector unverified"}}
        return 200, {"ok": True, "launch_id": body["launch_id"], "nonce": body["nonce"], "summary": summary,
                     "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
                     "expires_in_s": _num_or_none(body.get("expires_in_s"), 3600),
                     "may_run_commands": body.get("may_run_commands") is True,
                     "presence": body.get("presence") is True}
    if action in ("commit", "stop"):
        return 200, {"ok": True, "launch_id": _rx(body.get("launch_id"), schema.UUID_RX),
                     "status": _enum(body.get("status"), LAUNCH_STATUSES, "starting"),
                     "run_id": _rx(body.get("run_id"), schema.UUID_RX)}
    if action == "options":
        return b8a_options_reply(body)
    if action == "requests_dismiss":  # B8c
        count = body.get("dismissed")
        return 200, {"ok": True, "dismissed": count if type(count) is int and 0 <= count <= 100 else 0}
    if action == "settings_prepare":
        summary = body.get("summary")
        if not isinstance(summary, str) or not SUMMARY_RX.fullmatch(summary) \
                or _rx(body.get("change_id"), schema.UUID_RX) is None \
                or not isinstance(body.get("nonce"), str) or not re.fullmatch(r"[0-9a-f]{32}", body["nonce"]) \
                or _rx(body.get("doc_sha256"), schema.SHA256_HEX_RX) is None \
                or summary.rsplit("\n", 1)[-1] != f"Settings digest: {body['doc_sha256']}":  # review M4: what is signed
            return 502, {"detail": {"message": "the collector's answer could not be verified",
                                    "error": "collector unverified"}}
        return 200, {"ok": True, "change_id": body["change_id"], "nonce": body["nonce"], "summary": summary,
                     "doc_sha256": body["doc_sha256"], "expires_in_s": _num_or_none(body.get("expires_in_s"), 3600),
                     "presence": body.get("presence") is True}
    return 200, {"ok": True}


# --- C5b: the improvement loops (core/agents/loop_wiring.py; docs/briefs/s5-c5b-report.md "API") --------------------------
# server.py checks top-level shapes and forwards; the collector's loop wiring checks every value and is the only code that
# starts, decides or stops anything. Answers are re-checked here before they are served.
LOOP_ACTIONS = {"list": "list", "detail": "detail", "options": "options", "pin": "pin", "prepare": "prepare",
                "commit": "commit", "card_prepare": "card/prepare", "card_commit": "card/commit", "stop": "stop",
                "lineage": "lineage", "timeline": "timeline",  # 5.2 D1: the two read routes (U1, U3)
                # 5.2 D3: a go-live, revert or shadow start (each its own Hello purpose), and ending a shadow early
                "promote_prepare": "promote/prepare", "promote_commit": "promote/commit", "shadow_stop": "shadow/stop",
                # 5.2 D4: what the user did next after one piece of advice (a fixed word; app-signed, no Hello)
                "next_action": "next-action",
                # 5.2 D5: an A/B of two versions (Hello under mc-ab-v1), and ending one early (no Hello)
                "ab_prepare": "ab/prepare", "ab_commit": "ab/commit", "ab_stop": "ab/stop"}
LOOP_AB_PURPOSE = "mc-ab-v1"  # 5.2 D5 (presence.AB)
LOOP_AB_SPLITS = ("dev", "holdout")  # loop_gates.AB_SPLITS
LOOP_AB_ID_RX = re.compile(r"^[0-9a-f]{16}$")  # lineage.AB_ID
LOOP_ADVICE_ID_RX = re.compile(r"^[0-9a-f]{16}$")  # 5.2 D4: loop_runner.ADVICE_ID_RX
LOOP_NEXT_ACTIONS = ("changed_input", "changed_data", "changed_task", "ran_again", "stopped", "nothing")  # loop_gates'
LOOP_VERSION_ID_RX = re.compile(r"^[0-9a-f]{40}:(?:[0-9a-f]{64}|none)$")  # 5.2 D3: a lineage id (commit:tree)
LOOP_PROMOTE_ACTIONS = ("go_live", "revert", "shadow")
LOOP_CARD_PURPOSE = "mc-card-v1"
LOOP_PROMOTE_PURPOSE = {"go_live": "mc-golive-v1", "revert": "mc-revert-v1", "shadow": "mc-shadow-v1"}
LOOP_REPO_RX = re.compile(r"^h:[0-9a-f]{16}$")  # a launch repo id (the wiring's agents_hash)
LOOP_MAX_ANSWER = 4 * 1024 * 1024  # a loop's detail holds its feed and cards: up to 4 MiB (other routes keep 64 KiB)
LOOP_RUN_ID_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")  # the frontend's LOOP_RUN_ID_RX (a uuid4 in practice)
LOOP_CARD_ID_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}:card[0-9]{1,7}$")
LOOP_PRIVACY = ("off", "semi", "full")
LOOP_PREPARE_KEYS = frozenset({"repo", "pin", "iterations", "best_of", "cost_cap_usd", "plateau", "models", "privacy",
                               "repeats", "start"})  # RG: repeats and S5's start are optional (the wiring checks them)
LOOP_TEXT_RX = re.compile(r"^[^\x00-\x1f\x7f]{0,600}$")
LOOP_KEY_RX = re.compile(r"^[a-z_][a-z0-9_]{0,39}$")
LOOP_MAX_DEPTH = 8
LOOP_MAX_ITEMS = 20000
# S5 item 2's card diff (privacy off only): git's own text of harness/, cut by the wiring at 400 lines or 32 KiB. It is the
# one multi-line string a loop answer carries, so it is checked on its own: tabs and line breaks allowed, no other control
# characters, at most the frontend's 32 * 1024 characters. Everywhere else LOOP_TEXT_RX holds.
LOOP_PATCH_MAX = 32 * 1024
LOOP_PATCH_RX = re.compile(r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f]*$")


def _privacy_ok(value: Mapping) -> bool:
    return value.get("privacy", "full") in LOOP_PRIVACY


def loop_request(action: str, value) -> dict | None:
    """The body server.py forwards for one loop action, or None (400). Only shapes; the wiring checks every value."""
    if not isinstance(value, dict) or not _privacy_ok(value):
        return None
    run_ok = isinstance(value.get("run_id"), str) and LOOP_RUN_ID_RX.fullmatch(value["run_id"]) is not None
    if action == "list":
        return value if set(value) <= {"privacy"} else None
    if action == "detail":
        return value if set(value) <= {"run_id", "privacy"} and run_ok else None
    if action == "options":
        return value if set(value) <= {"privacy"} else None
    if action == "pin":
        return value if "repo" in value and set(value) <= {"repo", "commit", "privacy"} \
            and isinstance(value["repo"], str) and (value.get("commit") is None or (
                isinstance(value["commit"], str) and schema.COMMIT_RX.fullmatch(value["commit"]))) else None
    if action == "prepare":
        return value if LOOP_PREPARE_KEYS - {"privacy", "repeats", "start"} <= set(value) <= LOOP_PREPARE_KEYS \
            and isinstance(value["models"], dict) else None
    if action == "ab_prepare":  # 5.2 D5: two version ids and a split (the wiring checks every value)
        return value if {"repo", "a", "b", "split"} <= set(value) <= {"repo", "a", "b", "split", "privacy"} \
            and isinstance(value["repo"], str) and LOOP_REPO_RX.fullmatch(value["repo"]) \
            and all(isinstance(value[k], str) and LOOP_VERSION_ID_RX.fullmatch(value[k]) for k in ("a", "b")) \
            and value["a"] != value["b"] and value["split"] in LOOP_AB_SPLITS else None
    if action == "ab_stop":
        return value if set(value) == {"repo"} and isinstance(value["repo"], str) \
            and LOOP_REPO_RX.fullmatch(value["repo"]) else None
    if action in ("commit", "card_commit", "promote_commit", "ab_commit"):
        keys = {"launch_id" if action == "commit" else "prepare_id", "nonce", "signature"}
        return value if set(value) == keys and all(isinstance(v, str) for v in value.values()) else None
    if action == "promote_prepare":  # 5.2 D3
        return value if {"repo", "action", "target"} <= set(value) <= {"repo", "action", "target", "privacy"} \
            and isinstance(value["repo"], str) and LOOP_REPO_RX.fullmatch(value["repo"]) \
            and value["action"] in LOOP_PROMOTE_ACTIONS and isinstance(value["target"], str) \
            and LOOP_VERSION_ID_RX.fullmatch(value["target"]) else None
    if action == "shadow_stop":
        return value if set(value) == {"repo"} and isinstance(value["repo"], str) \
            and LOOP_REPO_RX.fullmatch(value["repo"]) else None
    if action == "card_prepare":
        return value if {"run_id", "card_id", "decision"} <= set(value) <= {"run_id", "card_id", "decision", "privacy"} \
            and run_ok and isinstance(value["card_id"], str) and LOOP_CARD_ID_RX.fullmatch(value["card_id"]) \
            and value["decision"] in ("approve", "turn_down") else None
    if action == "stop":
        return value if set(value) == {"run_id"} and run_ok else None
    if action == "next_action":  # 5.2 D4: exactly these three, a fixed word (never free text)
        return value if set(value) == {"run_id", "advice_id", "action"} and run_ok \
            and isinstance(value["advice_id"], str) and LOOP_ADVICE_ID_RX.fullmatch(value["advice_id"]) \
            and value["action"] in LOOP_NEXT_ACTIONS else None
    if action == "lineage":  # 5.2 D1
        return value if set(value) <= {"repo", "privacy"} and isinstance(value.get("repo"), str) \
            and LOOP_REPO_RX.fullmatch(value["repo"]) else None
    if action == "timeline":
        return value if set(value) <= {"privacy"} else None
    return None


def _loop_json(value, depth: int = 0, budget: list | None = None):
    """A loop answer's data, re-checked as plain JSON: objects with short snake_case keys, lists, finite numbers, booleans,
    null and short strings without control characters (the runner's numbers, fixed labels and feed sentences). Raises
    ValueError on anything else."""
    budget = [0] if budget is None else budget
    budget[0] += 1
    if depth > LOOP_MAX_DEPTH or budget[0] > LOOP_MAX_ITEMS * 10:
        raise ValueError("too deep or too big")
    if value is None or type(value) is bool:
        return value
    if type(value) is int:
        if abs(value) > 10 ** 15:
            raise ValueError("number")
        return value
    if type(value) is float:
        if value != value or abs(value) > 1e15:
            raise ValueError("number")
        return value
    if isinstance(value, str):
        if not LOOP_TEXT_RX.fullmatch(value):
            raise ValueError("text")
        return value
    if isinstance(value, list):
        if len(value) > LOOP_MAX_ITEMS:
            raise ValueError("list")
        return [_loop_json(v, depth + 1, budget) for v in value]
    if isinstance(value, dict):
        if len(value) > 200:
            raise ValueError("object")
        out = {}
        for k, v in value.items():
            if not isinstance(k, str) or not (LOOP_KEY_RX.fullmatch(k) or (depth > 0 and LOOP_TEXT_RX.fullmatch(k)
                                                                             and len(k) <= 80)):
                raise ValueError("key")
            out[k] = _loop_json(v, depth + 1, budget)
        return out
    raise ValueError("type")


def _loop_detail_json(body):
    """`detail`'s re-check: _loop_json, except the cards' `patch.text` (the card and each superseded one), which is held
    to LOOP_PATCH_RX and LOOP_PATCH_MAX instead and put back after. Raises ValueError like _loop_json."""
    if not isinstance(body, dict):
        return _loop_json(body)
    shallow, held = dict(body), []

    def take(card, path):
        if not isinstance(card, dict) or not isinstance(card.get("patch"), dict):
            return card
        text = card["patch"].get("text")
        if not isinstance(text, str):
            return card
        if len(text) > LOOP_PATCH_MAX or not LOOP_PATCH_RX.fullmatch(text):
            raise ValueError("patch")
        held.append((path, text))
        return {**card, "patch": {**card["patch"], "text": ""}}

    if "card" in shallow:
        shallow["card"] = take(shallow["card"], ("card",))
    if isinstance(shallow.get("superseded"), list):
        shallow["superseded"] = [take(c, ("superseded", i)) for i, c in enumerate(shallow["superseded"])]
    out = _loop_json(shallow)
    for path, text in held:
        card = out[path[0]] if len(path) == 1 else out[path[0]][path[1]]
        card["patch"]["text"] = text
    return out


LOOP_STATE_NOTE_MAX = 600  # 5.3 FX1: the list's state_note (loop_wiring.STATE_UNREADABLE_LINE, about 290 chars)
LOOP_ROW_KEYS = ("run_id", "name", "goal", "noun_plural", "status", "stop_reason", "step", "iteration", "iterations",
                 "trying_version", "active_version", "pending_version", "spent_usd", "cost_cap_usd", "turndowns",
                 "crashes", "started_at")  # C9 fix round E-5: the run's start, epoch seconds


def _unverified() -> tuple[int, dict]:
    return 502, {"detail": {"message": "the collector's answer could not be verified", "error": "collector unverified"}}


def _summary_answer(body: Mapping, id_key: str, route: str = "") -> tuple[int, dict]:
    summary = body.get("summary")
    if not isinstance(summary, str) or not SUMMARY_RX.fullmatch(summary) or _rx(body.get(id_key), schema.UUID_RX) is None \
            or not isinstance(body.get("nonce"), str) or not re.fullmatch(r"[0-9a-f]{32}", body["nonce"]):
        return _unverified()
    out = {"ok": True, id_key: body[id_key], "nonce": body["nonce"], "summary": summary,
           "summary_sha256": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
           "expires_in_s": _num_or_none(body.get("expires_in_s"), 3600), "presence": body.get("presence") is True}
    if id_key == "launch_id":
        out["may_run_commands"] = body.get("may_run_commands") is True
    # 5.2 D3: the Hello purpose the collector issued the nonce under; the webview signs with it. Only the purpose that
    # belongs to the route (and, for a promotion, to its action) is passed on, and an answer without its own is refused.
    # (5.2 FX2, D9 S-L1: every collector is 5.2 now, so a card's answer without mc-card-v1 is refused too: the 5.1
    # fallback let a steered answer get a launch-purpose approval signed under the "approve card" prompt.)
    if route == "card_prepare":
        if body.get("purpose") != LOOP_CARD_PURPOSE:
            return _unverified()
        out["purpose"] = LOOP_CARD_PURPOSE
    elif route == "promote_prepare":
        action = body.get("action")
        if action not in LOOP_PROMOTE_ACTIONS or body.get("purpose") != LOOP_PROMOTE_PURPOSE[action]:
            return _unverified()
        out["purpose"], out["action"] = body["purpose"], action
    elif route == "ab_prepare":  # 5.2 D5: an A/B's answer must name its own purpose
        if body.get("purpose") != LOOP_AB_PURPOSE:
            return _unverified()
        out["purpose"] = LOOP_AB_PURPOSE
    return 200, out


def loop_reply(answer: "CollectorAnswer", action: str) -> tuple[int, dict]:
    """The collector's answer to a loop action as server.py serves it (launch_reply's rules for refusals and failures)."""
    if answer.state != "ok":
        return launch_reply(answer, action)
    body = answer.body if isinstance(answer.body, dict) else None
    if body is None or body.get("ok") is not True:
        return _unverified()
    try:
        if action in ("prepare", "card_prepare", "promote_prepare", "ab_prepare"):
            return _summary_answer(body, "launch_id" if action == "prepare" else "prepare_id", action)
        if action in ("ab_commit", "ab_stop"):  # 5.2 D5
            out = {"ok": True, "repo": _rx(body.get("repo"), LOOP_REPO_RX),
                   "status": "running" if action == "ab_commit" else "ended_early"}
            if action == "ab_commit":
                out["ab_id"] = _rx(body.get("ab_id"), LOOP_AB_ID_RX)
            return 200, out
        if action == "promote_commit":  # 5.2 D3
            active = body.get("active")
            return 200, {"ok": True, "action": _enum(body.get("action"), LOOP_PROMOTE_ACTIONS, "go_live"),
                         "target": _rx(body.get("target"), LOOP_VERSION_ID_RX),
                         "active": active if isinstance(active, str) and LOOP_VERSION_ID_RX.fullmatch(active) else None,
                         "ref": _enum(body.get("ref"), ("ok", "differs", "unknown"), "unknown")}
        if action == "shadow_stop":
            return 200, {"ok": True, "repo": _rx(body.get("repo"), LOOP_REPO_RX), "status": "ended_early"}
        if action == "next_action":  # 5.2 D4
            if body.get("action") not in LOOP_NEXT_ACTIONS:
                return _unverified()
            return 200, {"ok": True, "run_id": _rx(body.get("run_id"), LOOP_RUN_ID_RX),
                         "advice_id": _rx(body.get("advice_id"), LOOP_ADVICE_ID_RX), "action": body["action"]}
        if action == "list":
            rows = body.get("loops")
            if not isinstance(rows, list) or len(rows) > 200:
                return _unverified()
            clean = [_loop_json(r) for r in rows]
            if any(not isinstance(r, dict) or set(r) != set(LOOP_ROW_KEYS)
                   or not LOOP_RUN_ID_RX.fullmatch(str(r.get("run_id"))) for r in clean):
                return _unverified()
            note = body.get("state_note")  # 5.3 FX1: the loop state file can't be read (the wiring's one sentence)
            if note is not None and (not isinstance(note, str) or not note or len(note) > LOOP_STATE_NOTE_MAX):
                return _unverified()
            return 200, {"loops": clean, "state_note": note}
        if action == "commit":
            return 200, {"ok": True, "launch_id": _rx(body.get("launch_id"), schema.UUID_RX),
                         "run_id": _rx(body.get("run_id"), schema.UUID_RX), "status": "starting"}
        if action == "card_commit":
            mirror = body.get("ref_mirror")
            active = body.get("active_version")
            return 200, {"ok": True, "run_id": _rx(body.get("run_id"), LOOP_RUN_ID_RX),
                         "card_id": _rx(body.get("card_id"), LOOP_CARD_ID_RX),
                         "decision": _enum(body.get("decision"), ("approve", "turn_down"), "turn_down"),
                         "active_version": active if type(active) is int and 0 <= active <= 999_999 else None,
                         "ref_mirror": _enum(mirror, ("ok", "differs", "unknown"), "unknown")}
        if action == "stop":
            return 200, {"ok": True, "run_id": _rx(body.get("run_id"), LOOP_RUN_ID_RX),
                         "status": _enum(body.get("status"), ("stopped", "stopping"), "stopped")}
        if action == "detail":  # as below, but the cards' diff text is checked on its own (S5 item 2)
            return 200, _loop_detail_json(body)
        if action in ("options", "pin", "lineage", "timeline"):  # numbers, labels and sentences the wiring
            # built: re-checked as data (D1's two routes: numbers, hashes and fixed labels only)
            return 200, _loop_json(body)
    except ValueError:
        return _unverified()
    return _unverified()


B8A_PARAMS = ("brief_path", "slot")
LABEL_TITLE_RX = re.compile(r"^[A-Za-z0-9 _.,()'-]{1,60}$")
MODEL_ID_RX = re.compile(r"^(?:claude-[a-z0-9.-]{1,60}|haiku|sonnet|opus)$")


def b8a_options_reply(body: Mapping) -> tuple[int, dict]:
    """B8a M4: the launch dialog's options as served: each template re-checked field by field (one that fails is left
    out), and the brief names (privacy off only; null otherwise) re-checked against the brief pattern."""
    templates = []
    for t in body.get("templates") if isinstance(body.get("templates"), list) else []:
        if not isinstance(t, Mapping) or _rx(t.get("id"), schema.TEMPLATE_ID_RX) is None \
                or not isinstance(t.get("title"), str) or not LABEL_TITLE_RX.fullmatch(t["title"]) \
                or _rx(t.get("version"), schema.SHA256_HEX_RX) is None or not isinstance(t.get("models"), list) \
                or not isinstance(t.get("params"), list):
            continue
        models = [m for m in t["models"][:8] if isinstance(m, str) and MODEL_ID_RX.fullmatch(m)]
        params = [p for p in t["params"] if p in B8A_PARAMS]
        script = t.get("kind") == "script"  # B8b: the stage-end checks run no model (and take no params)
        if (not models and not script) or (script and (t["models"] or t["params"])) or len(params) != len(t["params"]):
            continue
        templates.append({"id": t["id"], "title": t["title"], "version": t["version"], "models": models,
                          "params": params, "step": _rx(t.get("step"), schema.TEMPLATE_ID_RX),
                          "may_run_commands": t.get("may_run_commands") is True or script,
                          "kind": "script" if script else "agent"})
    raw = body.get("briefs")
    briefs = [b for b in raw[:500] if isinstance(b, str) and len(b) <= 200 and schema.BRIEF_PATH_RX.fullmatch(b)
              and "/../" not in f"/{b}/"] if isinstance(raw, list) else None
    return 200, {"ok": True, "templates": templates[:32], "briefs": briefs,
                 "base_commit": _rx(body.get("base_commit"), schema.COMMIT_RX),
                 "template_commit": _rx(body.get("template_commit"), schema.COMMIT_RX),
                 "settings_approved": body.get("settings_approved") is True,
                 "jobs": c1a_job_options(body.get("jobs"))}  # C1a


# --- B8c: launch requests (core/agents/launcher.py; docs/briefs/s4-b8c-requests.md) ------------------------------------------
MAX_REQUESTS_SERVED = 3


def b8c_request_items(body: Mapping | None, level: str, names: Mapping, state: _State) -> list[dict]:
    """The launcher's open launch requests as /api/agents/launches serves them, each field re-checked (one that fails is
    left out). The brief name only at privacy off (as the options). `claimed_run_id`: the run the CLAIMED session is on
    the board (the UI names it under the board's own privacy rules, as a claim), else null. Called under the view lock."""
    raw = body.get("requests") if body and isinstance(body.get("requests"), list) else []
    out = []
    for x in raw[:MAX_REQUESTS_SERVED]:
        if not isinstance(x, Mapping):
            continue
        request_id = _rx(x.get("request_id"), schema.UUID_RX)
        template_id = _rx(x.get("template_id"), schema.TEMPLATE_ID_RX)
        repo = x.get("repo") if agents_settings.valid_project_hash(x.get("repo")) else None
        if request_id is None or template_id is None or repo is None:
            continue
        brief = x.get("brief")
        brief = brief if level == "off" and isinstance(brief, str) and schema.BRIEF_PATH_RX.fullmatch(brief) \
            and "/../" not in f"/{brief}/" else None
        claimed = _rx(x.get("claimed_session"), schema.UUID_RX)
        run = schema.make_run_id("claude-code", claimed) if claimed is not None else None
        out.append({
            "request_id": request_id, "template_id": template_id, "repo": repo, "repo_name": names.get(repo),
            "brief": brief, "slot": x.get("slot") if type(x.get("slot")) is int and 1 <= x["slot"] <= 9 else None,
            "model": None if mask_full(level) else _model(x.get("model")),
            "parent_launch": _rx(x.get("parent_launch"), schema.UUID_RX), "claimed_session": claimed,
            "claimed_run_id": run if run is not None and run in state.meta else None,
            "created_at": _ts_or_none(x.get("created_at")),
            "age_s": _num_or_none(x.get("age_s"), 10 ** 6) or 0.0,
            "expires_in_s": _num_or_none(x.get("expires_in_s"), 10 ** 6) or 0.0,
            # C1a: a job request (template_id is the job id) and its typed params, re-checked
            "job": x.get("job") is True,
            "params": dict(x["params"]) if x.get("job") is True and schema._job_params(x.get("params")) else None,
        })
    return out


# --- B8b: scores, script runs and stage-end checks (docs/briefs/s4-b8b-scores.md) ------------------------------------------
# A score is an eval.score event: `source` "dashboard" (the collector ran the commands; counts parsed from the run's own
# output, the code under test is agent-written) or "client" (an ingest script's claim). Served: numbers, enums and names that
# passed their patterns; the dataset id and the slice are masked at semi and full, the artifact path at full; the salted
# item key is never served. A holdout count is the number of split=="holdout" scores per (dataset_id, dataset_version).
MAX_SCORES_PER_RUN_KEPT = 200
MAX_SCORE_RUNS_KEPT = 2000
MAX_DATASETS_KEPT = 500
MAX_SCORES_SERVED = 50
MAX_DATASETS_SERVED = 100
SCORE_DATA_KEYS = ("source", "dataset_id", "dataset_version", "split", "metrics", "checks", "primary", "direction",
                   "slice", "artifact_path", "artifact_hash", "launch_id", "parsed_from")


_launcher_made = pj.launcher_made  # the envelope of an event the collector's own launcher wrote (wi-n: moved, unchanged)


def b8b_feed_score(state: _State, run_id: str, data: Mapping, ts: str, source: object = None) -> None:
    dataset = _rx(data.get("dataset_id"), schema.DATASET_ID_RX)
    if dataset is None or not schema._metrics(data.get("metrics")) or data.get("source") not in schema.SCORE_SOURCE \
            or (data.get("source") == "dashboard" and not _launcher_made(source)):  # defense in depth: H5
        state.skipped += 1
        return
    kept = state.scores.get(run_id)
    if kept is None:
        if len(state.scores) >= MAX_SCORE_RUNS_KEPT:
            state.scores.pop(min(state.scores, key=lambda r: state.scores[r][-1][0] if state.scores[r] else ""), None)
        kept = state.scores[run_id] = []
    kept.append((ts, {k: data[k] for k in SCORE_DATA_KEYS if k in data}))
    del kept[:-MAX_SCORES_PER_RUN_KEPT]
    key = (dataset, _rx(data.get("dataset_version"), schema.DATASET_VERSION_RX))
    entry = state.datasets.get(key)
    if entry is None:
        if len(state.datasets) >= MAX_DATASETS_KEPT:
            state.datasets.pop(min(state.datasets, key=lambda k: state.datasets[k]["last"]), None)
        entry = state.datasets[key] = {"scores": 0, "holdout": 0, "runs": set(), "last": ts, "sources": set()}
    entry["scores"] += 1
    entry["holdout"] += data.get("split") == "holdout"
    if len(entry["runs"]) < 10_000:
        entry["runs"].add(run_id)
    entry["sources"].add(data["source"])
    entry["last"] = max(entry["last"], ts)


def _masked_names(values: Mapping, word: str) -> dict:
    """b9b S8: a client's own metric or check names as ordinals (`metric_1`, ...), in its sorted name order."""
    return {f"{word}_{n}": values[name] for n, name in enumerate(sorted(values), 1)}


def _score_view(ts: str, data: Mapping, level: str) -> dict:
    metrics = data["metrics"]
    checks = data.get("checks") if schema._checks(data.get("checks")) else {}
    primary = data.get("primary") if data.get("primary") in metrics else None
    # b9b S8 (planner code review): a client's metric and check names are its own words (a loop names them), so from
    # semi up they are served as ordinals, like dataset_id and slice; the dashboard's own names (pytest_passed, ...)
    # are fixed words and stay
    if data["source"] != "dashboard" and mask_names(level):
        if primary is not None:
            primary = f"metric_{sorted(metrics).index(primary) + 1}"
        metrics, checks = _masked_names(metrics, "metric"), _masked_names(checks, "check")
    return {"ts": _ts_or_none(ts), "source": data["source"],
            "dataset_id": None if mask_names(level) else _rx(data.get("dataset_id"), schema.DATASET_ID_RX),
            "dataset_version": None if mask_names(level) else _rx(data.get("dataset_version"), schema.DATASET_VERSION_RX),
            "split": _enum(data.get("split"), schema.SPLIT),
            "metrics": dict(metrics), "checks": dict(checks),
            "primary": primary,
            "direction": _enum(data.get("direction"), schema.DIRECTION),
            "slice": None if mask_names(level) else _rx(data.get("slice"), schema.LABEL_RX),
            "artifact_path": None if mask_full(level) else _rx(data.get("artifact_path"), schema.REL_PATH_RX),
            "parsed_from": _enum(data.get("parsed_from"), schema.PARSED_FROM)}


def b8b_run_scores(state: _State, run_id: str, level: str) -> dict:
    """The run detail's `scores` (newest last, at most MAX_SCORES_SERVED) and `holdout_counts` (per dataset it scored)."""
    kept = state.scores.get(run_id, [])
    scores = [_score_view(ts, data, level) for ts, data in kept[-MAX_SCORES_SERVED:]]
    keys = sorted({(d["dataset_id"], _rx(d.get("dataset_version"), schema.DATASET_VERSION_RX)) for _, d in kept},
                  key=lambda k: (k[0], k[1] or ""))  # a dataset scored with and without a version: never None < str
    holdout = [{"dataset_id": None if mask_names(level) else dataset,
                "dataset_version": None if mask_names(level) else version,  # b9b S8: from semi, like the id
                "holdout": state.datasets.get((dataset, version), {}).get("holdout", 0)} for dataset, version in keys]
    return {"scores": scores, "scores_total": len(kept), "holdout_counts": holdout[:MAX_DATASETS_SERVED]}


def datasets(view: AgentsView, level: str, now: datetime | None = None) -> dict:
    """GET /api/agents/datasets: every dataset the kept scores name, with its counts. Masked (no ids) from semi up."""
    level = privacy_level(level)
    now = now or view.clock()
    status = view.refresh()
    with view._lock:
        state = view.state()
        rows = sorted(state.datasets.items(), key=lambda kv: kv[1]["last"], reverse=True)[:MAX_DATASETS_SERVED]
        items = [{"dataset_id": None if mask_names(level) else dataset,
                  "dataset_version": None if mask_names(level) else version,  # b9b S8
                  "scores": entry["scores"], "holdout": entry["holdout"], "runs": len(entry["runs"]),
                  "last": _ts_or_none(entry["last"]),
                  "sources": sorted(s for s in entry["sources"] if s in schema.SCORE_SOURCE)}
                 for (dataset, version), entry in rows]
        total = len(state.datasets)
    return {"store": "ok" if status["present"] else "absent", "privacy": level, "generated_at": to_ts(now),
            "masked": mask_names(level), "datasets": items, "datasets_total": total}


def _command_view(value) -> dict | None:
    if not isinstance(value, Mapping) or type(value.get("index")) is not int or not 0 <= value["index"] <= 15 \
            or _rx(value.get("name"), schema.COMMAND_NAME_RX) is None:
        return None
    code = value.get("exit_code")
    ms = value.get("duration_ms")
    counts = value.get("counts") if schema._counts(value.get("counts")) else {}
    kind = value.get("check_kind")
    argv = value.get("argv")
    return {"index": value["index"], "name": value["name"], "check": value.get("check") is True,
            "argv": list(argv) if schema._argv(argv) else [],  # symbolic ({python} -m pytest): never a path
            "check_kind": kind if kind in ("pytest", "verify", "e2e") else None,
            "exit_code": code if type(code) is int and -(2 ** 31) <= code <= 2 ** 32 else None,
            "timed_out": value.get("timed_out") is True, "skipped": value.get("skipped") is True,
            "duration_ms": ms if type(ms) is int and 0 <= ms <= 10 ** 12 else None, "counts": dict(counts)}


def _commands_view(value) -> list | None:
    if not isinstance(value, list):
        return None
    return [c for c in (_command_view(v) for v in value[:16]) if c is not None]


def b8b_checks_passed(item: Mapping) -> bool | None:
    """A stage-end checks launch's result from its stored facts: every check command exited 0 (none timed out or was
    skipped) and the launch completed. None until it ended, and for any other launch."""
    commands = item.get("commands")
    ended = item.get("ended")
    if not commands or ended is None:
        return None
    checks = [c for c in commands.values() if c.get("check") is True]
    return bool(checks) and ended.get("end_reason") == "completed" and all(
        c.get("exit_code") == 0 and c.get("timed_out") is not True and c.get("skipped") is not True for c in checks)


def b8b_launch_facts(item: Mapping) -> dict:
    """The run detail's launch facts of a script launch: its kind, the checks verdict and each command (no output)."""
    data = item.get("data") or {}
    commands = item.get("commands") or {}
    return {"kind": _enum(data.get("kind"), schema.LAUNCH_KIND, "agent"),
            "checks_passed": b8b_checks_passed(item),
            "commands": [c for c in (_command_view(commands[i]) for i in sorted(commands)) if c is not None]
            if commands else None,
            "restart": c2_restart_view(item.get("restart"))}  # C2: "Restarted: ok, 14 s" (None for every other launch)
