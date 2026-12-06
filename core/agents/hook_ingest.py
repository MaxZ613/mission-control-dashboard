"""Stage 3 A5: Claude Code hook ingest on the collector's channel. Design: docs/v3-collector-channel.md section 11.

    POST /ingest/claude   principal INGEST (the ingest token, signed like section 3.4), pool "ingest", max_body 65536

What lives here:
  * the `ingest-token` file helpers (create/check through channel.ensure_secret, rotate) and IngestPrincipal, which reloads
    the token when the file changes and has its OWN NonceCache;
  * a token bucket (RATE_BURST requests, refilled at RATE_PER_S) answering 429;
  * extract(): the allowlist per hook_event_name, applied in memory on the handler thread; everything else is dropped and
    counted, and nothing from the payload is ever logged or opened (no path is opened, ever);
  * HookIngest: a bounded queue the handlers fill without waiting, drained on the WRITER thread (still one writer), where the
    claims are cross-checked against the registry and the status projection and the events are built and stored. 5.2 HL:
    each observation is stamped when it is RECEIVED (on the handler thread, wall clock and monotonic clock), and the writer
    builds its events at that time, however long the queue waited (docs/briefs/s5-2-hook-lag.md).

The ingest token is readable by agents (section 3.6), so every ingested event is a CLAIM: it is stored with source.claim =
live | dead | unknown, and projections ignore every claim that is not "live" (projections.StatusTracker). The token can only
append observations: it is a different key from the app secret, so it fails the MAC on every other route.
"""

import collections
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import channel, schema, winsec
from .redact import VERSION as REDACTION_VERSION
from .salt import Salt
from .sanitize import Sanitizer
from .projections import _parse_ts
from .store import to_ts, utc_now

log = logging.getLogger("core.agents.hook_ingest")

TOKEN_FILE = "ingest-token"
ROUTE = "/ingest/claude"
MAX_BODY = 65536
POOL = "ingest"
AUTH = "hook-token:claude"
SOURCE_KIND = "claude.hook"
AGENT_KIND = "claude-code"
ADAPTER_VERSION = "1.0.0"
RATE_BURST = 120
RATE_PER_S = 40.0
QUEUE_CAP = 1024
LOOP_MARKER_RX = re.compile(r"[A-Za-z0-9_-]{1,64}:[0-9]{1,6}:[A-Za-z0-9_-]{1,64}")  # C5b: hook_forward.LOOP_MARKER_RX
LRU_CAP = 2048
CLAIM_KEY_PREFIX = "claim:"  # native keys of claims that are not live (review S1)
LATE_POST_WINDOW_S = 2.0  # a PostToolUse received this soon after a Stop is late, not new work (review S3)
OTHER_WAITING_HOLD_S = 5.0  # a hook idle or end never overrides a fresh registry or transcript waiting state (S4)
SESSION_CAPS = {"tool": 600, "subagent": 60, "prompt": 60, "label": 30}  # hook events per session per minute: tool
# events, subagent events (S4), B4: prompts, 5.2 TL: turn labels
FLAGGED_BURST = 60  # claims that are not live are stored at most this fast (review R2: a flood of made-up
FLAGGED_PER_S = 1.0  # sessions would otherwise fill the store cap and prune the user's real runs)
MAX_VALUE_LEN = 256

