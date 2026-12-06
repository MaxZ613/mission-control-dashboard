"""Stage 4 B1: the presence proof on the collector's side (docs/briefs/s4-b1-presence.md). Stdlib only.

The desktop app holds a Windows Hello key (RSA-2048, made by KeyCredentialManager; the private half never leaves the TPM or
Windows). The collector holds only its PUBLIC half, in `<store folder>\\presence-key.json`, and checks signatures by it:

  * The signed bytes are always `purpose \\0 message`, with `purpose` from a fixed list (PURPOSES) and `message` fields
    joined by `\\0` (`message()`: printable ASCII only, so two different requests can never encode to the same bytes).
  * The key is X.509 SubjectPublicKeyInfo DER, read by a strict, minimal parser (`parse_spki`): RSA only, exact lengths,
    minimal length and integer encodings, no trailing bytes, exactly 2048 bits and e = 65537.
  * The signature is RSASSA-PKCS1-v1_5 with SHA-256, checked by building the FULL expected encoding and comparing it in
    constant time (`verify_signature`). The signature's padding is never parsed, so no "garbage after the digest" or
    short-padding forgery can pass. (B0: Chromium accepts only PKCS#1 v1.5 for these keys; the user's hand check
    confirms it with one real signature. If it turns out to be PSS, the fix round switches to PSS ONLY.)

The rules (plan §4, brief "Build" 2; second review item 1):
  * The state (`presence-state.json`, next to the key file) holds the tamper baseline AND the last ACCEPTED key's SPKI.
    Once loaded, the copy in memory wins over the file for as long as the collector runs.
  * The first key is accepted without a proof ONLY when nothing was ever enrolled, or the last key was removed through
    /presence/remove: no key file, a baseline of "absent" and presence not off. After a deletion, a swap, a planted file
    or an untrusted state file, presence stays OFF until the user acts.
  * Every other enrolment needs a signature by the last ACCEPTED key (never the key file's own key, which anyone who can
    write the file chooses) over `mc-enrol-v1 \\0 nonce \\0 <new key's fingerprint>`, the nonce a challenge bound to that
    fingerprint (no replay). In practice that is the same key re-confirmed after a tamper alert: Rust signs only over
    this device's own key, under one fixed Hello key name, so a NEW Hello key (a new PC) always needs the recovery below.
    When no accepted key is known (a key planted before the first start, an unreadable state file), there is no way
    back but the recovery below. Every accepted enrolment raises an alert. The demo key is refused outside demo mode.
  * Tamper: the SHA-256 of the key file as the last accepted enrolment (or removal) left it is the baseline. Any other
    content turns presence OFF and raises an alert. It is compared on every use, and read from the file at start, so a
    swap of the key file alone while the collector is down is caught at its next start. verify() also requires the key
    file's key to BE the accepted key.
  * Challenges (shared with B7): 128-bit nonces in memory only, single use, CHALLENGE_TTL_S, bound to a purpose and a
    value (a fingerprint, a launch id), a separate pool per purpose.
  * Recovery (a lost Hello key, a new PC, a planted key): with the collector STOPPED, delete BOTH files by hand; the next
    start is a first start. That is exactly the power a same-user agent has, too.

This is DETECTION, not prevention, stated plainly. An agent that runs as the same user (Python, any command) can:
  * NOT DETECTED: stop the collector (/shutdown, or end the process) and rewrite BOTH files (its own key, a baseline that
    matches it, a clean alert list): the next start trusts them, and the collector accepts that agent's signatures. Only
    the desktop app notices, because it compares the collector's key with the key this device's Hello actually holds
    (`presence_status` in frontend/src-tauri/src/presence.rs, which needs neither file): Settings → Security shows the
    mismatch. An agent can also enrol its own key before the user ever does (the first-key rule), shown the same way.
  * DETECTED (presence goes off and stays off, an alert is raised): any change to the key file while the collector runs
    or alone while it is down (a swap, a deletion, a garbled file), a planted key with no state, an unreadable state
    file, a state file rewritten ALONE while it is down (another key named as accepted: the key file isn't that key).
The only real anchor would be TPM key attestation (the collector checking that the key lives in this PC's TPM and
belongs to Hello): not built; a future option (the report's threat table).

Nothing here logs a key, a signature, a nonce or a fingerprint: counts and fixed words only.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import agents_settings, winsec

log = logging.getLogger("core.agents.presence")

KEY_FILE = "presence-key.json"
STATE_FILE = "presence-state.json"
FILE_VERSION = 1

PURPOSES = ("mc-launch-v1", "mc-enrol-v1", "mc-remove-v1")  # the only purposes a signature can be for
RESERVED_PURPOSES = ("mc-approve-v1",)  # 4a-2's dashboard approvals, if ever built: refused until then
ENROL, REMOVE, LAUNCH = "mc-enrol-v1", "mc-remove-v1", "mc-launch-v1"
# B8a (docs/briefs/s4-b8-templates.md H2): a launch-settings change (template ref, launch repos, the limits; A1) needs
# Hello too: `change_id \0 nonce \0 <64 lowercase hex>`, the same shape as a launch; B8a's /launch/settings/prepare
# issues SETTINGS itself (bound to the change id), like /launch/prepare issues LAUNCH.
SETTINGS = "mc-settings-v1"
PURPOSES = PURPOSES + (SETTINGS,)
# 5.2 D3 (docs/briefs/s5-2-d3-states.md; DX report (d)): each promotion move has its own purpose, all over B7's hash-bound
# shape `prepare_id \0 nonce \0 sha256(summary)`, so a signature for one can never be replayed as another. Only the loop
# wiring issues them (bound to its own prepare or card id), never POST /presence/challenge. 5.2 D5 turned A/B on: the
# loop wiring's ab_prepare issues it (bound to its own prepare id), the same pattern as the other promotion purposes.
GOLIVE, REVERT, SHADOW, AB, CARD = "mc-golive-v1", "mc-revert-v1", "mc-shadow-v1", "mc-ab-v1", "mc-card-v1"
PROMOTION_PURPOSES = (GOLIVE, REVERT, SHADOW, AB, CARD)
PURPOSES = PURPOSES + PROMOTION_PURPOSES
CHALLENGE_PURPOSES = (ENROL, REMOVE)  # what POST /presence/challenge issues; B7's /launch/prepare issues LAUNCH itself

CHALLENGE_TTL_S = 120.0  # long enough for a PIN, short enough that a stolen nonce is soon worthless
MAX_CHALLENGES = 32  # live challenges at once PER PURPOSE (a flood of one purpose never blocks another, launches incl.);
# when a purpose's pool is full, issue() evicts the oldest live one for the same (purpose, bind), else refuses (503)

KEY_BITS = 2048
PUBLIC_EXPONENT = 65537
SIGNATURE_BYTES = KEY_BITS // 8
MAX_SPKI_BYTES = 512  # an RSA-2048 SPKI is 294 bytes
MAX_KEY_FILE_BYTES = 4096
MAX_STATE_FILE_BYTES = 16 * 1024
MAX_MESSAGE_BYTES = 1024
MAX_ALERTS = 20  # the newest kept

ALERT_KINDS = ("enrolled", "changed", "removed")
OFF_REASONS = ("changed", "unreadable", "demo_key")

RSA_ALGORITHM = bytes.fromhex("06092a864886f70d010101" "0500")  # OID 1.2.840.113549.1.1.1, then NULL parameters
DIGEST_INFO_SHA256 = bytes.fromhex("3031300d060960864801650304020105000420")

# The demo presence signer's PUBLIC key (frontend/src/security/demoPresenceKey.ts holds its private half, public on
# purpose; tests/presence_vectors.json "demo"). Accepted only by an instance in demo mode (the demo server's stand-in).
DEMO_SPKI_B64 = ("MIIBIjANBgkqhkiG9w0BAQEFAAO" "CAQ8AMIIBCgKCAQEAwbUxv6sv7i" "McDAq9YhriPdribXg8EpwFznZfe" "vOmtIfYu/gB6lQ1sC7qqhj/6YP/"
                 "n1wK//5QL7jAJJVov77usKt9TNX" "Ej21Ruo80dr6X7C4Gq/mPtSc3sd" "wHzzCPIwUV1e7dyfP2FE4CZuG0Y" "XhhexLfJnXBnODBEGS2eLyoU6Oj"
                 "n9jay8U3yAUA+Z7EqEI0GZ1Kyhi" "teaNQ9W1hzj3fMCjOGwPhaVb9sZ" "6//noLQRibpYmcP8dC+ROibFrKp" "yGsAe9pkMm2WCQrSTwtW2nRdHki"
                 "Pr8ip04iiu1FNFTjN" "tRQXZV3HBoSh0E37e" "8HHzzdcenjNy9/epG" "HHGL3B2KMgQIDAQAB")
DEMO_FINGERPRINT = "3d613af569529b78" "a9d5cd4bd0a27c27" "e104a2f545dbefa7" "078c27109e67662a"

NONCE_RX = re.compile(r"[0-9a-f]{32}")
FINGERPRINT_RX = re.compile(r"[0-9a-f]{64}")
BIND_RX = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
FIELD_RX = re.compile(r"[\x21-\x7e]{1,256}")  # one message field: printable ASCII, never \0
TS_RX = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z")
UUID_RX = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
DIGEST_RX = re.compile(r"absent|unknown|unreadable|sha256:[0-9a-f]{64}")
ABSENT = "absent"  # the key file's digest when there is no file
UNKNOWN = "unknown"  # a baseline that matches no digest (the state file was unreadable): never written by a digest


class KeyFormatError(ValueError):
    """The bytes are not exactly the one SPKI shape this module accepts. The message names the check only."""


# --- the strict DER reader -------------------------------------------------------------------------------------------------
def _tlv(der: bytes, pos: int, tag: int) -> tuple[int, int]:
    """(start, end) of the value of the element at `pos`, which must have `tag`. Definite, MINIMAL lengths only (short form
    under 128; 0x81 only for 128-255; 0x82 only for 256-65535); the value must fit in `der`."""
    if pos + 2 > len(der) or der[pos] != tag:
        raise KeyFormatError("tag")
    first, pos = der[pos + 1], pos + 2
    if first < 0x80:
        length = first
    elif first == 0x81:
        if pos + 1 > len(der) or der[pos] < 0x80:
            raise KeyFormatError("length")
        length, pos = der[pos], pos + 1
    elif first == 0x82:
        if pos + 2 > len(der):
            raise KeyFormatError("length")
        length, pos = int.from_bytes(der[pos:pos + 2], "big"), pos + 2
        if length < 0x100:
            raise KeyFormatError("length")
    else:  # 0x80 (indefinite) or a length longer than this key could need
        raise KeyFormatError("length")
    if pos + length > len(der):
        raise KeyFormatError("length")
    return pos, pos + length


def _positive_int(der: bytes, start: int, end: int) -> int:
    """A DER INTEGER's value that must be positive and minimally encoded: no sign bit set (negative), no leading 00 unless
    the next byte has its top bit set, and never zero."""
    raw = der[start:end]
    if not raw or raw[0] & 0x80:
        raise KeyFormatError("integer")
    if raw[0] == 0 and (len(raw) == 1 or not raw[1] & 0x80):
        raise KeyFormatError("integer")
    return int.from_bytes(raw, "big")


def parse_spki(der) -> tuple[int, int]:
    """(n, e) of an RSA-2048 public key in X.509 SubjectPublicKeyInfo DER, or KeyFormatError. Exactly:
        SEQUENCE { SEQUENCE { OID rsaEncryption, NULL }, BIT STRING (0 unused bits) { SEQUENCE { INTEGER n, INTEGER e } } }
    with nothing before, between or after, n of exactly KEY_BITS bits and odd, and e = PUBLIC_EXPONENT."""
    if not isinstance(der, bytes) or len(der) > MAX_SPKI_BYTES:
        raise KeyFormatError("size")
    start, end = _tlv(der, 0, 0x30)
    if end != len(der):
        raise KeyFormatError("trailing")
    alg_start, alg_end = _tlv(der, start, 0x30)
    if der[alg_start:alg_end] != RSA_ALGORITHM:
        raise KeyFormatError("algorithm")
    bits_start, bits_end = _tlv(der, alg_end, 0x03)
    if bits_end != end:
        raise KeyFormatError("trailing")
    if bits_end - bits_start < 1 or der[bits_start] != 0:
        raise KeyFormatError("unused bits")
    rsa_start, rsa_end = _tlv(der, bits_start + 1, 0x30)
    if rsa_end != bits_end:
        raise KeyFormatError("trailing")
    n_start, n_end = _tlv(der, rsa_start, 0x02)
    n = _positive_int(der, n_start, n_end)
    e_start, e_end = _tlv(der, n_end, 0x02)
    e = _positive_int(der, e_start, e_end)
    if e_end != rsa_end:
        raise KeyFormatError("trailing")
    if n.bit_length() != KEY_BITS or n % 2 == 0 or e != PUBLIC_EXPONENT:
        raise KeyFormatError("key size")
    return n, e


def fingerprint(der: bytes) -> str:
    """The key's fingerprint: lowercase hex SHA-256 of its SPKI DER (shown in Settings, compared by the app)."""
    return hashlib.sha256(der).hexdigest()


