"""5.2 AS test helpers: a Hello answer signed by a test key (tests/presence_vectors.json: synthetic keys, the demo's
public on purpose), for the gate in core/agents/hello_gate.py. Never a real key."""

from __future__ import annotations

import base64
import json
from pathlib import Path

from core.agents import hello_gate, presence

VECTORS = json.loads((Path(__file__).parent / "presence_vectors.json").read_text(encoding="utf-8"))


class VecKey:
    def __init__(self, name: str):
        v = VECTORS[name]
        self.n, self.d = int(v["n"], 16), int(v["d"], 16)
        self.b64, self.fp = v["spki_der_b64"], v["fingerprint"]

    def sign_b64(self, purpose: str, message: bytes) -> str:
        block = presence.expected_encoding(256, presence.signed_data(purpose, message))
        return base64.b64encode(pow(int.from_bytes(block, "big"), self.d, self.n).to_bytes(256, "big")).decode()


ALICE, MALLORY, DEMO = VecKey("alice"), VecKey("mallory"), VecKey("demo")


def answer(prepared: dict, key: VecKey = ALICE, *, purpose: str = hello_gate.PURPOSE, summary: str | None = None) -> dict:
    """The app's Hello answer to a prepare: a signature over `id \\0 nonce \\0 sha256(summary)`."""
    text = prepared["summary"] if summary is None else summary
    message = hello_gate.signed_message(prepared["id"], prepared["nonce"], text)
    return {"id": prepared["id"], "nonce": prepared["nonce"], "signature": key.sign_b64(purpose, message)}


def demo_hello(demo, action: str) -> dict:
    """A valid Hello answer for `action` on the demo stand-in (its presence enrolled with the demo key first)."""
    p = demo.presence()
    if not p.status()["enrolled"]:
        assert p.enrol(DEMO.b64)[0] == 200
    status, prepared = demo.hello_gate().prepare({"action": action})
    assert status == 200, prepared
    return answer(prepared, DEMO)