# --- the allowlist: THE list (hook_forward.py keeps a copy; a test checks they are equal) ----------------------------------------
COMMON = ("session_id", "agent_id", "agent_type", "permission_mode", "effort")
FIELDS = {
    "SessionStart": ("source", "model"),
    "SessionEnd": ("reason",),
    "Notification": ("notification_type",),
    "Stop": (),
    "StopFailure": ("error",),
    "SubagentStart": (),
    "SubagentStop": (),
    "PreToolUse": ("tool_name", "tool_use_id"),
    "PostToolUse": ("tool_name", "tool_use_id", "duration_ms"),
    "PostToolUseFailure": ("tool_name", "tool_use_id", "duration_ms", "is_interrupt"),
    "PermissionRequest": ("tool_name", "tool_use_id"),
    "UserPromptSubmit": ("source",),  # B4: an event only; `source` reduced to schema.PROMPT_SOURCE (see extract)
}
HOOK_EVENTS = tuple(FIELDS)
# 5.2 TL (docs/briefs/s5-2-turn-label.md): tools/turn_label.py posts {"hook_event_name": "TurnLabel", "session_id", "label"}
# here, signed with the same token, as an agent's last action of a turn. Not a Claude Code hook (the forwarder never sends
# it, so it is not in FIELDS, the list the forwarder copies): the session id and one fixed label (schema.TURN_LABEL), every
# other key dropped and counted. A claim like any hook event (stored as turn.labeled, read only when live).
LABEL_EVENT = "TurnLabel"
INT_KEYS = frozenset({"duration_ms"})
BOOL_KEYS = frozenset({"is_interrupt"})
# Notification types (Claude Code 2.1.321) that say the run waits for the user, and how; every other type changes nothing
NOTIFICATION_STATUS = {
    "permission_prompt": ("waiting_approval", "permission prompt"),
    "worker_permission_prompt": ("waiting_approval", "worker request"),
    "idle_prompt": ("waiting_input", "input needed"),
    "agent_needs_input": ("waiting_input", "input needed"),
    "elicitation_dialog": ("waiting_input", "dialog open"),
    "elicitation_url_dialog": ("waiting_input", "dialog open"),
}
SESSION_START_STATUS = frozenset({"startup", "resume", "clear", "fork"})  # compact happens mid-run: no status change
REJECT_RULES = ("rate_limited", "queue_full", "invalid", "ignored", "stopping", "flagged_rate", "session_cap")
# status a hook did not write because of the ordering rules (review S3, S4), by rule
HELD_RULES = ("pre_tool_after_waiting", "post_tool_after_stop", "idle_over_outside_waiting", "ended_over_outside_waiting",
              "prompt_over_outside_end")  # B4: a prompt claim within OTHER_WAITING_HOLD_S of another source's turn end


# --- the token --------------------------------------------------------------------------------------------------------------
def ensure_ingest_token(secret_dir: Path, **kwargs) -> bytes:
    """Create `<dir>/ingest-token` if missing and check it, exactly like app-secret (channel.ensure_secret). Raises
    channel.SecretError naming the failed check (the collector exits 2)."""
    return channel.ensure_secret(secret_dir, name=TOKEN_FILE, **kwargs)


def rotate_ingest_token(secret_dir: Path, *, token_source=secrets.token_bytes, harden_file=None, check=None,
                        attempts: int = 20) -> None:
    """Replace the token: an exclusive temp file, hardened and checked, then os.replace over the old one. A running
    collector reloads it on the next request; the hooks read the file each time, so nothing needs reinstalling."""
    harden_file = harden_file or winsec.harden_file
    check = check or winsec.check_private
    folder = Path(secret_dir)
    path, tmp = folder / TOKEN_FILE, folder / (TOKEN_FILE + ".rotate.tmp")
    check(folder)
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as handle:
        handle.write(token_source(32).hex() + "\n")
    try:
        harden_file(tmp)
        check(tmp)
        for attempt in range(attempts):  # a forwarder reading the old file at this instant blocks the replace on Windows
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == attempts - 1:
                    raise
                time.sleep(0.05)
    finally:
        tmp.unlink(missing_ok=True)


def _read_key(path: Path) -> bytes | None:
    try:
        with open(path, "rb") as handle:
            text = handle.read(130).decode("ascii", "replace")
    except OSError:
        return None
    text = text.removesuffix("\n").removesuffix("\r")  # one trailing newline (LF or CRLF)
    return bytes.fromhex(text) if channel.HEX64_RX.fullmatch(text) else None


