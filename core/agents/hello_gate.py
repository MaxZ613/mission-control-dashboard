"""Stage 5.2 AS: Windows Hello on the wipe, turning start-at-logon off, and desk pairing (docs/briefs/s5-2-as-hello-gates.md).

Why: an agent can reach the real app key (RP's first check: the loopback admin share, outside the Claude app's overlay),
so the app key alone no longer says "the user did this". Only Hello does. What this buys: an agent can no longer do these
through the dashboard in the user's name; with the user's file rights it still can act directly (docs/v5-stage5-2-plan.md
"AS", limits). These three are the app-key-only moves an
agent could forge that are not in the safe direction: a wipe destroys history, turning autostart off silences the
collector at every later logon, and pairing makes a new key that drives the desk (unpairing cuts the user's own desk off).
Turning autostart ON, repair and "start it now" stay app-key only (they start watching, never stop it).

The same mechanism as B7/B8a, no new one: the collector issues a B1 challenge bound to a fresh uuid4 (`id`), stores what
the user is asked to approve (`summary`, a fixed sentence per action), and later checks a signature by the enrolled Hello
key over `id \\0 nonce \\0 hex(sha256(summary))`. The purpose is B8a's `mc-settings-v1`, which the installed app's Rust
signer already accepts with exactly this message shape (a new purpose would need a Rust change; the app's frontend is
rebuilt anyway, it is bundled). A finished signature for one of these can never be replayed elsewhere, nor one from
elsewhere here: the challenge is bound to this gate's own id and spent once, the summary names the action, and the
launcher's stored approvals hash a JSON document (which never starts like these sentences), so the hash can never match
one. What replay rules can't cover is a STEERED signing: B8a's settings dialog signs a digest the collector serves, so a
forged settings prepare could ask it to sign a gate approval. The app refuses that (helloGate.ts isHelloGateDigest, used
by SettingsHelloDialog); a dedicated purpose at the next Rust change would close it on the signer's side too.

Order (the trust rule): nothing changes state before `refusal()` passes; the pending entry is taken out first (single
use, whatever happens next) and every failure after that spends the challenge too. Nothing here logs an id, a nonce, a
signature or a summary.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import threading
import time
import uuid
from dataclasses import dataclass

PURPOSE = "mc-settings-v1"  # core.agents.presence.SETTINGS (Rust's HASH_BOUND_PURPOSES has it)
ACTIONS = ("wipe", "wipe_salt", "autostart_off", "desk_pair", "desk_unpair")
# what Hello is asked to approve: the exact text hashed into the signature (frontend/src/security/helloGate.ts holds the
# same table and refuses to sign any other text for the action it asked for)
SUMMARIES = {
    "wipe": "Wipe all agents data on this computer. The salt is kept.",
    "wipe_salt": ("Wipe all agents data on this computer and reset the salt (the project names go too). Loop history "
                  "and the unseen-look counts are kept."),  # 5.2 DF-A (security 2a)
    "autostart_off": "Stop starting the collector at logon, and stop the running collector.",
    "desk_pair": "Pair the desk: a new desk key, which ends any older one.",
    "desk_unpair": "Unpair the desk: its key is removed and its commands are refused.",
}
CHECKED_HERE = ("autostart_off",)  # what the collector's /hello/check verifies for server.py (it runs the switch itself)

TTL_S = 120.0  # as B1's challenge and B7's prepare
MAX_PENDING = 8
MAX_SIGNATURE_B64 = 400  # an RSA-2048 signature is 344 base64 characters
UUID_RX = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
NONCE_RX = re.compile(r"[0-9a-f]{32}")

# the refusals, as (status, word): the launcher's own words for the same cases (B8a's settings commit)
HELLO_REQUIRED = (403, "hello required")
PROOF_REFUSED = (403, "proof refused")
UNKNOWN = (409, "unknown change")
EXPIRED = (409, "expired")
UNAVAILABLE = (503, "presence unavailable")
TOO_MANY = (503, "too many pending")
INVALID = (400, "invalid request")
WORDS = dict((word, status) for status, word in (HELLO_REQUIRED, PROOF_REFUSED, UNKNOWN, EXPIRED, UNAVAILABLE, TOO_MANY,
                                                  INVALID))


def summary_hash(summary: str) -> str:
    return hashlib.sha256(summary.encode("utf-8")).hexdigest()


def signed_message(gate_id: str, nonce: str, summary: str) -> bytes:
    """`id \\0 nonce \\0 hex(sha256(summary))`: core.agents.presence.message's encoding, B7's shape."""
    return "\0".join((gate_id, nonce, summary_hash(summary))).encode("ascii")


def proof_shape(value) -> dict | None:
    """{"id": uuid4, "nonce": 32 hex, "signature": base64 text} exactly, else None (server.py and the collector both)."""
    if not isinstance(value, dict) or set(value) != {"id", "nonce", "signature"}:
        return None
    gate_id, nonce, signature = value["id"], value["nonce"], value["signature"]
    if not isinstance(gate_id, str) or not UUID_RX.fullmatch(gate_id) or not isinstance(nonce, str) \
            or not NONCE_RX.fullmatch(nonce) or not isinstance(signature, str) \
            or not 0 < len(signature) <= MAX_SIGNATURE_B64:
        return None
    return {"id": gate_id, "nonce": nonce, "signature": signature}


def refusal_body(answer: tuple[int, str]) -> tuple[int, dict]:
    return answer[0], {"error": answer[1]}


@dataclass(frozen=True)
class Pending:
    action: str
    nonce: str
    summary: str
    created: float


class HelloGate:
    """The collector's (and the demo stand-in's) gate. `presence` is a core.agents.presence.Presence (or None: no Hello
    here, every gated move answers 503 "presence unavailable"). Thread-safe; memory only."""

    def __init__(self, presence, *, mono=time.monotonic, ttl_s: float = TTL_S, cap: int = MAX_PENDING):
        self.presence = presence
        self.mono, self.ttl_s, self.cap = mono, ttl_s, cap
        self._pending: dict[str, Pending] = {}
        self._lock = threading.Lock()

    # --- B1, every call fenced: an exception is a refusal, never a pass ---
    def available(self) -> bool:
        try:
            snap = self.presence.check()
            return snap.key is not None and snap.off_reason is None
        except Exception:  # noqa: BLE001 - no presence object, or an unreadable state: off
            return False

    def _prove(self, gate_id: str, nonce: str, signature: bytes | None, message: bytes) -> bool:
        try:
            return self.presence.proof(PURPOSE, gate_id, nonce, signature, message) is True
        except Exception:  # noqa: BLE001 - a verifier error is a refusal
            return False

    def _purge(self) -> None:
        now = self.mono()
        for gate_id in [k for k, p in self._pending.items() if now - p.created > self.ttl_s]:
            del self._pending[gate_id]

    def prepare(self, body) -> tuple[int, dict]:
        """{"action": one of ACTIONS} -> {"ok", "id", "nonce", "summary", "expires_in_s", "presence": True}."""
        if not isinstance(body, dict) or set(body) != {"action"} or body["action"] not in ACTIONS:
            return refusal_body(INVALID)
        if not self.available():
            return refusal_body(UNAVAILABLE)
        action = body["action"]
        gate_id = str(uuid.uuid4())
        summary = SUMMARIES[action]
        with self._lock:  # the cap check and the insert under one lock (review AS #7: never past the cap)
            self._purge()
            if len(self._pending) >= self.cap:
                return refusal_body(TOO_MANY)
            try:
                nonce = self.presence.issue(PURPOSE, gate_id)
            except Exception:  # noqa: BLE001 - a full pool or a verifier error: try again later
                nonce = None
            if not isinstance(nonce, str) or not NONCE_RX.fullmatch(nonce):
                return refusal_body(TOO_MANY)
            self._pending[gate_id] = Pending(action, nonce, summary, self.mono())
        return 200, {"ok": True, "id": gate_id, "nonce": nonce, "summary": summary, "expires_in_s": int(self.ttl_s),
                     "presence": True}

    def refusal(self, action: str, proof) -> tuple[int, dict] | None:
        """None when `proof` is a valid, unused Hello answer for exactly `action`; else the refusal to answer. Called
        BEFORE anything changes. Spends the pending entry (and its challenge) whatever the outcome."""
        if action not in ACTIONS:
            return refusal_body(INVALID)
        if proof is None:
            return refusal_body(HELLO_REQUIRED if self.available() else UNAVAILABLE)
        shaped = proof_shape(proof)
        if shaped is None:
            return refusal_body(INVALID)
        gate_id, nonce = shaped["id"], shaped["nonce"]
        with self._lock:
            pending = self._pending.pop(gate_id, None)  # single use, whatever happens next
        if pending is None:
            return refusal_body(UNKNOWN)
        if not self.available():
            self._prove(gate_id, pending.nonce, None, b"")
            return refusal_body(UNAVAILABLE)
        if self.mono() - pending.created > self.ttl_s:
            self._prove(gate_id, pending.nonce, None, b"")
            return refusal_body(EXPIRED)
        if pending.action != action or not hmac.compare_digest(nonce, pending.nonce):
            self._prove(gate_id, pending.nonce, None, b"")  # a proof for another move (or nonce): spent, refused
            return refusal_body(PROOF_REFUSED)
        try:
            signature = base64.b64decode(shaped["signature"], validate=True)
        except (binascii.Error, ValueError):
            signature = None  # still passed on, so the challenge is spent
        if not self._prove(gate_id, nonce, signature, signed_message(gate_id, nonce, pending.summary)):
            return refusal_body(PROOF_REFUSED)
        return None

    def check(self, body) -> tuple[int, dict]:
        """The collector's POST /hello/check for server.py: {"action": "autostart_off", "hello": proof} -> {"ok": True} once."""
        if not isinstance(body, dict) or set(body) != {"action", "hello"} or body["action"] not in CHECKED_HERE:
            return refusal_body(INVALID)
        refused = self.refusal(body["action"], body["hello"])
        return refused if refused is not None else (200, {"ok": True, "action": body["action"]})