# --- the signature check ---------------------------------------------------------------------------------------------------
def expected_encoding(k: int, data: bytes) -> bytes:
    """EMSA-PKCS1-v1_5 for SHA-256, k bytes: 00 01 FF..FF 00 DigestInfo(SHA-256) H(data)."""
    t = DIGEST_INFO_SHA256 + hashlib.sha256(data).digest()
    return b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t


def verify_signature(n: int, e: int, data: bytes, signature) -> bool:
    """RSASSA-PKCS1-v1_5-VERIFY with SHA-256, by comparing s^e mod n with the WHOLE expected block (hmac.compare_digest),
    never by parsing the block. The signature must be exactly k bytes (no stripped or extra leading byte) and below n."""
    k = (n.bit_length() + 7) // 8
    if not isinstance(signature, bytes) or len(signature) != k or not isinstance(data, bytes):
        return False
    s = int.from_bytes(signature, "big")
    if s >= n:
        return False
    return hmac.compare_digest(pow(s, e, n).to_bytes(k, "big"), expected_encoding(k, data))


def signed_data(purpose: str, message: bytes) -> bytes:
    """What the app signs and the collector verifies: `purpose \\0 message`. ValueError for a purpose off the list."""
    if purpose not in PURPOSES:
        raise ValueError("purpose")
    if not isinstance(message, bytes) or len(message) > MAX_MESSAGE_BYTES:
        raise ValueError("message")
    return purpose.encode("ascii") + b"\0" + message