class IngestPrincipal:
    """The INGEST principal: a valid X-MC-Auth signature made with the ingest token, checked against this principal's OWN
    NonceCache. The token file is re-read (and its ACL re-checked) when its size or mtime changes; a failed check refuses
    everything until the file is fixed (fail closed)."""
    optional = False

    def __init__(self, secret_dir: Path, *, key: bytes | None = None, nonces: channel.NonceCache | None = None,
                 check=None):
        self._path = Path(secret_dir) / TOKEN_FILE
        self._check = check or winsec.check_private
        self._nonces = nonces or channel.NonceCache()
        self.bucket: "TokenBucket | None" = None  # A8 (security review L1): set by attach(); taken before a nonce is kept
        self._lock = threading.Lock()
        self._key, self._sig = None, None
        self.reloads = self.reload_failures = 0
        if key is not None:
            self._key, self._sig = key, self._stat()

    def _stat(self):
        try:
            st = os.stat(self._path)
        except OSError:
            return None
        return (st.st_size, st.st_mtime_ns)

    def key(self) -> bytes | None:
        sig = self._stat()
        if sig is None:
            return None  # the file is gone: refuse
        with self._lock:
            if sig != self._sig:
                try:
                    self._check(self._path)
                    key = _read_key(self._path)
                except (winsec.NotPrivate, winsec.SecurityError, OSError):
                    key = None
                if key is None:
                    self.reload_failures += 1
                    self._key = None  # _sig stays old: the next request tries again
                    return None
                self._key, self._sig = key, sig
                self.reloads += 1
            return self._key

    def check(self, request: channel.Request) -> bool:
        key = self.key()
        limited = []

        def admit() -> bool:
            if self.bucket is None or self.bucket.take():
                return True
            limited.append(True)
            return False

        def add(nonce: str, ts_ms: int) -> bool:
            """Called only after the MAC passed. A8 (L1): the rate limit comes BEFORE the nonce is kept, so a token holder
            sending faster than the bucket allows gets 429s and cannot fill the nonce cache (which would refuse every real
            hook with 503 for the 65 s a nonce is kept). The bucket is asked only for a new nonce with room to keep it (fix
            round): a replay is 401 and a full cache 503 without spending a token. A limited request keeps no nonce, so once
            the bucket refills, ONE copy of it can still be accepted inside its time window; that is at most once, since the
            limited request was never processed and the accepted copy's nonce is then kept. Keeping the nonces of limited
            requests would close that, but reopen the flood that fills the cache."""
            return self._nonces.add(nonce, ts_ms, admit) or bool(limited)

        ok = key is not None and channel.verify_request(key, request.headers.get(channel.AUTH_HEADER), request.method,
                                                        request.path, request.body, _Nonces(add))
        request.rate_limited = ok and bool(limited)
        request.authed = ok
        request.busy = not ok and self._nonces.full
        request.ingest_key = key if ok else None
        return ok

    def response_proof(self, request: channel.Request, status: int, body: bytes) -> str | None:
        key = getattr(request, "ingest_key", None)
        return channel.sign_response(key, request.headers.get(channel.AUTH_HEADER), status, body) if key else None


class _Nonces:
    """verify_request's nonce seam: only add() is used."""

    def __init__(self, add):
        self.add = add


class TokenBucket:
    """RATE_BURST requests at once, refilled at RATE_PER_S. Only authenticated requests take from it."""

    def __init__(self, burst: float = RATE_BURST, rate: float = RATE_PER_S, clock=time.monotonic):
        self.burst, self.rate, self.clock = float(burst), float(rate), clock
        self._tokens, self._at = float(burst), clock()
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            now = self.clock()
            self._tokens = min(self.burst, self._tokens + (now - self._at) * self.rate)
            self._at = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False


# --- the allowlist (handler thread, in memory) ----------------------------------------------------------------------------------
def extract(payload) -> tuple[dict, int] | None:
    """(observation, dropped field count) for an allowlisted hook event, or None for anything else. The observation holds
    only allowlisted keys with short scalar values; everything else is dropped here, before anything is stored or logged."""
    if not isinstance(payload, dict):
        return None
    event = payload.get("hook_event_name")
    if event == LABEL_EVENT:
        return _extract_label(payload)
    if not isinstance(event, str) or event not in FIELDS:
        return None
    keep = frozenset(COMMON + FIELDS[event])
    obs, dropped = {"event": event}, 0
    for key, value in payload.items():
        if key == "hook_event_name":
            continue
        if key == "mc_dropped":  # the forwarder's own count of what it dropped
            if type(value) is int and 0 <= value <= 10_000:
                dropped += value
            continue
        if key == "mc_loop":  # C5b (item 11): the loop marker, ids only; the writer checks it names a known loop child
            if isinstance(value, str) and LOOP_MARKER_RX.fullmatch(value):
                obs["mc_loop"] = value
            else:
                dropped += 1
            continue
        if key not in keep:
            dropped += 1
            continue
        if key == "effort" and isinstance(value, dict):  # a raw payload carries {"level": ...}
            value = value.get("level")
        if event == "UserPromptSubmit" and key == "source" and value is not None:  # B4: the closed list or "other"
            value = value if isinstance(value, str) and value in schema.PROMPT_SOURCE else schema.OTHER
        if key in BOOL_KEYS:
            ok = type(value) is bool
        elif key in INT_KEYS:
            ok = type(value) is int and 0 <= value <= 10 ** 12
        else:
            ok = isinstance(value, str) and 0 < len(value) <= MAX_VALUE_LEN
        if ok:
            obs[key] = value
        else:
            dropped += 1
    return obs, dropped