def refusal_of(gate: "HelloGate | None", action: str, proof) -> tuple[int, dict] | None:
    """The route's check: no gate at all (no presence built) refuses like presence off."""
    if gate is None:
        return refusal_body(UNAVAILABLE)
    return gate.refusal(action, proof)


# --- which requests need it (the collector's routes and the demo stand-in use the same functions) -------------------------
def wipe_action(body) -> str:
    """Every wipe is gated: the salt reset is its own action (its own summary), so one can't stand in for the other."""
    return "wipe_salt" if isinstance(body, dict) and body.get("include_salt") is True else "wipe"


def pairing_action(body) -> str | None:
    """A settings body that pairs or unpairs the desk ({"desk": ..., optionally "hello"}), as its gated action; None for
    every other settings change (they stay app-key only, accepted: docs/v5-stage5-2-plan.md "AS")."""
    if not isinstance(body, dict) or "desk" not in body or set(body) - {"desk", "hello"}:
        return None
    return {"pair": "desk_pair", "unpair": "desk_unpair"}.get(body["desk"]) if isinstance(body["desk"], str) else None


def desk_gate_action(body) -> str | None:
    """The collector's (and demo's) gate on its settings route: ANY body that names "desk" is gated, so the gate never
    depends on the desk code's own shape check staying as strict as it is (review AS #5). Unpair gets its own approval;
    every other "desk" body needs a pairing one, and the desk code then refuses a shape it doesn't know."""
    if not isinstance(body, dict) or "desk" not in body:
        return None
    return "desk_unpair" if body["desk"] == "unpair" else "desk_pair"


def without_proof(body: dict) -> dict:
    return {k: v for k, v in body.items() if k != "hello"}


# --- server.py's side: the prepare answer as served (each field checked again) ---------------------------------------------
def prepare_shape(value) -> dict | None:
    """The app's {"hello_prepare": action} (through the signed settings route: no new route, so no app rebuild)."""
    if isinstance(value, dict) and set(value) == {"hello_prepare"} and value["hello_prepare"] in ACTIONS:
        return {"action": value["hello_prepare"]}
    return None


def served_prepare(body, action: str) -> dict | None:
    if not isinstance(body, dict):
        return None
    gate_id, nonce, summary, ttl = body.get("id"), body.get("nonce"), body.get("summary"), body.get("expires_in_s")
    if not isinstance(gate_id, str) or not UUID_RX.fullmatch(gate_id) or not isinstance(nonce, str) \
            or not NONCE_RX.fullmatch(nonce) or summary != SUMMARIES[action] or type(ttl) is not int \
            or not 1 <= ttl <= 3600 or body.get("presence") is not True:
        return None
    return {"ok": True, "action": action, "id": gate_id, "nonce": nonce, "summary": summary, "expires_in_s": ttl,
            "presence": True}