def message(*fields: str) -> bytes:
    """A message from fixed fields joined by \\0. Each field is printable ASCII (FIELD_RX), so none contains \\0 and the
    encoding is unambiguous. Callers never repeat the purpose here (signed_data prefixes it) and pass every hash as
    lowercase hex."""
    if not fields or any(not isinstance(f, str) or not FIELD_RX.fullmatch(f) for f in fields):
        raise ValueError("field")
    return b"\0".join(f.encode("ascii") for f in fields)


def decode_signature(text) -> bytes | None:
    """A signature as the app sends it: standard base64 with padding, canonical (re-encodes to the same text), exactly
    SIGNATURE_BYTES long. None for anything else."""
    if not isinstance(text, str) or len(text) > 400:
        return None
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw) != SIGNATURE_BYTES or base64.b64encode(raw).decode("ascii") != text:
        return None
    return raw


def decode_key(text) -> bytes | None:
    """An SPKI as the app sends it (canonical standard base64), not yet parsed. None for anything else."""
    if not isinstance(text, str) or len(text) > 1024:
        return None
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    return raw if raw and base64.b64encode(raw).decode("ascii") == text else None


# --- challenges --------------------------------------------------------------------------------------------------------------
class Challenges:
    """Single-use nonces bound to (purpose, bind), in memory only. B7's /launch/prepare calls issue(LAUNCH, launch_id)."""

    def __init__(self, *, ttl_s: float = CHALLENGE_TTL_S, cap: int = MAX_CHALLENGES, clock=time.monotonic,
                 token=secrets.token_hex):
        self.ttl_s, self.cap, self.clock, self._token = ttl_s, cap, clock, token
        self._live: dict[str, tuple[str, str, float]] = {}  # nonce -> (purpose, bind, expires on the monotonic clock)
        self._lock = threading.Lock()

    def issue(self, purpose: str, bind: str) -> str | None:
        """A new 128-bit nonce (32 lowercase hex) for this purpose and value, or None: a purpose off the list, a bind of
        the wrong shape, or `cap` live ones for this purpose already with none for this same bind (second review item 4:
        each purpose has its own pool; when it is full, the oldest live challenge for the same (purpose, bind) makes
        room, so a retry never locks its own caller out, and other binds' challenges are never evicted)."""
        if purpose not in PURPOSES or not isinstance(bind, str) or not BIND_RX.fullmatch(bind):
            return None
        now = self.clock()
        with self._lock:
            if self._count(purpose) >= self.cap:
                self._live = {n: v for n, v in self._live.items() if v[2] > now}
            if self._count(purpose) >= self.cap:
                same = [n for n, v in self._live.items() if v[0] == purpose and v[1] == bind]
                if not same:
                    return None
                del self._live[min(same, key=lambda n: self._live[n][2])]  # the oldest: the earliest expiry
            nonce = self._token(16)
            self._live[nonce] = (purpose, bind, now + self.ttl_s)
            return nonce

    def _count(self, purpose: str) -> int:
        return sum(1 for v in self._live.values() if v[0] == purpose)

    def consume(self, purpose: str, bind: str, nonce) -> bool:
        """True once for a live nonce issued for exactly this purpose and bind. Any attempt with a known nonce uses it up
        (a wrong purpose or bind included), so a nonce can never be tried twice. Each live nonce is compared in constant
        time."""
        if not isinstance(nonce, str) or not NONCE_RX.fullmatch(nonce):
            return False
        now = self.clock()
        with self._lock:
            entry = None
            for known in list(self._live):
                if hmac.compare_digest(known, nonce):
                    entry = self._live.pop(known)
            if entry is None:
                return False
            live_purpose, live_bind, expires = entry
            return (expires > now and hmac.compare_digest(live_purpose, purpose if isinstance(purpose, str) else "")
                    and hmac.compare_digest(live_bind, bind if isinstance(bind, str) else ""))

    def __len__(self) -> int:
        with self._lock:
            return len(self._live)