def _extract_label(payload: dict) -> tuple[dict, int]:
    """5.2 TL: a turn label's observation: the session id (a short string, checked as a uuid by the writer) and the label
    when it is one of schema.TURN_LABEL (anything else, an agent id included, is dropped and counted; without a label the
    writer refuses the observation)."""
    obs, dropped = {"event": LABEL_EVENT}, 0
    for key, value in payload.items():
        if key == "hook_event_name":
            continue
        if key == "session_id" and isinstance(value, str) and 0 < len(value) <= MAX_VALUE_LEN:
            obs[key] = value
        elif key == "label" and isinstance(value, str) and value in schema.TURN_LABEL:
            obs[key] = value
        else:
            dropped += 1
    return obs, dropped


# --- the writer side ---------------------------------------------------------------------------------------------------------------
@dataclass
class _Run:
    run_id: str
    session_run_id: str
    parent: str | None
    link: str | None


@dataclass
class _Batch:
    events: list
    cursor: object = None


@dataclass(frozen=True)
class Received:
    """5.2 HL: one queued observation and the moment it was received (HookIngest.offer, on the handler thread): `at` the
    wall clock (the events' time), `mono` the monotonic clock (the S3 late-post window and the per-session caps)."""
    obs: dict
    at: datetime
    mono: float


