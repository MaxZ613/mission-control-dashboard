"""Stage 5.2 CM: the desk's commands (docs/briefs/s5-2-cm-desk-command-tool.md; plan docs/briefs/s5-2-desk-commands-plan.md).

The desk (mc-desk's bridge, by voice now) runs tools/agents_command.py, which signs one POST /desk/command with the DESK
KEY: its own principal (never the ingest token every agent can read, never the app secret), its own nonce cache, rate
bucket and pool of one, and every answer proof-checked. A command can only do what the app's own buttons do, through the
same functions. The user's choice (2026-12-01): seen, snooze and open act on a YOUR_TURN row only; on any other row
(needs you of any reason, stuck, working, idle, a launch request) they are refused (`not_allowed`), nothing changed.
An agent can read a newly made desk key, so the worst a stolen key may do is hide your-turn notices.
  * seen   (a your_turn row): the B4 seen mark at its current turn end (agents_settings, the app's "Seen" press);
  * snooze 15|60 (a your_turn row): quiet.apply_change, exactly as the app's Snooze button;
  * focus 0|30|60, or no minutes ("until I turn it off"): focus off, or on (quiet's "on again keeps its start" rule).
           The desk never changes "hold everything", and never turns focus on while it is set (focus would then hold
           needs-you alerts): refused, `not_allowed`;
  * open   (a your_turn row): a short-lived request (OPEN_TTL_S) the app reads from the attention answer, and then brings
           that row into view and selects it, never pressing anything on it; `nothing` when the app is not listening
           (no signed health poll from the app's server for APP_LISTEN_S);
  * undo --undo-of ID: only the newest desk command, only within UNDO_WINDOW_S, only when ID is its id; it puts back
           what that command changed (its one slot: a run's seen mark, a run's snooze, or focus) only when the slot
           still holds what the command left (else `nothing`: the app or another command touched it since). `open`
           has nothing to undo; an undo of an undo is refused.
  * reply  (5.2 RP, core/agents/desk_reply.py): makes a PENDING reply for one main session in your turn, which the
           user confirms in the app and pastes into the session themselves. Nothing here types into a session.
Never: approve, deny, answer, launch, stop, merge, hide, change labels or settings. No other command word exists.

Targets are the status answer's own rows (status_route.ranked_rows over the writer's candidates and the launcher's open
requests: the list the desk read). `--target oldest` is the `oldest` the status answer serves (the oldest your_turn row, a
row snoozed in force skipped; never a needs_you row), REF a row's index. Each row carries `token`, a keyed hash
(a salt this process keeps in memory, never written) over the row's id, status, reason and the moment that status began
(a your_turn row: its turn end): it changes when the row's state or its latest end changes and never reveals the run id.
`--expect TOKEN` that no longer matches the target's token is refused, nothing changed.

The key (`desk-key`, beside `app-secret` in the MissionControl folder. Known limit, and the reason for the your-turn-only
rule above: any agent can read it, as it can read the real app-secret (RP's first check: a file made in that folder
shows inside a session, and the loopback admin share reaches the real folder past the Claude app's overlay)): made
by "Pair the desk" (Settings -> Notifications -> Desk, through the signed settings route: {"desk": "pair" | "unpair"},
which since 5.2 AS also needs a Windows Hello answer: core/agents/hello_gate.py; the app key alone can't pair),
hardened like app-secret, replaced by a new pairing (which ends the old key), removed by "Unpair". Never printed, never
sent to the app, never logged.

The command log (`agents-desk.json`, beside the quiet file, written by the collector only with the same hardened writer):
at most LOG_MAX entries of time, command id, source, command, minutes, the target row's status and kind (never its label
or run id), result and a fixed reason word; plus `paired` and the open request ({"id", "run_id", "until"}: the app needs
the run id to select the row, and the file is private like the quiet file). Every call that passes the key check is
logged, accepted or refused (a body the route can't read and a rate-limited call included); a call refused before the
key check (no key, a wrong key, a replay) logs nothing: the channel answers it unsigned and never reaches this module.
The log is read back at start (its valid entries), so a collector restart keeps the history and the repeat-id guard;
a run of the same refusal (rate_limited, bad_request) is one entry with a `count`, so refused calls never push the
accepted history out. Undo stays memory only: a restart ends its window.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

from . import channel, quiet, schema, winsec

ROUTE = "/desk/command"
POOL = "desk"
MAX_BODY = 4096  # the tool's body is about 170 bytes; 5.2 RP: plus a reply of 1 to 120 printable ASCII characters (the
# desk_reply contract; JSON-escaped at most 240 bytes), so well under this cap
KEY_FILE = "desk-key"  # in the MissionControl folder, beside app-secret and ingest-token
DESK_FILE = "agents-desk.json"  # beside agents-quiet.json (the agents settings folder)
DESK_VERSION = 1
DESK_MAX_BYTES = 96 * 1024  # LOG_MAX entries are about 40 KiB
COMMANDS = ("seen", "snooze", "focus", "open", "undo", "reply")  # 5.2 RP: + reply
CAPABILITIES = COMMANDS  # the status answer's `capabilities` (5.2 RP: "reply" now that it is built)
SOURCES = ("voice", "gesture")
SNOOZE_MINUTES = (15, 60)
FOCUS_MINUTES = (0, 30, 60)  # and no minutes at all: on until turned off
ROW_COMMANDS = ("seen", "snooze", "open")  # the commands that act on a row (and so may carry `expect`)
ID_RX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")  # fullmatch (mc-desk voice/commands.py ID_PATTERN)
TOKEN_RX = re.compile(r"[A-Za-z0-9_-]{1,40}")  # fullmatch (mc-desk TOKEN_PATTERN)
TOKEN_HEX = 24  # 96 bits of the keyed hash, hex (never starts with "-": mc-desk refuses such a token)
MAX_REF = 29  # status_route.MAX_AGENT_ROWS - 1 (a test checks they match)
OLDEST = "oldest"
BODY_KEYS = frozenset({"id", "command", "source", "target", "minutes", "undo_of", "expect"})
UNDO_WINDOW_S = 120.0
OPEN_TTL_S = 30.0  # an open request the app has not acted on by then is dropped
APP_LISTEN_S = 30.0  # the app's server polls the collector's health every 10 s while the app is open
LOG_MAX = 200
LOG_SERVED = 20  # Settings -> Desk shows the newest 20
RATE_BURST = 3  # about 6 commands a minute, 3 at once: a person speaking never meets it
RATE_PER_S = 0.1
RESULTS = ("done", "nothing", "refused")
# the fixed reason words (the log's and the answer's; never a value)
REASONS = ("done", "no_change", "nothing_waiting", "not_listed", "changed", "not_allowed", "gone", "app_closed",
           "moved", "nothing_to_undo", "too_late", "not_newest", "undo_of_undo", "rate_limited", "bad_request",
           "repeat_id", "not_saved", "timed_out",
           # 5.2 RP: a reply made (waiting for the tap), tapped, sent (the user's prompt reached it), expired,
           # cancelled; two or more sessions in your turn with no ref; another reply still pending
           "waiting", "opened", "sent", "expired", "cancelled", "ambiguous", "pending")
ROW_STATUSES = ("needs_you", "working", "idle", "stuck", "your_turn")  # status_route.ROW_STATUSES
ROW_STATUSES = ROW_STATUSES + ("done",)  # 5.3 E2b item 8 (status_route's; a done row is never a desk target)
ROW_KINDS = ("claude", "gemini", "antigravity", "launch", "loop", "other")  # status_route.ROW_KINDS


class DeskError(ValueError):
    """A desk change that is not one of the shapes. The message names the rule, never a value."""


# --- the key ---------------------------------------------------------------------------------------------------------------
def key_path(secret_dir: Path) -> Path:
    return Path(secret_dir) / KEY_FILE


def write_key(secret_dir: Path, *, token_source=secrets.token_bytes, harden=None, check=None) -> None:
    """A new desk key (a new pairing ends the old one): an exclusive hardened temp file, flushed, then os.replace over
    the old key, then checked private. Raises OSError / winsec errors; nothing is printed or logged."""
    path = key_path(secret_dir)
    temp = path.with_name(f"{KEY_FILE}.{secrets.token_hex(6)}.tmp")
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(token_source(32).hex().encode("ascii") + b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        (harden or winsec.harden_file)(temp)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    (check or winsec.check_private)(path)


def remove_key(secret_dir: Path) -> bool:
    """Unpair: the key file goes. True when there was one."""
    try:
        os.unlink(key_path(secret_dir))
        return True
    except FileNotFoundError:
        return False


class DeskPrincipal:
    """The DESK principal: a valid X-MC-Auth signature made with the desk key, against this principal's OWN nonce cache.
    The key file is read again (its ACL checked again) whenever its size or mtime changes, so pairing and unpairing take
    effect at once; a missing file, a failed check, a malformed key, or a key equal to the app secret or the ingest token
    (`forbidden`: a planted copy) refuses everything (fail closed). The rate bucket is taken after the MAC and before
    the nonce is kept (hook_ingest.IngestPrincipal's A8 rule), so a key holder sending too fast gets 429s and cannot
    fill the nonce cache; the handler logs those calls."""
    optional = False

    def __init__(self, secret_dir: Path, *, forbidden=(), nonces: channel.NonceCache | None = None, check=None,
                 bucket=None):
        self._path = key_path(secret_dir)
        self._forbidden = tuple(k for k in forbidden if isinstance(k, (bytes, bytearray)))
        self._check = check or winsec.check_private
        self._nonces = nonces or channel.NonceCache()
        from .status_route import RateBucket
        self.bucket = bucket or RateBucket(RATE_BURST, RATE_PER_S)
        self._lock = threading.Lock()
        self._key, self._sig = None, None

    def _stat(self):
        try:
            st = os.stat(self._path)
        except OSError:
            return None
        return (st.st_size, st.st_mtime_ns, getattr(st, "st_ino", 0))

    def key(self) -> bytes | None:
        sig = self._stat()
        if sig is None:
            with self._lock:
                self._key, self._sig = None, None
            return None
        with self._lock:
            if sig != self._sig:
                try:
                    self._check(self._path)
                    key = _read_key(self._path)
                except (winsec.NotPrivate, winsec.SecurityError, OSError):
                    key = None
                if key is not None and any(hmac.compare_digest(key, bad) for bad in self._forbidden):
                    key = None
                self._key, self._sig = key, (sig if key is not None else None)
            return self._key

    def check(self, request) -> bool:
        key = self.key()
        limited: list = []

        def admit() -> bool:
            if self.bucket.take():
                return True
            limited.append(True)
            return False

        class _Nonces:
            full = False

            def __init__(self, add):
                self.add = add

        def add(nonce: str, ts_ms: int) -> bool:
            return self._nonces.add(nonce, ts_ms, admit) or bool(limited)

        ok = key is not None and channel.verify_request(key, request.headers.get(channel.AUTH_HEADER), request.method,
                                                        request.path, request.body, _Nonces(add))
        request.rate_limited = ok and bool(limited)
        request.authed = ok
        request.busy = not ok and self._nonces.full
        request.desk_key = key if ok else None
        return ok

    def response_proof(self, request, status: int, body: bytes) -> str | None:
        key = getattr(request, "desk_key", None)
        return channel.sign_response(key, request.headers.get(channel.AUTH_HEADER), status, body) \
            if request.authed and key is not None else None


def _read_key(path: Path) -> bytes | None:
    try:
        with open(path, "rb") as handle:
            text = handle.read(130).decode("ascii", "replace")
    except OSError:
        return None
    text = text.removesuffix("\n").removesuffix("\r")
    return bytes.fromhex(text) if channel.HEX64_RX.fullmatch(text) else None


# --- the body --------------------------------------------------------------------------------------------------------------
def _int(value, allowed) -> bool:
    return type(value) is int and value in allowed


def parse_body(body) -> dict | None:
    """The command as the route takes it, or None. Strict: exactly BODY_KEYS, enums and small ints only, the tool's own
    rules (minutes in the command's own set, `undo_of` only and always on undo, `expect` only on a row command).
    5.2 RP: a `reply` body has BODY_KEYS plus `text`, by its own rules (desk_reply.parse_body)."""
    if isinstance(body, dict) and body.get("command") == "reply":
        from . import desk_reply
        return desk_reply.parse_body(body)
    if not isinstance(body, dict) or set(body) != BODY_KEYS:
        return None
    cid, command, source, target = body["id"], body["command"], body["source"], body["target"]
    minutes, undo_of, expect = body["minutes"], body["undo_of"], body["expect"]
    if not isinstance(cid, str) or not ID_RX.fullmatch(cid) or command not in COMMANDS or source not in SOURCES:
        return None
    if not (target == OLDEST or _int(target, range(MAX_REF + 1))):
        return None
    if command == "snooze":
        if not _int(minutes, SNOOZE_MINUTES):
            return None
    elif command == "focus":
        if minutes is not None and not _int(minutes, FOCUS_MINUTES):
            return None
    elif minutes is not None:
        return None
    if (command == "undo") != (undo_of is not None):
        return None
    if undo_of is not None and (not isinstance(undo_of, str) or not ID_RX.fullmatch(undo_of)):
        return None
    if expect is not None and (command not in ROW_COMMANDS or not isinstance(expect, str)
                               or not TOKEN_RX.fullmatch(expect)):
        return None
    return {"id": cid, "command": command, "source": source, "target": target, "minutes": minutes,
            "undo_of": undo_of, "expect": expect}


# --- row tokens and targets ------------------------------------------------------------------------------------------------
def row_token(salt: bytes, key: str, status: str, reason, began) -> str:
    """A row's opaque token: a keyed hash over its id (a run id or a launch request id), status, reason and the moment
    that status began. Never the id in clear: without the salt (this process's memory) it can't be matched to one."""
    message = "\0".join(("mc-desk-row-v1", str(key), str(status), reason or "", began or "")).encode("utf-8")
    return hmac.new(salt, message, hashlib.sha256).hexdigest()[:TOKEN_HEX]


class Target(NamedTuple):
    ref: int
    key: str  # the run id (or a launch request's id): never served
    row: dict  # the served row
    began: str | None  # when the row's status began (a your_turn row: its turn end)
    seconds: float  # in that status
    request: bool  # an open launch request (no run to act on)
    token: str
    parent: str | None = None  # 5.2 RP: the row's parent run id on either edge (a reply: main sessions only), never served
    project: str | None = None  # 5.2 RP: the run's project hash (a reply never goes to a loop repo's session), never served


def targets_of(ranked, parts, open_asks, salt: bytes) -> list[Target] | None:
    """The served rows as targets, in their served order (`ranked`: status_route.ranked_rows' (id, row) pairs; None
    while the writer has no list yet)."""
    if ranked is None:
        return None
    found = parts.get("agents") if isinstance(parts, dict) else None
    cands = {c.run_id: c for c in found} if isinstance(found, tuple) else {}
    asks = {str(a.get("request_id")): a for a in open_asks if isinstance(a, dict)}
    out = []
    for ref, (key, row) in enumerate(ranked):
        cand = cands.get(key)
        if cand is not None:
            began, seconds, request = getattr(cand, "began", None), float(cand.seconds), False
        else:
            age = asks.get(key, {}).get("age_s")
            began, seconds, request = None, float(age) if type(age) in (int, float) else 0.0, True
        out.append(Target(ref, key, row, began, seconds, request,
                          row_token(salt, key, row["status"], row.get("reason"), began),
                          (getattr(cand, "edge", None) or cand.parent_id) if cand is not None else None,
                          getattr(cand, "project", None) if cand is not None else None))
    return out


def snoozed_keys(targets: list[Target], state: quiet.QuietState, now: datetime) -> frozenset:
    """The run rows whose snooze is in force now (quiet.snoozed_now, each row's status start as its anchor)."""
    anchors = {t.key: t.began or "" for t in targets if not t.request}
    return frozenset(quiet.snoozed_now(state, anchors, now))


def oldest(targets: list[Target] | None, state: quiet.QuietState, now: datetime) -> Target | None:
    """What `--target oldest` resolves to: the longest-waiting your_turn row (the first in the served order on a tie), a
    row snoozed in force skipped (else a second "snooze" would hit the same row again). Never a needs_you row, a stuck
    row or a launch request (the user's choice: the desk acts on your-turn rows only). None: no such row."""
    if not targets:
        return None
    held = snoozed_keys(targets, state, now)
    rows = [t for t in targets if t.row["status"] == "your_turn" and t.key not in held and not t.request]
    return max(rows, key=lambda t: (t.seconds, -t.ref)) if rows else None


def served_rows(targets: list[Target]) -> list[dict]:
    """The rows as the status answer serves them: each with its `token`."""
    return [{**t.row, "token": t.token} for t in targets]


# --- the command log and the desk file ---------------------------------------------------------------------------------------
def to_ts(moment: datetime) -> str:
    return quiet.to_ts(moment)


def log_entry(at: datetime, cid, source, command, minutes, target: Target | None, result: str, reason: str, *,
              length: int | None = None) -> dict:
    """One log entry: fixed words, numbers and the command id only (never a label, a run id or a token). 5.2 RP: a
    reply's entries carry its `length` (characters), never its words."""
    status = target.row.get("status") if target is not None else None
    kind = target.row.get("kind") if target is not None else None
    return {"at": to_ts(at), "id": cid if isinstance(cid, str) and ID_RX.fullmatch(cid) else None,
            "source": source if source in SOURCES else None, "command": command if command in COMMANDS else None,
            "minutes": minutes if type(minutes) is int and 0 <= minutes <= 60 else None,
            "status": status if status in ROW_STATUSES else None, "kind": kind if kind in ROW_KINDS else None,
            "result": result if result in RESULTS else "refused", "reason": reason if reason in REASONS else "bad_request",
            "count": 1, "length": length if type(length) is int and 1 <= length <= MAX_LENGTH else None}


MAX_LENGTH = 120  # desk_reply.TEXT_MAX (a test checks they match)
FOLDED = ("rate_limited", "bad_request")  # refusals folded into one entry while they come one after another
MAX_FOLDED = 1_000_000


def folds(last: dict, entry: dict) -> bool:
    """`entry` (a rate-limited call or a body the route can't read) repeats the newest entry's refusal: it is counted
    there instead of pushing older history out of the bounded log."""
    return entry["reason"] in FOLDED and entry["result"] == "refused" and last["reason"] == entry["reason"] \
        and last["result"] == "refused"


def valid_entry(raw) -> dict | None:
    """A log entry read back (server.py's side): exactly the fields, each in its enum or pattern, else dropped. 5.2 RP:
    + `length` (a reply's characters, else null); an entry written before RP has none (read as null)."""
    keys = ("at", "id", "source", "command", "minutes", "status", "kind", "result", "reason", "count")
    if isinstance(raw, dict) and set(raw) == set(keys):
        raw = {**raw, "length": None}
    if not isinstance(raw, dict) or set(raw) != {*keys, "length"}:
        return None
    length = raw["length"]
    if length is not None and not (type(length) is int and 1 <= length <= MAX_LENGTH):
        return None
    at, cid = raw["at"], raw["id"]
    if quiet.parse_ts(at) is None or (cid is not None and (not isinstance(cid, str) or not ID_RX.fullmatch(cid))):
        return None
    if raw["source"] not in (*SOURCES, None) or raw["command"] not in (*COMMANDS, None):
        return None
    minutes = raw["minutes"]
    if minutes is not None and not (type(minutes) is int and 0 <= minutes <= 60):
        return None
    if raw["status"] not in (*ROW_STATUSES, None) or raw["kind"] not in (*ROW_KINDS, None):
        return None
    if raw["result"] not in RESULTS or raw["reason"] not in REASONS:
        return None
    if type(raw["count"]) is not int or not 1 <= raw["count"] <= MAX_FOLDED:
        return None
    return {**{k: raw[k] for k in keys}, "length": length}


def valid_open(raw, now: datetime) -> dict | None:
    """The open request read back, while it lasts: {"id", "run_id", "until"}, else None."""
    if not isinstance(raw, dict) or set(raw) != {"id", "run_id", "until"}:
        return None
    cid, run_id, until = raw["id"], raw["run_id"], raw["until"]
    if not isinstance(cid, str) or not ID_RX.fullmatch(cid) or not isinstance(run_id, str) \
            or not schema.UUID_RX.fullmatch(run_id) or quiet.parse_ts(until) is None:
        return None
    if until <= to_ts(now) or until > to_ts(now + timedelta(seconds=OPEN_TTL_S + 60)):
        return None
    return {"id": cid, "run_id": run_id, "until": until}


def desk_path(settings_path: Path) -> Path:
    return Path(settings_path).with_name(DESK_FILE)


def _reject_constant(_name):
    raise ValueError("non-finite number")


def _read_doc(path: Path | None, check) -> dict | None:
    """The desk file's document, or None (missing, oversized, unreadable, non-private, malformed, another version)."""
    if path is None:
        return None
    try:
        if not os.path.isfile(path) or os.path.islink(path) or os.path.getsize(path) > DESK_MAX_BYTES:
            return None
        (check or winsec.check_private)(path)
        with open(path, "rb") as handle:
            doc = json.loads(handle.read(DESK_MAX_BYTES + 1).decode("utf-8"), parse_constant=_reject_constant)
    except (OSError, ValueError, RecursionError, winsec.NotPrivate, winsec.SecurityError):
        return None
    if not isinstance(doc, dict) or type(doc.get("version")) is not int or doc.get("version") != DESK_VERSION:
        return None
    return doc


def load_log(path: Path | None, *, check=None) -> list[dict]:
    """The collector's log at start: the file's valid entries (valid_entry), the newest LOG_MAX, oldest first."""
    doc = _read_doc(path, check)
    log = doc.get("log") if doc is not None and isinstance(doc.get("log"), list) else []
    return [e for e in (valid_entry(x) for x in log[-LOG_MAX:]) if e is not None]


def load_view(path: Path | None, now: datetime, *, check=None) -> dict:
    """What the attention answer serves under `desk`: {"paired", "recent": the newest LOG_SERVED entries, newest first,
    "open": the open request while it lasts}. A missing, oversized, unreadable, non-private or malformed file is "not
    paired, nothing logged": never an error. 5.2 RP: + "reply", the marker of a pending reply while it lasts ({"id",
    "until"}, never its words)."""
    from . import desk_reply
    empty = {"paired": False, "recent": [], "open": None, "reply": None}
    doc = _read_doc(path, check)
    if doc is None:
        return empty
    log = doc.get("log") if isinstance(doc.get("log"), list) else []
    recent = [e for e in (valid_entry(x) for x in log[-LOG_MAX:]) if e is not None][-LOG_SERVED:][::-1]
    return {"paired": doc.get("paired") is True, "recent": recent, "open": valid_open(doc.get("open"), now),
            "reply": desk_reply.valid_marker(doc.get("reply"), now)}


@dataclasses.dataclass
class UndoRecord:
    """The newest desk command: what `undo` may reverse (its one slot, what it was before, what the command left)."""
    id: str
    command: str
    at: float  # monotonic
    undoable: bool = False
    slot: tuple | None = None  # ("seen", run id) | ("snooze", run id) | ("focus",)
    before: object = None
    after: object = None


class DeskState:
    """The collector's desk state: the log (memory, written to the desk file on each change), the newest command (for
    undo, memory only: a restart ends the undo window), the open request, when the app was last heard, the salt of
    the row tokens (memory only) and the pairing. `secret_dir` None (the demo): pairing is a flag in memory, no key."""

    def __init__(self, secret_dir: Path | None, settings_path: Path | None, *, mono=time.monotonic,
                 wall=lambda: datetime.now(timezone.utc), harden=None, check=None, demo: bool = False):
        self.secret_dir = Path(secret_dir) if secret_dir is not None else None
        self.path = desk_path(settings_path) if settings_path is not None else None
        self.mono, self.wall = mono, wall
        self.harden, self.check = harden, check
        self.demo = demo
        self.salt = secrets.token_bytes(32)
        # the log survives a restart (history, and the repeat-id guard): the file's valid entries, oldest first
        self.log: list[dict] = load_log(self.path, check=check)
        self.last: UndoRecord | None = None
        self.open_req: dict | None = None
        self.app_seen: float | None = None
        self._paired_flag = False  # (secret_dir None only)
        self.lock = threading.RLock()
        self.save_failures = 0
        from .desk_reply import ReplyState
        self.reply = ReplyState()  # 5.2 RP: the pending reply (memory only: its words are never written)

    # --- pairing ---
    def paired(self) -> bool:
        if self.secret_dir is None:
            return self._paired_flag
        return key_path(self.secret_dir).is_file()

    def pair(self) -> None:
        with self.lock:
            if self.secret_dir is None:
                self._paired_flag = True
            else:
                write_key(self.secret_dir, harden=self.harden, check=self.check)
            self.last = None  # a new key: nothing the old key did can be undone with it
            self.reply.pending = None  # 5.2 RP: nor confirmed
            self.save()

    def unpair(self) -> None:
        with self.lock:
            if self.secret_dir is None:
                self._paired_flag = False
            else:
                remove_key(self.secret_dir)
            self.last, self.open_req = None, None
            self.reply.pending = None  # 5.2 RP: an unpaired desk's reply is never confirmed
            self.save()

    def reset(self) -> None:
        """The demo's reset: not paired, nothing logged, nothing to undo, open or confirm."""
        from .desk_reply import ReplyState
        with self.lock:
            self._paired_flag = False
            self.log, self.last, self.open_req = [], None, None
            self.reply = ReplyState()
            self.save()

    # --- the app ---
    def heard_app(self) -> None:
        self.app_seen = self.mono()

    def app_listening(self) -> bool:
        if self.demo:
            return True  # the demo server's app is the browser the e2e drives
        return self.app_seen is not None and self.mono() - self.app_seen <= APP_LISTEN_S

    # --- the log ---
    def record(self, entry: dict) -> None:
        with self.lock:
            last = self.log[-1] if self.log else None
            if last is not None and folds(last, entry):  # a run of the same refusal is one entry with a count
                self.log = self.log[:-1] + [{**entry, "count": min(MAX_FOLDED, last["count"] + 1)}]
            else:
                self.log = (self.log + [entry])[-LOG_MAX:]
            self.save()

    def doc(self) -> dict:
        now = self.wall()
        live = self.open_req if self.open_req is not None and self.open_req["until"] > to_ts(now) else None
        from .desk_reply import marker
        return {"version": DESK_VERSION, "paired": self.paired(), "log": list(self.log), "open": live,
                "reply": marker(self, now)}  # 5.2 RP: {"id", "until"} only, never the words

    def save(self) -> bool:
        """The desk file, atomically (agents_settings._write: hardened, checked private). False when it failed (the
        state stays in memory; counted, never logged with a value)."""
        if self.path is None:
            return True
        from .agents_settings import _write
        try:
            _write(self.path, json.dumps(self.doc(), separators=(",", ":")).encode("utf-8"), harden=self.harden,
                   check=self.check)
            return True
        except (OSError, winsec.NotPrivate, winsec.SecurityError):
            self.save_failures += 1
            return False


def salt_of(collector) -> bytes:
    """The row tokens' salt: the collector's desk state's (memory only), else one kept on the collector itself."""
    state = getattr(collector, "desk", None)
    if isinstance(state, DeskState):
        return state.salt
    salt = getattr(collector, "desk_salt", None)
    if not isinstance(salt, bytes):
        salt = collector.desk_salt = secrets.token_bytes(32)
    return salt


# --- pairing through the settings route --------------------------------------------------------------------------------------
def is_pairing_change(body) -> bool:
    return isinstance(body, dict) and set(body) == {"desk"}


def normalize_pairing(body) -> dict | None:
    """{"desk": "pair" | "unpair"} exactly, else None (server.py checks the shape with this before forwarding)."""
    if is_pairing_change(body) and body["desk"] in ("pair", "unpair"):
        return {"desk": body["desk"]}
    return None


def pairing_command(state: "DeskState | None", body) -> tuple[int, dict]:
    """Run on the collector's writer thread for the settings route. Only the key file and the desk file change."""
    change = normalize_pairing(body)
    if change is None:
        return 400, {"error": "invalid request"}
    if state is None:
        return 503, {"error": "desk unavailable"}
    try:
        state.pair() if change["desk"] == "pair" else state.unpair()
    except (OSError, winsec.NotPrivate, winsec.SecurityError):
        return 500, {"error": "settings not saved"}
    return 200, {"ok": True, "paired": state.paired()}


# --- running a command ---------------------------------------------------------------------------------------------------------
def answer(cid: str, result: str, reason: str, undo: bool = False) -> tuple[int, dict]:
    return 200, {"ok": result != "refused", "id": cid, "result": result, "undo": bool(undo), "reason": reason}


def refuse_unread(state: DeskState, body, reason: str) -> None:
    """Log a call the route answers before running it (a body it can't read, a rate-limited call): whatever fields of
    the body are well-formed, nothing else."""
    body = body if isinstance(body, dict) else {}
    state.record(log_entry(state.wall(), body.get("id"), body.get("source"), body.get("command"), body.get("minutes"),
                           None, "refused", reason))


def _targets(host, now: datetime) -> tuple[list[Target] | None, quiet.QuietState]:
    from . import status_route
    parts = getattr(host, "status_counts", None)
    launcher = getattr(host, "launcher", None)
    snap = launcher.snapshot() if launcher is not None else {}
    asks = [a for a in (snap.get("requests") or [] if isinstance(snap, dict) else []) if isinstance(a, dict)]
    ranked = status_route.ranked_rows(parts, asks)
    return targets_of(ranked, parts, asks, salt_of(host)), host.settings.quiet


def resolve(targets: list[Target] | None, state: quiet.QuietState, target, now: datetime) -> tuple[Target | None, str]:
    """(the row, "") or (None, the reason word)."""
    if target == OLDEST:
        found = oldest(targets, state, now)
        return (found, "") if found is not None else (None, "nothing_waiting")
    if targets is None or not 0 <= target < len(targets):
        return None, "not_listed"
    return targets[target], ""


def run(host, body: dict, now: datetime | None = None, abandoned: threading.Event | None = None) -> tuple[int, dict]:
    """One parsed command (parse_body's dict) on the collector's writer thread (`host`: the collector, or the demo's
    stand-in). Every outcome is logged. The answer: {"ok", "id", "result", "undo", "reason"}. `abandoned`: set by the
    route when it stopped waiting (the tool was told "not done"), so a command the writer reaches later never acts."""
    state: DeskState = host.desk
    now = now or state.wall()
    cid, command = body["id"], body["command"]
    with state.lock:
        if any(e.get("id") == cid for e in state.log):
            refuse_unread(state, {k: body[k] for k in ("source", "command", "minutes")}, "repeat_id")
            return 400, {"error": "bad request"}
        if abandoned is not None and abandoned.is_set():
            state.record(log_entry(now, cid, body["source"], command, body["minutes"], None, "refused", "timed_out"))
            return 503, {"error": "busy"}
        if command == "reply":  # 5.2 RP: a pending reply only (core/agents/desk_reply.py); nothing is typed anywhere
            from . import desk_reply
            return desk_reply.request(host, state, body, now)
        if command == "undo":
            result, reason, target = _undo(host, state, body["undo_of"], now)
            state.last = UndoRecord(cid, "undo", state.mono())
            state.record(log_entry(now, cid, body["source"], command, None, target, result, reason))
            return answer(cid, result, reason)
        target = None
        if command in ROW_COMMANDS:
            targets, held = _targets(host, now)
            target, why = resolve(targets, held, body["target"], now)
            if target is None:
                expect_missed = body["expect"] is not None
                result, reason = ("refused", "changed") if expect_missed and why == "nothing_waiting" else \
                    ("nothing", why) if why == "nothing_waiting" else ("refused", why)
                return _finish(state, body, None, result, reason, UndoRecord(cid, command, state.mono()), now)
            if body["expect"] is not None and not hmac.compare_digest(body["expect"], target.token):
                return _finish(state, body, target, "refused", "changed", UndoRecord(cid, command, state.mono()), now)
            if not desk_may_act(target):  # the user's choice: your-turn rows only, never what waits on the user
                return _finish(state, body, target, "refused", "not_allowed", UndoRecord(cid, command, state.mono()),
                               now)
        record = UndoRecord(cid, command, state.mono())
        handler = {"seen": _seen, "snooze": _snooze, "focus": _focus, "open": _open}[command]
        result, reason = handler(host, state, body, target, now, record)
        return _finish(state, body, target, result, reason, record, now)


def _finish(state: DeskState, body: dict, target, result: str, reason: str, record: UndoRecord,
            now: datetime) -> tuple[int, dict]:
    state.last = record  # the newest desk command, whatever its result
    state.record(log_entry(now, body["id"], body["source"], body["command"], body["minutes"], target, result, reason))
    return answer(body["id"], result, reason, record.undoable and result == "done")


def _apply(host, change: dict) -> tuple[str, str]:
    """One change through the collector's own settings route handler (the app's buttons' path): ("done"|"nothing", "")
    or ("nothing", "gone") for a run the collector no longer holds, ("refused", "not_saved") when it could not be saved."""
    status, payload = host._settings_command(change)
    if status == 200:
        return ("nothing", "no_change") if payload.get("result") == "nothing" else ("done", "done")
    if status == 400 and payload.get("error") == "unknown run":
        return "nothing", "gone"
    return "refused", "not_saved"


def _snooze_of(settings, run_id: str):
    return next((tuple(s) for s in settings.quiet.snoozes if s[0] == run_id), None)


def desk_may_act(target: Target) -> bool:
    """The user's choice (2026-12-01): a row command acts on a your_turn row only. An agent can read a newly made desk
    key, so the worst a stolen key may do is hide your-turn notices: never anything waiting on the user."""
    return not target.request and target.row["status"] == "your_turn"


def _seen(host, state, body, target: Target, now, record) -> tuple[str, str]:
    """B4's seen mark at the (your_turn) row's current turn end."""
    if quiet.parse_ts(target.began) is None:
        return "nothing", "no_change"
    before = host.settings.seen_map().get(target.key)
    result, reason = _apply(host, {"run_id": target.key, "turn_ended_at": target.began})
    if result == "done":
        record.undoable, record.slot = True, ("seen", target.key)
        record.before, record.after = before, target.began
    return result, reason


def _snooze(host, state, body, target: Target, now, record) -> tuple[str, str]:
    """quiet.apply_change's snooze, exactly as the app's button, on a (your_turn) row."""
    before = _snooze_of(host.settings, target.key)
    result, reason = _apply(host, {"snooze": target.key, "minutes": body["minutes"]})
    if result == "done":
        record.undoable, record.slot = True, ("snooze", target.key)
        record.before, record.after = before, _snooze_of(host.settings, target.key)
    return result, reason


def _focus(host, state, body, target, now, record) -> tuple[str, str]:
    """0: focus off; 30 or 60: on for that long; no minutes: on until turned off (quiet's own rules). The desk never
    touches "hold everything", and never turns focus on while it is set (focus would then hold needs-you alerts)."""
    minutes = body["minutes"]
    if minutes != 0 and host.settings.quiet.hold_all:
        return "refused", "not_allowed"
    before = quiet.focus_now(host.settings.quiet, now)
    change = {"focus": "off"} if minutes == 0 else {"focus": "on", "minutes": minutes}
    result, reason = _apply(host, change)
    if result == "done":
        record.undoable, record.slot = True, ("focus",)
        record.before, record.after = before, host.settings.quiet.focus
    return result, reason


def _open(host, state, body, target: Target, now, record) -> tuple[str, str]:
    """A short-lived request for the app to bring the (your_turn) row into view and select it (never to press anything
    on it)."""
    if not state.app_listening():
        return "nothing", "app_closed"
    state.open_req = {"id": body["id"], "run_id": target.key, "until": to_ts(now + timedelta(seconds=OPEN_TTL_S))}
    return "done", "done"


def _undo(host, state: DeskState, undo_of: str, now: datetime) -> tuple[str, str, None]:
    """Only the newest desk command, within UNDO_WINDOW_S, only its own slot, only while the slot holds what it left."""
    last = state.last
    if last is None or last.id != undo_of:
        return "refused", "not_newest", None
    if last.command == "undo":
        return "refused", "undo_of_undo", None
    if last.command == "reply":  # 5.2 RP: cancels a reply still pending (before the tap); never one already opened
        from . import desk_reply
        result, reason = desk_reply.undo(state, undo_of)
        return result, reason, None
    if state.mono() - last.at > UNDO_WINDOW_S:
        return "refused", "too_late", None
    if not last.undoable or last.slot is None:
        return "nothing", "nothing_to_undo", None
    settings = host.settings
    kind = last.slot[0]
    if kind == "seen":
        run_id = last.slot[1]
        if settings.seen_map().get(run_id) != last.after:
            return "nothing", "moved", None
        if last.before is None:
            new = dataclasses.replace(settings, seen=tuple(m for m in settings.seen if m[0] != run_id))
            return _stored(host, new, "seen")
        result, reason = _apply(host, {"run_id": run_id, "turn_ended_at": last.before})
        return ("done", "done", None) if result == "done" else (result, reason, None)
    if kind == "snooze":
        run_id = last.slot[1]
        if _snooze_of(settings, run_id) != last.after:
            return "nothing", "moved", None
        before = last.before if last.before is not None and last.before[2] > to_ts(now) else None
        if before is None:  # no earlier snooze in time: the app's own "Wake now"
            result, reason = _apply(host, {"wake": run_id})
            return ("done", "done", None) if result == "done" else (result, reason, None)
        snoozes = tuple(s for s in settings.quiet.snoozes if s[0] != run_id) + (before,)
        return _stored(host, dataclasses.replace(settings, quiet=dataclasses.replace(settings.quiet, snoozes=snoozes)),
                       "quiet")
    if settings.quiet.focus != last.after:
        return "nothing", "moved", None
    before = last.before
    if before is not None and before[1] is not None and before[1] <= to_ts(now):
        before = None  # (a timed focus that ran out meanwhile stays off)
    if before is not None and settings.quiet.hold_all:  # never turn focus back on while it would hold needs-you
        return "refused", "not_allowed", None
    if before is None:  # focus was off: the app's own "Turn off focus"
        result, reason = _apply(host, {"focus": "off"})
        return ("done", "done", None) if result == "done" else (result, reason, None)
    return _stored(host, dataclasses.replace(settings, quiet=dataclasses.replace(settings.quiet, focus=before)),
                   "quiet")


def _stored(host, new, which: str) -> tuple[str, str, None]:
    """Put back an undone slot with the collector's own writer (`host.desk_store`): only what the shared shapes can't
    say (a replaced snooze or focus period put back, a seen mark removed). Never over a settings file it can't read."""
    if getattr(host.settings, "status", None) == "invalid":
        return "refused", "not_saved", None
    try:
        host.desk_store(new, which)
    except (OSError, winsec.NotPrivate, winsec.SecurityError):
        return "refused", "not_saved", None
    return "done", "done", None


# --- the route -------------------------------------------------------------------------------------------------------------------
COMMAND_WAIT_S = 4.0  # the tool waits 8 s for an answer (agents_command.TIMEOUT_S)


def desk_route(collector, principal: DeskPrincipal) -> channel.Route:
    """POST /desk/command on the DESK principal, its own pool of one. A rate-limited call (the principal's bucket) is
    429; a body the route can't read is 400; both are logged here (this thread, under the desk lock: the desk file is
    not the store). A command runs on the writer thread (the tracker, the settings and their files are the writer's)."""

    def handler(request):
        body = request.json
        request.json = request.body = None
        state = getattr(collector, "desk", None)
        if not isinstance(state, DeskState):
            return 503, {"error": "busy"}
        if getattr(request, "rate_limited", False):
            refuse_unread(state, body, "rate_limited")
            return 429, {"error": "rate limited"}
        if collector.stop.is_set():
            return 503, {"error": "shutting down"}
        parsed = parse_body(body)
        if parsed is None:
            refuse_unread(state, body, "bad_request")
            return 400, {"error": "bad request"}
        abandoned = threading.Event()
        future = collector.submit("desk", body=parsed, abandoned=abandoned)
        deadline = time.monotonic() + COMMAND_WAIT_S
        while time.monotonic() < deadline:
            try:
                return future.result(timeout=0.25)
            except TimeoutError:
                if collector.done.is_set():
                    abandoned.set()
                    return 503, {"error": "shutting down"}
        abandoned.set()  # the writer never acts on it now (desk.run checks this first, under the desk lock)
        with state.lock:
            pass  # a command the writer already started (it holds the lock) finishes first: then its real answer
        try:
            return future.result(timeout=1.0)
        except TimeoutError:
            return 503, {"error": "busy"}

    return channel.Route("POST", ROUTE, principal, handler, max_body=MAX_BODY, pool=POOL)