# --- the enrolled key and its state ------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Key:
    der: bytes
    n: int
    e: int
    fingerprint: str
    enrolled_at: str
    tpm_backed: bool | None


@dataclass(frozen=True)
class Snapshot:
    """What the last check found: the key (None when there is none, or it can't be read or trusted) and why presence is
    off (None: on)."""
    key: Key | None
    exists: bool
    off_reason: str | None


def _ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _strict_json(raw: bytes):
    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate key")
        return dict(items)

    def constant(_name):
        raise ValueError("constant")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


class Presence:
    """The collector's presence state: the enrolled key, the tamper baseline, the challenges, and the alerts. Every public
    method takes the lock: the channel's handler threads call them, and the collector is the only writer of both files."""

    def __init__(self, folder: Path, *, demo: bool = False, wall=None, mono=time.monotonic, harden=None, check=None,
                 challenges: Challenges | None = None, new_id=None):
        self.folder = Path(folder)
        self.key_path = self.folder / KEY_FILE
        self.state_path = self.folder / STATE_FILE
        self.demo = bool(demo)
        self.challenges = challenges if challenges is not None else Challenges(clock=mono)
        self._wall = wall or (lambda: datetime.now(timezone.utc))
        self._harden, self._check = harden, check
        self._new_id = new_id or (lambda: str(uuid.uuid4()))
        self._lock = threading.RLock()
        self._proved = threading.local()  # the fingerprint a removal proof just verified, per thread (review R2)
        self._state: dict | None = None  # loaded from the state file at the first check (start), then kept here

    # --- files -------------------------------------------------------------------------------------------------------------
    def _key_bytes(self) -> tuple[str, bytes | None, bool]:
        """The key file read ONCE (review R1: the bytes hashed are the bytes parsed, so a swap between a hash and a
        second read can't slip past the baseline): (digest, bytes or None, private). The digest is "absent",
        "unreadable", or "sha256:<hex>" of the bytes; `private` is whether the ACL check passed."""
        try:
            os.lstat(self.key_path)
        except FileNotFoundError:
            return ABSENT, None, False
        except OSError:
            return "unreadable", None, False
        if not os.path.isfile(self.key_path) or os.path.islink(self.key_path):
            return "unreadable", None, False
        try:
            (self._check or winsec.check_private)(self.key_path)
            private = True
        except (OSError, winsec.NotPrivate, winsec.SecurityError):
            private = False
        try:
            with open(self.key_path, "rb") as handle:
                raw = handle.read(MAX_KEY_FILE_BYTES + 1)
        except OSError:
            return "unreadable", None, False
        return "sha256:" + hashlib.sha256(raw).hexdigest(), raw, private

    @staticmethod
    def _read_key(raw: bytes) -> Key:
        """The key file's bytes, exactly as the collector writes them, or KeyFormatError."""
        if len(raw) > MAX_KEY_FILE_BYTES:
            raise KeyFormatError("file")
        try:
            doc = _strict_json(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            raise KeyFormatError("json") from None
        if not isinstance(doc, dict) or set(doc) != {"version", "public_key_spki_der_b64", "fingerprint",
                                                     "enrolled_at", "tpm_backed"} or doc["version"] != FILE_VERSION:
            raise KeyFormatError("shape")
        der = decode_key(doc["public_key_spki_der_b64"])
        if der is None:
            raise KeyFormatError("base64")
        n, e = parse_spki(der)
        fp = fingerprint(der)
        if not isinstance(doc["fingerprint"], str) or not hmac.compare_digest(doc["fingerprint"], fp):
            raise KeyFormatError("fingerprint")
        if not isinstance(doc["enrolled_at"], str) or not TS_RX.fullmatch(doc["enrolled_at"]):
            raise KeyFormatError("enrolled_at")
        if doc["tpm_backed"] is not None and not isinstance(doc["tpm_backed"], bool):
            raise KeyFormatError("tpm_backed")
        return Key(der, n, e, fp, doc["enrolled_at"], doc["tpm_backed"])

    def _load_state(self) -> dict | None:
        """The persisted state, or None when there is none or it can't be read or trusted."""
        try:
            st = os.lstat(self.state_path)
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            if not os.path.isfile(self.state_path) or os.path.islink(self.state_path) or st.st_size > MAX_STATE_FILE_BYTES:
                return None
            (self._check or winsec.check_private)(self.state_path)
            with open(self.state_path, "rb") as handle:
                doc = _strict_json(handle.read(MAX_STATE_FILE_BYTES + 1))
        except (OSError, ValueError, UnicodeDecodeError, RecursionError, winsec.NotPrivate, winsec.SecurityError):
            return None
        if not isinstance(doc, dict) or set(doc) != {"version", "baseline", "observed", "off_reason", "accepted", "alerts"}:
            return None
        if doc["version"] != FILE_VERSION or not isinstance(doc["baseline"], str) or not DIGEST_RX.fullmatch(doc["baseline"]):
            return None  # (first: the lines below need a string baseline; second review R2-1)
        if doc["accepted"] is not None and _accepted_key(doc["accepted"]) is None:
            return None
        if (doc["accepted"] is not None) != doc["baseline"].startswith("sha256:"):  # an accepted key <=> a file baseline
            return None
        if doc["observed"] is not None and (not isinstance(doc["observed"], str) or not DIGEST_RX.fullmatch(doc["observed"])):
            return None
        if doc["off_reason"] is not None and doc["off_reason"] not in OFF_REASONS:
            return None
        alerts = doc["alerts"]
        if not isinstance(alerts, list) or len(alerts) > MAX_ALERTS or not all(_valid_alert(a) for a in alerts):
            return None
        return {"baseline": doc["baseline"], "observed": doc["observed"], "off_reason": doc["off_reason"],
                "accepted": doc["accepted"], "alerts": [dict(a) for a in alerts]}

    def _save_state(self) -> None:
        """Persist the state (atomic, hardened, checked private). A failure is logged by type and the state stays in force
        in memory (fail closed: an off state stays off for this process)."""
        doc = {"version": FILE_VERSION, **self._state}
        data = json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")
        try:
            agents_settings._write(self.state_path, data, harden=self._harden, check=self._check)
        except (OSError, winsec.NotPrivate, winsec.SecurityError) as error:
            log.warning("presence state not saved (%s)", type(error).__name__)

    def _alert(self, kind: str) -> None:
        self._state["alerts"] = (self._state["alerts"] + [{"alert_id": self._new_id(), "kind": kind,
                                                           "raised_at": _ts(self._wall())}])[-MAX_ALERTS:]
        log.info("presence alert %s", kind)

    # --- the check on every use --------------------------------------------------------------------------------------------
    def check(self) -> Snapshot:
        """Compare the key file with the baseline (raising the tamper alert and turning presence off on a change), then
        read the key. Called at start and by every route, verify and proof."""
        with self._lock:
            current, raw, private = self._key_bytes()
            if self._state is None:
                loaded = self._load_state()
                if loaded is None:
                    if os.path.lexists(self.state_path) or current != ABSENT:
                        # a state file that can't be trusted, or a key file with no state (planted, or the state deleted):
                        # UNKNOWN matches no digest, so the comparison below turns presence off and raises the alert
                        # (no accepted key is known: only the recovery, both files deleted by hand, turns it back on)
                        self._state = {"baseline": UNKNOWN if os.path.lexists(self.state_path) else ABSENT,
                                       "observed": None, "off_reason": None, "accepted": None, "alerts": []}
                    else:  # the first start ever: nothing enrolled, nothing to compare
                        self._state = {"baseline": ABSENT, "observed": None, "off_reason": None, "accepted": None,
                                       "alerts": []}
                        self._save_state()
                else:
                    self._state = loaded
            state = self._state
            if not hmac.compare_digest(current, state["baseline"]):
                if state["off_reason"] != "changed" or state["observed"] != current:
                    self._alert("changed")
                    state["off_reason"], state["observed"] = "changed", current
                    self._save_state()
            exists = current != ABSENT
            key, reason = None, state["off_reason"]
            if exists:
                try:
                    if raw is None or not private:
                        raise KeyFormatError("file")
                    key = self._read_key(raw)
                except KeyFormatError:
                    reason = reason or "unreadable"
            if key is not None and reason is None and state["accepted"] is not None:
                # second review R2-2: a state file rewritten alone (while the collector was down) can name another key
                # as accepted, with a baseline that matches the untouched key file: that is a change too
                accepted = _accepted_key(state["accepted"])
                if accepted is None or not hmac.compare_digest(key.fingerprint, accepted[2]):
                    self._alert("changed")
                    state["off_reason"], state["observed"] = "changed", current
                    self._save_state()
                    reason = "changed"
            if key is not None and key.fingerprint == DEMO_FINGERPRINT and not self.demo:
                reason = reason or "demo_key"
            return Snapshot(key, exists, reason)

    start = check  # the collector calls start() once, before serving: a swap while it was down is caught here

    def verify(self, purpose: str, message_bytes: bytes, signature) -> bool:
        """B7's contract: True only for a signature by the enrolled key over `purpose \\0 message`, with presence on (no
        tamper, a readable key that isn't the demo key outside demo mode) and a purpose on the list."""
        if purpose not in PURPOSES:
            return False
        try:
            data = signed_data(purpose, message_bytes)
        except ValueError:
            return False
        with self._lock:
            snap = self.check()
            accepted = self._accepted()
        if snap.off_reason is not None or snap.key is None or accepted is None \
                or not hmac.compare_digest(snap.key.fingerprint, accepted[2]):
            return False
        return verify_signature(accepted[0], accepted[1], data, signature)

    def _accepted(self) -> tuple[int, int, str] | None:
        """(n, e, fingerprint) of the last ACCEPTED key (memory wins over the state file), or None when none is known."""
        with self._lock:
            return None if self._state is None else _accepted_key(self._state.get("accepted"))

    def proof(self, purpose: str, bind: str, nonce, signature, message_bytes: bytes) -> bool:
        """The PRESENCE principal's check: the challenge (single use, bound to purpose and bind) is used up FIRST, before
        anything about the signature is looked at (it may be None: the principal still burns the nonce), then the
        signature over `purpose \\0 message` is verified by the enrolled key."""
        if purpose == REMOVE:
            self._proved.removal = None
        if purpose not in PURPOSES or not self.challenges.consume(purpose, bind, nonce):
            return False
        ok = self.verify(purpose, message_bytes, signature)
        if purpose == REMOVE:  # review R2: remove() deletes only the key this thread just proved (its fingerprint)
            self._proved.removal = bind if ok else None
        return ok

    def current_fingerprint(self) -> str | None:
        """The enrolled key's fingerprint (the bind of a removal challenge), or None when there is no readable key."""
        snap = self.check()
        return None if snap.key is None else snap.key.fingerprint

    # --- the routes' actions -----------------------------------------------------------------------------------------------
    def status(self) -> dict:
        """GET /presence: {enrolled, fingerprint, enrolled_at, tpm_backed, off_reason, alerts}. `fingerprint` is the key
        file's when it can be read, even while presence is off, so the app can compare it with its own Hello key."""
        snap = self.check()
        with self._lock:
            alerts = [dict(a) for a in self._state["alerts"]]
        key = snap.key
        return {"enrolled": key is not None, "fingerprint": None if key is None else key.fingerprint,
                "enrolled_at": None if key is None else key.enrolled_at,
                "tpm_backed": None if key is None else key.tpm_backed,
                "off_reason": snap.off_reason, "alerts": alerts}

    def issue(self, purpose: str, bind: str) -> str | None:
        return self.challenges.issue(purpose, bind)

    def enrol(self, der_b64, tpm_backed=None, nonce=None, signature=None) -> tuple[int, dict]:
        """POST /presence/enrol. Accepted without a proof only for the first key (no key file, a baseline of "absent",
        presence not off: never enrolled, or removed through /presence/remove). Otherwise only with a signature by the
        last ACCEPTED key (never the key file's own) over `mc-enrol-v1 \\0 nonce \\0 <new fingerprint>`, the nonce a
        challenge bound to the new fingerprint and used up before the signature is even decoded. The new key may be
        the same one (re-confirm after a tamper alert); a new key signed by the old one (rotation) is accepted here but the
        app never asks for it (one Hello key name per user). 409 "key exists" for a missing proof,
        409 "reset needed" when no accepted key is known (only the hand recovery helps)."""
        der = decode_key(der_b64)
        if der is None:
            return 400, {"error": "invalid key"}
        try:
            parse_spki(der)
        except KeyFormatError:
            return 400, {"error": "invalid key"}
        if tpm_backed is not None and not isinstance(tpm_backed, bool):
            return 400, {"error": "invalid request"}
        new_fp = fingerprint(der)
        if new_fp == DEMO_FINGERPRINT and not self.demo:
            return 400, {"error": "demo key"}
        with self._lock:
            snap = self.check()
            state = self._state
            first = not snap.exists and state["baseline"] == ABSENT and state["off_reason"] is None
            if not first:
                if nonce is None and signature is None:
                    return 409, {"error": "key exists"}
                fresh = self.challenges.consume(ENROL, new_fp, nonce)  # used up first: a known nonce is tried once
                accepted = self._accepted()
                if accepted is None or (accepted[2] == DEMO_FINGERPRINT and not self.demo):
                    # no key that may vouch here (an accepted demo key's private half is public): the user deletes
                    # both files by hand (the report's paths)
                    return 409, {"error": "reset needed"}
                if not fresh:
                    return 403, {"error": "proof refused"}
                sig = decode_signature(signature)
                if sig is None or not verify_signature(accepted[0], accepted[1],
                                                       signed_data(ENROL, message(nonce, new_fp)), sig):
                    return 403, {"error": "proof refused"}
            enrolled_at = _ts(self._wall())
            doc = {"version": FILE_VERSION, "public_key_spki_der_b64": base64.b64encode(der).decode("ascii"),
                   "fingerprint": new_fp, "enrolled_at": enrolled_at, "tpm_backed": tpm_backed}
            data = json.dumps(doc, separators=(",", ":"), sort_keys=True).encode("utf-8")
            try:
                agents_settings._write(self.key_path, data, harden=self._harden, check=self._check)
            except (OSError, winsec.NotPrivate, winsec.SecurityError) as error:
                log.warning("presence key not saved (%s)", type(error).__name__)
                return 500, {"error": "key not saved"}
            self._state.update(baseline="sha256:" + hashlib.sha256(data).hexdigest(), observed=None, off_reason=None,
                               accepted=base64.b64encode(der).decode("ascii"))
            self._alert("enrolled")  # every enrolment, so a key the user didn't enrol is noticed
            self._save_state()
            return 200, {"ok": True, "fingerprint": new_fp, "enrolled_at": enrolled_at}

    def remove(self) -> tuple[int, dict]:
        """POST /presence/remove, after the PRESENCE principal accepted a proof by the current key (mc-remove-v1)."""
        proved, self._proved.removal = getattr(self._proved, "removal", None), None
        with self._lock:
            # the key proved by the PRESENCE principal must still be the one there (an enrolment may have landed between
            # the proof and this call): else nothing is deleted
            if proved is None or self.current_fingerprint() != proved:
                return 409, {"error": "key changed"}
            try:
                self.key_path.unlink(missing_ok=True)
            except OSError as error:
                log.warning("presence key not removed (%s)", type(error).__name__)
                return 500, {"error": "key not removed"}
            self._state.update(baseline=ABSENT, observed=None, off_reason=None, accepted=None)  # the first-key rule again
            self._alert("removed")
            self._save_state()
            return 200, {"ok": True}


def _accepted_key(der_b64) -> tuple[int, int, str] | None:
    """(n, e, fingerprint) of a state file's `accepted` SPKI (canonical base64, the strict parser), or None."""
    der = decode_key(der_b64)
    if der is None:
        return None
    try:
        n, e = parse_spki(der)
    except KeyFormatError:
        return None
    return n, e, fingerprint(der)


def _valid_alert(alert) -> bool:
    return (isinstance(alert, dict) and set(alert) == {"alert_id", "kind", "raised_at"}
            and isinstance(alert["alert_id"], str) and UUID_RX.fullmatch(alert["alert_id"]) is not None
            and alert["kind"] in ALERT_KINDS
            and isinstance(alert["raised_at"], str) and TS_RX.fullmatch(alert["raised_at"]) is not None)


# --- server.py's side: the request shapes it forwards and the answers it serves (each field checked again) ---------------
def status_shape(value):
    """GET /api/agents/presence takes no body."""
    return None if value is None else False


def challenge_shape(value):
    if not isinstance(value, dict) or set(value) != {"purpose", "bind"} or value["purpose"] not in CHALLENGE_PURPOSES \
            or not isinstance(value["bind"], str) or not FINGERPRINT_RX.fullmatch(value["bind"]):
        return False
    return {"purpose": value["purpose"], "bind": value["bind"]}


def enrol_shape(value):
    if not isinstance(value, dict) or "public_key_spki_der_b64" not in value \
            or set(value) - {"public_key_spki_der_b64", "tpm_backed", "nonce", "signature"}:
        return False
    key, tpm = value["public_key_spki_der_b64"], value.get("tpm_backed")
    if not isinstance(key, str) or len(key) > 1024 or (tpm is not None and not isinstance(tpm, bool)):
        return False
    out = {"public_key_spki_der_b64": key, "tpm_backed": tpm}
    if "nonce" in value or "signature" in value:
        proof = remove_shape({"nonce": value.get("nonce"), "signature": value.get("signature")})
        if proof is False:
            return False
        out.update(proof)
    return out


def remove_shape(value):
    if not isinstance(value, dict) or set(value) != {"nonce", "signature"} or not isinstance(value["nonce"], str) \
            or not NONCE_RX.fullmatch(value["nonce"]) or not isinstance(value["signature"], str) \
            or len(value["signature"]) > 400:
        return False
    return {"nonce": value["nonce"], "signature": value["signature"]}


def served_status(body) -> dict | None:
    """The collector's GET /presence answer as served, or None when any field is off its shape."""
    try:
        enrolled, fp, at, tpm = body["enrolled"], body["fingerprint"], body["enrolled_at"], body["tpm_backed"]
        off, alerts = body["off_reason"], body["alerts"]
    except (KeyError, TypeError):
        return None
    if not isinstance(enrolled, bool) or (fp is not None and (not isinstance(fp, str) or not FINGERPRINT_RX.fullmatch(fp))):
        return None
    if (at is not None and (not isinstance(at, str) or not TS_RX.fullmatch(at))) or (tpm is not None and not isinstance(tpm, bool)):
        return None
    if (off is not None and off not in OFF_REASONS) or not isinstance(alerts, list) or len(alerts) > MAX_ALERTS \
            or not all(_valid_alert(a) for a in alerts):
        return None
    if enrolled != (fp is not None):
        return None
    return {"enrolled": enrolled, "fingerprint": fp, "enrolled_at": at, "tpm_backed": tpm, "off_reason": off,
            "alerts": [{"alert_id": a["alert_id"], "kind": a["kind"], "raised_at": a["raised_at"]} for a in alerts]}


def served_challenge(body) -> dict | None:
    nonce, ttl = body.get("nonce"), body.get("expires_in_s")
    if not isinstance(nonce, str) or not NONCE_RX.fullmatch(nonce) or type(ttl) is not int or not 1 <= ttl <= 3600:
        return None
    return {"ok": True, "nonce": nonce, "expires_in_s": ttl}


def served_enrolled(body) -> dict | None:
    fp, at = body.get("fingerprint"), body.get("enrolled_at")
    if not isinstance(fp, str) or not FINGERPRINT_RX.fullmatch(fp) or not isinstance(at, str) or not TS_RX.fullmatch(at):
        return None
    return {"ok": True, "fingerprint": fp, "enrolled_at": at}


def served_removed(body) -> dict | None:
    return {"ok": True}


# --- the collector's routes ---------------------------------------------------------------------------------------------------
def removal_message(body: dict, bind: str, nonce: str) -> bytes:
    """mc-remove-v1's message: `nonce \\0 <the current key's fingerprint>`."""
    return message(nonce, bind)


def remove_with_proof(presence: Presence, body) -> tuple[int, dict]:
    """The removal with the PRESENCE principal's check done in-line (the demo server's stand-in, which has no channel):
    401 when the proof fails, exactly as the router would answer."""
    shaped = remove_shape(body)
    if shaped is False:
        return 401, {"error": "unauthorized"}
    bind = presence.current_fingerprint() or ""  # ("" binds nothing: the proof still uses the nonce up)
    signature = decode_signature(shaped["signature"])  # None is passed on, so a bad signature burns the nonce too
    if not presence.proof(REMOVE, bind, shaped["nonce"], signature,
                          removal_message(shaped, bind, shaped["nonce"]) if bind else b""):
        return 401, {"error": "unauthorized"}
    return presence.remove()


def build_routes(presence: Presence, app) -> list:
    """GET /presence and POST /presence/challenge, /presence/enrol (APP), POST /presence/remove (PRESENCE, mc-remove-v1).
    `app` is the collector's AppPrincipal (its nonce cache is shared with every other route)."""
    from . import channel

    def status_route(request):
        return 200, {"ok": True, **presence.status()}

    def challenge_route(request):
        body = challenge_shape(request.json)
        if body is False:
            return 400, {"error": "invalid request"}
        nonce = presence.issue(body["purpose"], body["bind"])
        if nonce is None:
            return 503, {"error": "busy"}
        return 200, {"ok": True, "nonce": nonce, "expires_in_s": int(presence.challenges.ttl_s)}

    def enrol_route(request):
        body = enrol_shape(request.json)
        if body is False:
            return 400, {"error": "invalid request"}
        return presence.enrol(body["public_key_spki_der_b64"], body["tpm_backed"], body.get("nonce"),
                              body.get("signature"))

    def remove_route(request):
        if remove_shape(request.json) is False:  # (the principal already checked both fields)
            return 400, {"error": "invalid request"}
        return presence.remove()

    remover = channel.PresencePrincipal(app, presence, REMOVE, bind_of=lambda body: presence.current_fingerprint(),
                                        message_of=removal_message)
    return [channel.Route("GET", "/presence", app, status_route),
            channel.Route("POST", "/presence/challenge", app, challenge_route),
            channel.Route("POST", "/presence/enrol", app, enrol_route),
            channel.Route("POST", "/presence/remove", remover, remove_route)]