class HookIngest:
    """The queue between the ingest handlers and the writer, the cross-check, the mapping, and the counters (numbers and
    fixed labels only)."""

    def __init__(self, salt: Salt, *, clock=utc_now, mono=time.monotonic, queue_cap: int = QUEUE_CAP,
                 flagged: "TokenBucket | None" = None):
        self.sanitizer = Sanitizer(salt)
        self.flagged = flagged or TokenBucket(FLAGGED_BURST, FLAGGED_PER_S, mono)  # writer thread only
        self.clock, self.mono = clock, mono
        self._cap = queue_cap
        self._queue: collections.deque = collections.deque()
        self._lock = threading.Lock()
        self._wake_pending = False
        self._flagged_last: collections.OrderedDict = collections.OrderedDict()  # run -> last flagged status written
        self._hook_status: collections.OrderedDict = collections.OrderedDict()  # run -> event_id of our last live status
        self._stopped: collections.OrderedDict = collections.OrderedDict()  # run -> monotonic time a Stop was received
        self._windows = {kind: collections.OrderedDict() for kind in SESSION_CAPS}  # kind -> session run -> deque[time]
        self.held = {rule: 0 for rule in HELD_RULES}
        self.accepted = {name: 0 for name in HOOK_EVENTS + (LABEL_EVENT,)}
        self._last = {}  # hook event -> monotonic time of the last accepted post
        self.rejected = {rule: 0 for rule in REJECT_RULES}
        self.claims = {value: 0 for value in sorted(schema.CLAIM)}
        self.dropped_fields = 0
        self.events_built = 0
        self.invalid_values = 0
        self.loop_parent = None  # C5b: marker -> loop run id | None (the collector sets launcher.loops.marker_parent)

    def _loop_parent(self, marker, session: str) -> str | None:
        """C5b: the loop run a marker names (the launcher's loop wiring checks it is a child it started, and for a proposer
        that `session` is the session id it gave that child), else None."""
        if marker is None or self.loop_parent is None:
            return None
        try:
            found = self.loop_parent(marker, session)
        except Exception:  # noqa: BLE001 - a failing lookup files nothing (the old behaviour)
            return None
        return found if isinstance(found, str) and schema.UUID_RX.fullmatch(found) else None

    # --- handler threads ----------------------------------------------------------------------------------------------------
    def reject(self, rule: str) -> None:
        with self._lock:
            self.rejected[rule] += 1

    def offer(self, obs: dict, dropped: int) -> bool | None:
        """Queue one observation. None if the queue is full; else True when the caller must wake the writer."""
        with self._lock:
            self.dropped_fields += dropped
            if len(self._queue) >= self._cap:
                self.rejected["queue_full"] += 1
                return None
            # 5.2 HL: stamped here, under the lock, so the monotonic stamps never go back within the queue (the caps'
            # windows and the late-post rule use them). The wall stamp can go back if the system clock is stepped, as
            # the writer's clock could before; the events' order is then by that time, as it always was.
            received = Received(obs, self.clock(), self.mono())
            self._queue.append(received)
            self.accepted[obs["event"]] += 1
            self._last[obs["event"]] = received.mono
            wake, self._wake_pending = not self._wake_pending, True
            return wake

    def snapshot(self) -> dict:
        now = self.mono()
        with self._lock:
            return {"accepted": dict(self.accepted), "rejected": dict(self.rejected), "claims": dict(self.claims),
                    "dropped_fields": self.dropped_fields, "events": self.events_built, "queued": len(self._queue),
                    "invalid_values": self.invalid_values, "held": dict(self.held),
                    "last_age_s": {name: round(now - at, 1) for name, at in self._last.items()}}

    # --- the writer thread --------------------------------------------------------------------------------------------------
    def drain(self) -> list[Received]:
        with self._lock:
            self._wake_pending = False
            items = list(self._queue)
            self._queue.clear()
            return items

    def apply_pending(self, collector) -> int:
        """Writer thread: build and store everything queued, in one store transaction. Returns the events built."""
        items = self.drain()
        if not items:
            return 0
        registry = collector.adapters.get("claude.registry")
        live = getattr(registry, "live_run_ids", frozenset())
        known = collector.tracker._runs
        latest: dict = {}
        events = []
        for item in items:
            try:
                events.extend(self.build(item.obs, live=live, known=known, tracker=collector.tracker, latest=latest,
                                         received=(item.at, item.mono)))
            except schema.SchemaError:  # a value that slipped past the sanitizer: drop the observation, count it
                with self._lock:
                    self.rejected["invalid"] += 1
        if events:
            collector._store_batch(_Batch(events))
        with self._lock:
            self.events_built += len(events)
        return len(events)

    def verdict(self, session_run_id: str, live, known) -> str:
        if session_run_id in live:
            return "live"
        return "dead" if session_run_id in known else "unknown"

    def _run(self, obs: dict) -> _Run | None:
        session = obs.get("session_id")
        if not isinstance(session, str) or not schema.UUID_RX.fullmatch(session):
            return None
        session_run = schema.make_run_id(AGENT_KIND, session)
        agent_id = obs.get("agent_id")
        if agent_id is None:
            loop = self._loop_parent(obs.get("mc_loop"), session)
            if loop is not None and loop != session_run:  # C5b: a session a loop started is filed under the loop's run
                return _Run(session_run, session_run, loop, "loop")
            return _Run(session_run, session_run, None, None)
        if not schema.ID_RX.fullmatch(agent_id):
            return None
        return _Run(schema.make_run_id(AGENT_KIND, session, agent_id), session_run, session_run, "subagent")

    def build(self, obs: dict, *, live, known, tracker, latest: dict, received: tuple | None = None) -> list[dict]:
        """The events for one observation (see the table in docs/v3-collector-channel.md section 11.3). `received`: (wall,
        monotonic) when it was received (5.2 HL); None (a direct call): now. Every time below is that moment, not the
        writer's: the event's ts, and each ordering rule, which asks what was true when the hook fired:
          * S4 (OTHER_WAITING_HOLD_S): another source's waiting state or turn end at most 5 s before the receipt holds the
            hook's idle, end or prompt; one recorded AFTER the receipt (stored while the hook waited in the queue) is
            newer than the hook and holds it too (a negative age: the hook is the older of the two).
          * S3 (LATE_POST_WINDOW_S): a PostToolUse received within 2 s after a Stop's receipt is late, whatever the queue
            wait: two hooks drained together are judged by the real gap between them, not by a gap of zero.
          * the caps: a session's hooks per minute of receipt.
          * the label lag (projections.LABEL_HOOK_LAG_S): the label's own call's hook PreToolUse and the label are both
            stamped at receipt, so their gap is the real one, not one stretched by a writer pass between two drains."""
        at, mono = received if received is not None else (self.clock(), self.mono())
        run = self._run(obs)
        if run is None:
            with self._lock:
                self.rejected["invalid"] += 1
            return []
        san = self.sanitizer
        other0, hits0 = san.other, san.hits
        claim = self.verdict(run.session_run_id, live, known)
        with self._lock:
            self.claims[claim] += 1
        if claim != "live" and not self.flagged.take():
            with self._lock:
                self.rejected["flagged_rate"] += 1
            return []  # counted, not stored
        ts = to_ts(at)
        event = obs["event"]
        out: list[dict] = []

        def emit(etype, key, data, target: _Run = run):
            out.append(self._event(etype, target, key, ts, data, claim, san.hits - hits0))

        def held(rule) -> None:
            with self._lock:
                self.held[rule] += 1

        def outside_waiting(target: _Run) -> bool:
            """Review S4: True if the run's latest observation is a waiting state that some source other than the hooks
            recorded (the registry, a transcript) less than OTHER_WAITING_HOLD_S ago."""
            state = tracker._runs.get(target.run_id) if claim == "live" and target.run_id not in latest else None
            if state is None or not state.obs:
                return False
            ts0, _seq, status0, _waiting, event_id = state.obs[-1]
            if not status0.startswith("waiting") or event_id == self._hook_status.get(target.run_id):
                return False
            return at.timestamp() - _parse_ts(ts0) < OTHER_WAITING_HOLD_S

        def outside_turn_end(target: _Run) -> bool:
            """B4, the S4 hold rule for prompts: True if a source other than the hooks (a transcript turn.ended, a registry
            idle) recorded the run's turn end less than OTHER_WAITING_HOLD_S ago. A prompt claim then clears nothing: a
            forged UserPromptSubmit can't hide a turn that just ended; the turn's own activity clears it if it was real."""
            state = tracker._runs.get(target.run_id) if claim == "live" else None
            if state is None:
                return False
            ends = [state.last_activity] if state.last_activity_kind == "turn.ended" else []
            if state.obs and state.obs[-1][2] == "idle" and state.obs[-1][4] in state.registry_obs:
                ends.append(state.obs[-1][0])
            now = at.timestamp()
            return any(now - _parse_ts(end) < OTHER_WAITING_HOLD_S for end in ends)

        def status(value, waiting=None, reason=None, target: _Run = run):
            if claim == "live":
                before = latest.get(target.run_id) or _latest(tracker, target.run_id)
            else:
                before = self._flagged_last.get(target.run_id)
            if before == (value, waiting):
                return  # transitions only: the run already shows this
            # review S3: hooks are separate processes timed on receipt, so they can arrive out of order
            if event == "PreToolUse" and before and before[0].startswith("waiting"):
                return held("pre_tool_after_waiting")  # only PostToolUse, Stop, the registry or a transcript clear it
            stopped = self._stopped.get(target.run_id)
            if event in ("PostToolUse", "PostToolUseFailure") and stopped is not None \
                    and mono - stopped < LATE_POST_WINDOW_S:
                return held("post_tool_after_stop")  # a late PostToolUse never undoes a Stop received just before
            if value == "idle" and outside_waiting(target):
                return held("idle_over_outside_waiting")
            latest[target.run_id] = (value, waiting)
            if claim != "live":
                self._flagged_last[target.run_id] = (value, waiting)
                self._flagged_last.move_to_end(target.run_id)
                while len(self._flagged_last) > LRU_CAP:
                    self._flagged_last.popitem(last=False)
            key = f"{target.run_id}:{ts}:{value}:{(waiting or '').replace(' ', '_')}"
            emit("run.status", key, {"status": value, "waiting_for": waiting, "reason": reason}, target)
            if claim == "live":
                _lru_put(self._hook_status, target.run_id, out[-1]["event_id"])

        def within_cap(kind) -> bool:
            """Review S4: hook-only events per session per minute (new tool ids, new subagent runs)."""
            window = self._windows[kind].get(run.session_run_id)
            if window is None:
                window = collections.deque()
            _lru_put(self._windows[kind], run.session_run_id, window)
            now = mono
            while window and now - window[0] >= 60.0:
                window.popleft()
            if len(window) >= SESSION_CAPS[kind]:
                with self._lock:
                    self.rejected["session_cap"] += 1
                return False
            window.append(now)
            return True

        def started(data):
            if claim == "live":  # a claim never pre-empts the registry's or transcript's run.started
                emit("run.started", run.run_id, {"session_id": obs["session_id"], "controllable": [], **data})

        tool_key = None
        if "tool_use_id" in obs:
            raw, reduced = san.key(obs["tool_use_id"], schema.ID_RX, "tool_use_id")
            tool_key = (raw, reduced) if raw else None
        tool = san.name_or_hash(obs.get("tool_name"), schema.BUILTIN_TOOLS, "tool")

        if event == "SessionStart":
            source = san.enum(obs.get("source"), schema.STATUS_REASON, "reason")
            started({"model": san.text(obs.get("model"), schema.MODEL_RX, "model"),
                     "permission_mode": san.enum(obs.get("permission_mode"), schema.PERMISSION_MODE, "permission_mode"),
                     "effort": san.enum(obs.get("effort"), schema.EFFORT, "effort")})
            if obs.get("source") in SESSION_START_STATUS:
                status("idle", reason=source)
        elif event == "SessionEnd":
            if outside_waiting(run):
                held("ended_over_outside_waiting")
                return []
            emit("run.ended", f"{run.run_id}:hook:SessionEnd:{ts}",
                 {"outcome": "unknown", "exit_reason": san.enum(obs.get("reason"), schema.EXIT_REASON, "exit_reason")})
        elif event == "Notification":
            mapped = NOTIFICATION_STATUS.get(obs.get("notification_type"))
            if mapped:
                status(*mapped)
        elif event == "Stop":
            _lru_put(self._stopped, run.run_id, mono)
            status("idle")
        elif event == "StopFailure":
            _lru_put(self._stopped, run.run_id, mono)
            emit("error", f"{run.run_id}:hook:StopFailure:{ts}",
                 {"kind": "api", "error_type": san.enum(obs.get("error"), schema.HOOK_ERROR_TYPE, "error_type")})
            status("idle")
        elif event in ("SubagentStart", "SubagentStop"):
            if run.link != "subagent":
                with self._lock:
                    self.rejected["invalid"] += 1
                return []
            if not within_cap("subagent"):
                return []
            if event == "SubagentStart":
                started({"agent_id": san.ident(obs["agent_id"], schema.ID_RX, "agent_id"),
                         "agent_type": san.name_or_hash(obs.get("agent_type"), schema.BUILTIN_AGENT_TYPES, "agent_type")})
                status("working")
            else:  # its own key (review S1): the transcript's run.ended is a second, later observation. Hand checks: one
                # per finish (the receive time, as SessionEnd), so a subagent resumed by SendMessage ends again
                emit("run.ended", f"{run.run_id}:hook:SubagentStop:{ts}",
                     {"outcome": "unknown", "exit_reason": "finished"})
        elif event in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            if tool_key is None:
                with self._lock:
                    self.rejected["invalid"] += 1
                return []
            if not within_cap("tool"):
                return []
            if event == "PreToolUse":
                if tool is None:
                    with self._lock:
                        self.rejected["invalid"] += 1
                    return []
                emit("tool.started", tool_key[0], {"tool_use_id": tool_key[1], "tool": tool})
            else:
                failed = event == "PostToolUseFailure"
                interrupted = obs.get("is_interrupt") if failed else None
                emit("tool.ended", tool_key[0], {
                    "tool_use_id": tool_key[1], "ok": not failed, "duration_ms": obs.get("duration_ms"),
                    "interrupted": interrupted,
                    "error_kind": ("interrupted" if interrupted else "failed") if failed else None})
            status("working")
        elif event == "PermissionRequest":
            status("waiting_approval", "permission prompt")
        elif event == LABEL_EVENT:  # 5.2 TL: turn.labeled {label}, an event only (the readers apply it to a turn end)
            label = obs.get("label")
            if label not in schema.TURN_LABEL:
                with self._lock:
                    self.rejected["invalid"] += 1
                return []
            if not within_cap("label"):
                return []
            emit("turn.labeled", f"{run.run_id}:hook:TurnLabel:{ts}", {"label": label})
        elif event == "UserPromptSubmit":  # B4: turn.prompted {source}, an event only (no status: the turn's work says it)
            if outside_turn_end(run):
                held("prompt_over_outside_end")
                return []
            if not within_cap("prompt"):
                return []
            emit("turn.prompted", f"{run.run_id}:hook:UserPromptSubmit:{ts}",
                 {"source": san.enum(obs.get("source"), schema.PROMPT_SOURCE, "prompt_source")})
        with self._lock:
            self.invalid_values += san.other - other0
        return out

    def _event(self, etype: str, run: _Run, key: str, ts: str, data: dict, claim: str, hits: int) -> dict:
        if claim != "live":  # review S1: its own event_id, so a file source's copy is an ordinary insert, never a rewrite
            key = CLAIM_KEY_PREFIX + key
        event = schema.build_event(
            etype, agent_kind=AGENT_KIND, native_key=key, ts=ts, observed_ts=ts, run_id=run.run_id,
            data={k: v for k, v in data.items() if v is not None}, source_kind=SOURCE_KIND,
            adapter_version=ADAPTER_VERSION, attribution="path", parent_run_id=run.parent,
            root_run_id=run.parent or run.run_id, link=run.link, auth=AUTH, redaction_version=REDACTION_VERSION,
            hits=max(0, hits))
        event["source"]["claim"] = claim
        schema.validate_event(event)
        return event


def _lru_put(table: collections.OrderedDict, key, value) -> None:
    table[key] = value
    table.move_to_end(key)
    while len(table) > LRU_CAP:
        table.popitem(last=False)


def _latest(tracker, run_id: str):
    state = tracker._runs.get(run_id)
    return tuple(state.obs[-1][2:4]) if state is not None and state.obs else None


# --- wiring (called by collector.main) -------------------------------------------------------------------------------------------
def attach(collector, secret_dir: Path, key: bytes, salt: Salt, *, bucket: TokenBucket | None = None,
           principal: IngestPrincipal | None = None) -> list[channel.Route]:
    """Give the collector its HookIngest and return the ingest route for the channel."""
    hook = collector.ingest = HookIngest(salt)
    principal = principal or IngestPrincipal(secret_dir, key=key)
    principal.bucket = bucket or TokenBucket()  # A8 (L1): taken in the principal, after the MAC, before the nonce
    hook.principal = principal

    def handler(request):
        if getattr(request, "rate_limited", False):
            hook.reject("rate_limited")
            return 429, {"error": "rate limited"}
        found = extract(request.json)
        request.json = request.body = None  # the payload goes no further than this frame
        if found is None:
            hook.reject("ignored")
            return 200, {"ok": True}
        if collector.stop.is_set():
            hook.reject("stopping")
            return 503, {"error": "shutting down"}
        wake = hook.offer(*found)
        if wake is None:
            return 503, {"error": "busy"}
        if wake:
            collector.submit("ingest")  # never waited for: the writer stores it between batches
        return 200, {"ok": True}

    return [channel.Route("POST", ROUTE, principal, handler, max_body=MAX_BODY, pool=POOL),
            launch_request_route(collector, principal, hook),
            report_route(collector, principal, hook, salt),  # B8b
            status_route(collector, principal, hook)]  # C3


# --- B8c: an agent asks for a launch (docs/briefs/s4-b8c-requests.md) ---------------------------------------------------------
# The same IngestPrincipal instance as the hooks (one nonce cache, one rate bucket: Draft 2 H9), so the token can do nothing
# here it couldn't do before except ASK; nothing runs until the user approves with Hello. Its own pool of one: a request
# runs a few git calls in the launcher, and a flood of them never holds the hooks' "ingest" slots.
REQUEST_ROUTE = "/ingest/launch-request"
REQUEST_MAX_BODY = 2048
REQUEST_POOL = "launch-request"


def status_route(collector, principal: IngestPrincipal, hook: HookIngest) -> channel.Route:
    """C3: POST /ingest/status (core/agents/status_route.py): the board's counts and the launches of the request ids an
    agent presents. The same IngestPrincipal instance again (one nonce cache, one shared bucket), its own bucket and pool."""
    from . import status_route as status_mod
    return status_mod.status_route(collector, principal, hook)


def launch_request_route(collector, principal: IngestPrincipal, hook: HookIngest) -> channel.Route:
    def handler(request):
        body = request.json
        request.json = request.body = None  # the request goes no further than the launcher's checks
        if getattr(request, "rate_limited", False):
            hook.reject("rate_limited")
            return 429, {"error": "rate limited"}
        if collector.stop.is_set():
            return 503, {"error": "shutting down"}
        launcher = getattr(collector, "launcher", None)
        if launcher is None:
            return 503, {"error": "launcher unavailable"}
        try:
            return launcher.request_launch(body)
        except Exception as error:  # noqa: BLE001 - a fixed answer, never a value or a trace
            log.warning("launch request error %s", type(error).__name__)
            return 503, {"error": "busy"}

    return channel.Route("POST", REQUEST_ROUTE, principal, handler, max_body=REQUEST_MAX_BODY, pool=REQUEST_POOL)


# --- B8b: scores from scripts (docs/briefs/s4-b8b-scores.md, Draft 2 H5) -------------------------------------------------------
# The same IngestPrincipal instance again (one nonce cache, one rate bucket: Draft 2 M6), its own pool of one and its own
# queue cap (script_report.QUEUE_CAP), the writer's "report" command stores the queued events. Fixed errors, no echo.
def report_route(collector, principal: IngestPrincipal, hook: HookIngest, salt: Salt) -> channel.Route:
    from . import script_report
    from .store import to_ts as _to_ts, utc_now as _utc_now
    reports = collector.reports = script_report.ScriptReports(salt, now_ts=lambda: _to_ts(_utc_now()))

    def handler(request):
        body = request.json
        request.json = request.body = None  # the report goes no further than its checks
        if getattr(request, "rate_limited", False):
            hook.reject("rate_limited")
            return 429, {"error": "rate limited"}
        if collector.stop.is_set():
            return 503, {"error": "shutting down"}
        try:
            status, answer, wake = reports.handle(body)
        except Exception as error:  # noqa: BLE001 - a fixed answer, never a value or a trace
            log.warning("report error %s", type(error).__name__)
            return 503, {"error": "busy"}
        if wake:
            collector.submit("report")  # never waited for: the writer stores it between batches
        return status, answer

    return channel.Route("POST", script_report.ROUTE, principal, handler, max_body=script_report.MAX_BODY,
                         pool=script_report.POOL)
