"""Stage 4 B1: the presence proof on the collector's side (core/agents/presence.py; docs/briefs/s4-b1-presence.md).

No real Windows Hello anywhere: every key here is a fixed RSA-2048 test key from tests/presence_vectors.json (made once,
stdlib only, from seeded primes) and every signature is made below with stdlib pow. LOCALAPPDATA and every file live in
this test's temp folder."""

import base64
import hashlib
import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.agents import api, channel, collector, presence, winsec
from core.agents.salt import Salt
from core.agents.store import Store

VECTORS = json.loads((Path(__file__).parent / "presence_vectors.json").read_text(encoding="utf-8"))
KEY = bytes(range(32))
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)


class VecKey:
    def __init__(self, name):
        v = VECTORS[name]
        self.name, self.n, self.e, self.d = name, int(v["n"], 16), v["e"], int(v["d"], 16)
        self.der = base64.b64decode(v["spki_der_b64"])
        self.b64, self.fp = v["spki_der_b64"], v["fingerprint"]

    def raw_sign(self, block: bytes) -> bytes:
        """RSA's private operation on a 256-byte block: anything, a well-formed encoding or a forgery-shaped one."""
        return pow(int.from_bytes(block, "big"), self.d, self.n).to_bytes(256, "big")

    def sign(self, purpose: str, message: bytes) -> bytes:
        return self.raw_sign(presence.expected_encoding(256, presence.signed_data(purpose, message)))

    def sign_b64(self, purpose: str, message: bytes) -> str:
        return base64.b64encode(self.sign(purpose, message)).decode()


ALICE, MALLORY, DEMO = VecKey("alice"), VecKey("mallory"), VecKey("demo")


@pytest.fixture(autouse=True)
def temp_homes(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home" / name.lower()))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(folder: Path, *, demo=False, mono=None, check=None) -> presence.Presence:
    folder.mkdir(parents=True, exist_ok=True)
    ids = iter(f"00000000-0000-4000-8000-{n:012x}" for n in range(1, 10 ** 6))
    return presence.Presence(folder, demo=demo, wall=lambda: NOW, mono=mono or Clock(), check=check,
                             new_id=lambda: next(ids))


# --- DER helpers for the malformed keys -----------------------------------------------------------------------------------------
def tlv(tag: int, value: bytes) -> bytes:
    n = len(value)
    head = bytes([n]) if n < 0x80 else bytes([0x81, n]) if n < 0x100 else bytes([0x82, n >> 8, n & 0xFF])
    return bytes([tag]) + head + value


def der_int(value: int, *, pad: bytes = b"") -> bytes:
    raw = value.to_bytes((value.bit_length() + 7) // 8 or 1, "big")
    if raw[0] & 0x80:
        raw = b"\0" + raw
    return tlv(0x02, pad + raw)


def spki(n=ALICE.n, e=65537, *, algorithm=presence.RSA_ALGORITHM, unused=b"\0", inner_tail=b"", bits_tail=b"",
         outer_tail=b"", n_der=None, e_der=None, rsa_tail=b"") -> bytes:
    rsa = tlv(0x30, (n_der or der_int(n)) + (e_der or der_int(e)) + inner_tail)
    return tlv(0x30, tlv(0x30, algorithm) + tlv(0x03, unused + rsa + rsa_tail) + bits_tail) + outer_tail


# --- 1. the strict DER reader ---------------------------------------------------------------------------------------------------
def test_the_three_test_keys_parse_to_their_numbers_and_fingerprints():
    for key in (ALICE, MALLORY, DEMO):
        assert presence.parse_spki(key.der) == (key.n, 65537)
        assert presence.fingerprint(key.der) == key.fp and spki(key.n) == key.der  # our builder makes the same bytes
    assert presence.fingerprint(DEMO.der) == presence.DEMO_FINGERPRINT
    assert base64.b64decode(presence.DEMO_SPKI_B64) == DEMO.der


@pytest.mark.parametrize("bad, why", [
    (spki(outer_tail=b"\0"), "a byte after the key"),
    (spki(bits_tail=b"\x05\x00"), "an element after the BIT STRING"),
    (spki(inner_tail=der_int(3)), "a third INTEGER"),
    (spki(rsa_tail=b"\0"), "a byte after the RSA SEQUENCE inside the BIT STRING"),
    (spki(algorithm=bytes.fromhex("06072a8648ce3d0201") + b"\x05\x00"), "an EC key's OID"),
    (spki(algorithm=bytes.fromhex("06092a864886f70d01010a") + b"\x05\x00"), "RSASSA-PSS's OID"),
    (spki(algorithm=bytes.fromhex("06092a864886f70d010101")), "no NULL parameters"),
    (spki(algorithm=bytes.fromhex("06092a864886f70d010101") + b"\x05\x01\x00"), "non-empty NULL"),
    (spki(unused=b"\x01"), "unused bits in the BIT STRING"),
    (spki(unused=b""), "no unused-bits byte"),
    (spki(n_der=der_int(ALICE.n, pad=b"\0")), "a zero-padded n"),
    (spki(n_der=tlv(0x02, ALICE.n.to_bytes(256, "big"))), "a negative n (top bit set, no 00)"),
    (spki(e_der=tlv(0x02, b"\x00\x01\x00\x01")), "a zero-padded e"),
    (spki(e_der=tlv(0x02, b"\x00")), "e = 0"),
    (spki(e_der=tlv(0x02, b"")), "an empty INTEGER"),
    (spki(e=3), "e = 3"),
    (spki(n=ALICE.n >> 1 | 1), "a 2047-bit n"),
    (spki(n=(ALICE.n << 1) | 1), "a 2049-bit n"),
    (spki(n=ALICE.n - 1), "an even n"),
    (b"\x31" + spki()[1:], "a SET where the SEQUENCE is"),
    (b"\x30\x80" + spki()[4:] + b"\0\0", "an indefinite length"),
    (b"\x30\x83\x00" + spki()[2:], "a three-byte length"),
    (b"", "nothing"),
])
def test_the_reader_refuses_every_other_shape(bad, why):
    with pytest.raises(presence.KeyFormatError):
        presence.parse_spki(bad)


def test_non_minimal_lengths_are_refused():
    good = ALICE.der
    assert good[1] == 0x82  # the outer length needs two bytes: 0x81 there would be wrong anyway; check the short ones
    alg = presence.RSA_ALGORITHM
    long_form = b"\x30\x81" + bytes([len(alg)]) + alg  # 13 < 128 in the long form
    body = long_form + tlv(0x03, b"\0" + tlv(0x30, der_int(ALICE.n) + der_int(65537)))
    with pytest.raises(presence.KeyFormatError):
        presence.parse_spki(tlv(0x30, body))
    e_long = b"\x02\x81\x03\x01\x00\x01"
    with pytest.raises(presence.KeyFormatError):
        presence.parse_spki(spki(e_der=e_long))
    n_raw = der_int(ALICE.n)[4:]  # 257 bytes: 0x82 is right; 0x82 for a short value is not
    with pytest.raises(presence.KeyFormatError):
        presence.parse_spki(spki(e_der=b"\x02\x82\x00\x03\x01\x00\x01"))
    assert len(n_raw) == 257


def test_every_truncation_and_non_bytes_input_is_refused():
    for cut in range(len(ALICE.der)):
        with pytest.raises(presence.KeyFormatError):
            presence.parse_spki(ALICE.der[:cut])
    for value in (ALICE.b64, bytearray(ALICE.der), None, 5, ALICE.der + b"\0" * 300):
        with pytest.raises(presence.KeyFormatError):
            presence.parse_spki(value)


# --- 2. the signature check -------------------------------------------------------------------------------------------------------
MSG = presence.message("0123456789abcdef" "0123456789abcdef", ALICE.fp)


def check(sig: bytes, *, key=ALICE, purpose=presence.REMOVE, message=MSG) -> bool:
    return presence.verify_signature(key.n, key.e, presence.signed_data(purpose, message), sig)


def test_a_valid_signature_verifies_and_one_wrong_byte_anywhere_does_not():
    sig = ALICE.sign(presence.REMOVE, MSG)
    assert check(sig)
    for at in (0, 1, 100, 255):
        flipped = bytearray(sig)
        flipped[at] ^= 0x01
        assert not check(bytes(flipped)), f"signature byte {at}"
    wrong_message = presence.message("0123456789abcdef" "0123456789abcdee", ALICE.fp)
    assert not check(sig, message=wrong_message), "one byte of the message"
    assert not check(sig, purpose=presence.ENROL), "the purpose"
    assert not check(sig, key=MALLORY), "another key"
    assert not presence.verify_signature(ALICE.n, ALICE.e, MSG, sig), "the message without its purpose prefix"


def test_short_long_and_out_of_range_signatures_are_refused():
    sig = ALICE.sign(presence.REMOVE, MSG)
    assert not check(sig[1:]) and not check(sig[:-1]), "255 bytes"
    assert not check(b"\0" + sig) and not check(sig + b"\0"), "257 bytes"
    assert not check(ALICE.n.to_bytes(256, "big")) and not check(b"\xff" * 256), "s >= n"
    assert not check(b"") and not check(b"\0" * 256)
    for value in (None, base64.b64encode(sig), list(sig), bytearray(sig)):
        assert not presence.verify_signature(ALICE.n, ALICE.e, presence.signed_data(presence.REMOVE, MSG), value)
    sha1 = bytes.fromhex("3021300906052b0e03021a05000414")
    assert not check(ALICE.raw_sign(b"\0\x01" + b"\xff" * (256 - 3 - len(sha1) - 20) + b"\0" + sha1 + b"\0" * 20))


def _block(t: bytes, *, ff: int | None = None, head=b"\x00\x01", sep=b"\x00", tail=b"") -> bytes:
    ff = 256 - len(head) - len(sep) - len(t) - len(tail) if ff is None else ff
    out = head + b"\xff" * ff + sep + t + tail
    return out.rjust(256, b"\0")[:256] if len(out) != 256 else out


def test_forgery_shaped_encodings_are_refused_although_the_rsa_maths_is_right():
    data = presence.signed_data(presence.REMOVE, MSG)
    digest = hashlib.sha256(data).digest()
    t = presence.DIGEST_INFO_SHA256 + digest
    assert check(ALICE.raw_sign(_block(t)))  # the builder makes the real encoding
    forgeries = {
        # Bleichenbacher 2006: the digest moved up, garbage after it, a short padding run
        "garbage after the digest": _block(t, ff=8, tail=b"\x5a" * (256 - 3 - 8 - len(t))),
        "a SHA-512 OID with the SHA-256 digest": _block(bytes.fromhex("3051300d060960864801650304020305000440") + digest
                                                        + b"\0" * 32),
        "a DigestInfo without the NULL": _block(bytes.fromhex("302f300b0609608648016503040201") + b"\x04\x20" + digest),
        "padding bytes missing (00 01 00 ...)": _block(t, ff=0, head=b"\x00\x01", tail=b"").rjust(256, b"\0"),
        "padding of zeros": _block(t).replace(b"\xff", b"\x00"),
        "block type 02": b"\x00\x02" + _block(t)[2:],
        "block type 00": b"\x00\x00" + _block(t)[2:],
        "no leading zero": b"\x01\x01" + _block(t)[2:],
        "no separator": _block(t, sep=b"\xff"),
        "the digest of the digest (a pre-hashed input)": _block(presence.DIGEST_INFO_SHA256
                                                                + hashlib.sha256(digest).digest()),
        "the raw digest without DigestInfo": _block(digest),
    }
    for name, block in forgeries.items():
        assert len(block) == 256, name
        assert not check(ALICE.raw_sign(block)), name


def test_messages_are_unambiguous_and_purposes_come_from_the_list():
    assert presence.message("a", "b") == b"a\0b"
    for bad in (("a\0b",), ("",), ("café",), ("a b",), ("x" * 257,), (), (5,)):
        with pytest.raises(ValueError):
            presence.message(*bad)
    for purpose in presence.PURPOSES:
        assert presence.signed_data(purpose, b"m") == purpose.encode() + b"\0m"
    for purpose in ("mc-approve-v1", "mc-launch-v2", "", "mc-launch-v1\0", "MC-LAUNCH-V1"):
        with pytest.raises(ValueError):
            presence.signed_data(purpose, b"m")
    with pytest.raises(ValueError):
        presence.signed_data(presence.LAUNCH, b"x" * (presence.MAX_MESSAGE_BYTES + 1))
    assert presence.RESERVED_PURPOSES == ("mc-approve-v1",) and "mc-approve-v1" not in presence.PURPOSES


def test_signatures_and_keys_arrive_as_canonical_base64_only():
    sig = ALICE.sign(presence.REMOVE, MSG)
    text = base64.b64encode(sig).decode()
    assert presence.decode_signature(text) == sig
    for bad in (text.rstrip("="), text + "=", text.replace("+", "-"), " " + text, text[:-4], base64.b64encode(sig + b"\0").decode(),
                base64.urlsafe_b64encode(sig).decode() if b"-" in base64.urlsafe_b64encode(sig) else "!", None, 5):
        assert presence.decode_signature(bad) is None, bad
    # the same 256 bytes spelled with non-zero padding bits (b64decode accepts it; only the canonical spelling passes)
    assert text.endswith("==")
    last = text[-3]
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef" "ghijklmnopqrstuv" "wxyz0123456789+/"
    sloppy = text[:-3] + alphabet[alphabet.index(last) | 1] + "=="
    assert sloppy != text and base64.b64decode(sloppy) == sig
    assert presence.decode_signature(sloppy) is None
    assert presence.decode_key(ALICE.b64) == ALICE.der
    assert presence.decode_key(ALICE.b64 + "\n") is None and presence.decode_key("") is None


# --- 3. challenges ----------------------------------------------------------------------------------------------------------------
def test_a_challenge_is_single_use_and_bound_to_its_purpose_and_value():
    clock = Clock()
    ch = presence.Challenges(clock=clock)
    nonce = ch.issue(presence.REMOVE, ALICE.fp)
    assert presence.NONCE_RX.fullmatch(nonce)
    assert ch.consume(presence.REMOVE, ALICE.fp, nonce)
    assert not ch.consume(presence.REMOVE, ALICE.fp, nonce), "single use"
    for purpose, bind in ((presence.ENROL, ALICE.fp), (presence.REMOVE, MALLORY.fp), (presence.LAUNCH, ALICE.fp)):
        n = ch.issue(presence.REMOVE, ALICE.fp)
        assert not ch.consume(purpose, bind, n)
        assert not ch.consume(presence.REMOVE, ALICE.fp, n), "a wrong try uses the nonce up"
    assert not ch.consume(presence.REMOVE, ALICE.fp, "0" * 32) and not ch.consume(presence.REMOVE, ALICE.fp, None)
    assert len(ch) == 0


def test_a_challenge_expires():
    clock = Clock()
    ch = presence.Challenges(clock=clock)
    nonce = ch.issue(presence.LAUNCH, "0a1b2c3d-0000-4000-8000-000000000001")
    other = ch.issue(presence.LAUNCH, "x")
    clock.t += presence.CHALLENGE_TTL_S - 0.01
    assert ch.consume(presence.LAUNCH, "0a1b2c3d-0000-4000-8000-000000000001", nonce)
    clock.t += 0.02
    assert not ch.consume(presence.LAUNCH, "x", other), "expired"
    assert presence.CHALLENGE_TTL_S == 120.0


def test_issue_refuses_unknown_purposes_bad_binds_and_a_full_pool_of_other_binds():
    clock = Clock()
    ch = presence.Challenges(clock=clock, cap=3)
    for purpose in ("mc-approve-v1", "nope", None):
        assert ch.issue(purpose, "x") is None
    for bind in ("", "a b", "x" * 129, None, "a\0b"):
        assert ch.issue(presence.LAUNCH, bind) is None
    live = [ch.issue(presence.LAUNCH, f"b{i}") for i in range(3)]
    assert None not in live and ch.issue(presence.LAUNCH, "b4") is None, "full of other binds: refused"
    assert all(ch.consume(presence.LAUNCH, f"b{i}", n) for i, n in enumerate(live)), "no other bind's was evicted"
    for i in range(3):
        ch.issue(presence.LAUNCH, f"b{i}")
    clock.t += presence.CHALLENGE_TTL_S + 1
    assert ch.issue(presence.LAUNCH, "b5") is not None, "expired ones make room"
    assert len({ch.issue(presence.LAUNCH, "u") for _ in range(2)}) == 2
    assert presence.MAX_CHALLENGES == 32


def test_each_purpose_has_its_own_pool():
    """Second review item 4: a full book of one purpose (a flood of enrolment challenges) never blocks another."""
    ch = presence.Challenges(clock=Clock(), cap=2)
    for i in range(2):
        assert ch.issue(presence.ENROL, f"{i:064x}") is not None
    assert ch.issue(presence.ENROL, f"{9:064x}") is None, "the enrolment pool is full"
    launch = ch.issue(presence.LAUNCH, "0a1b2c3d-0000-4000-8000-000000000001")
    remove = ch.issue(presence.REMOVE, ALICE.fp)
    assert launch is not None and remove is not None, "launches and removals have pools of their own"
    assert ch.consume(presence.LAUNCH, "0a1b2c3d-0000-4000-8000-000000000001", launch)
    assert ch.consume(presence.REMOVE, ALICE.fp, remove)


def test_a_full_pool_evicts_the_oldest_challenge_for_the_same_purpose_and_bind():
    """Second review item 4: a retry never locks its own caller out. Only the oldest live challenge for the SAME
    (purpose, bind) makes room; the same bind under another purpose, and other binds, are left alone."""
    clock = Clock()
    ch = presence.Challenges(clock=clock, cap=3)
    oldest = ch.issue(presence.ENROL, ALICE.fp)
    clock.t += 1
    newer = ch.issue(presence.ENROL, ALICE.fp)
    clock.t += 1
    other = ch.issue(presence.ENROL, MALLORY.fp)
    removal = ch.issue(presence.REMOVE, ALICE.fp)  # the same bind, another purpose (another pool)
    clock.t += 1
    fresh = ch.issue(presence.ENROL, ALICE.fp)
    assert fresh is not None and len(ch) == 4
    assert not ch.consume(presence.ENROL, ALICE.fp, oldest), "the oldest for (enrol, alice) was evicted"
    assert ch.consume(presence.ENROL, ALICE.fp, newer), "not the newer one"
    assert ch.consume(presence.ENROL, MALLORY.fp, other), "not another bind's"
    assert ch.consume(presence.REMOVE, ALICE.fp, removal), "not another purpose's"
    assert ch.consume(presence.ENROL, ALICE.fp, fresh)


# --- 4. enrolment ---------------------------------------------------------------------------------------------------------------------
def reenrol(p: presence.Presence, new: VecKey, signer: VecKey, *, bind=None, purpose=presence.ENROL, nonce=None):
    nonce = nonce or p.issue(purpose, bind or new.fp)
    sig = signer.sign_b64(presence.ENROL, presence.message(nonce, new.fp))
    return p.enrol(new.b64, None, nonce, sig), nonce


def kinds(p):
    return [a["kind"] for a in p.status()["alerts"]]


def test_the_first_key_is_accepted_and_raises_an_alert(tmp_path):
    p = make(tmp_path / "agents")
    p.start()
    assert p.status() == {"enrolled": False, "fingerprint": None, "enrolled_at": None, "tpm_backed": None,
                          "off_reason": None, "alerts": []}
    status, body = p.enrol(ALICE.b64, True)
    assert (status, body) == (200, {"ok": True, "fingerprint": ALICE.fp, "enrolled_at": "2026-11-18T12:00:00.000Z"})
    s = p.status()
    assert s["enrolled"] and s["fingerprint"] == ALICE.fp and s["tpm_backed"] is True and s["off_reason"] is None
    assert kinds(p) == ["enrolled"]
    doc = json.loads((tmp_path / "agents" / presence.KEY_FILE).read_text())
    assert doc == {"version": 1, "public_key_spki_der_b64": ALICE.b64, "fingerprint": ALICE.fp,
                   "enrolled_at": "2026-11-18T12:00:00.000Z", "tpm_backed": True}
    winsec.check_private(tmp_path / "agents" / presence.KEY_FILE)
    winsec.check_private(tmp_path / "agents" / presence.STATE_FILE)


def test_a_second_key_needs_a_signature_by_the_current_one(tmp_path):
    p = make(tmp_path / "agents")
    p.enrol(ALICE.b64)
    assert p.enrol(MALLORY.b64) == (409, {"error": "key exists"})
    assert p.enrol(ALICE.b64) == (409, {"error": "key exists"}), "even the same key"
    (status, _), _n = reenrol(p, MALLORY, MALLORY)  # the new key vouching for itself
    assert status == 403
    assert p.current_fingerprint() == ALICE.fp and kinds(p) == ["enrolled"]
    (status, body), _n = reenrol(p, MALLORY, ALICE)  # rotation, signed by the current key
    assert status == 200 and body["fingerprint"] == MALLORY.fp
    assert p.current_fingerprint() == MALLORY.fp and kinds(p) == ["enrolled", "enrolled"]


def test_the_enrolment_challenge_cannot_be_replayed_or_moved(tmp_path):
    clock = Clock()
    p = make(tmp_path / "agents", mono=clock)
    p.enrol(ALICE.b64)
    (status, _), nonce = reenrol(p, ALICE, ALICE)  # re-confirm the same key
    assert status == 200
    (status, _), _ = reenrol(p, ALICE, ALICE, nonce=nonce)
    assert status == 403, "a used nonce"
    (status, _), _ = reenrol(p, MALLORY, ALICE, bind=ALICE.fp)
    assert status == 403, "a challenge bound to another fingerprint"
    (status, _), _ = reenrol(p, MALLORY, ALICE, purpose=presence.REMOVE, bind=MALLORY.fp)
    assert status == 403, "a removal challenge"
    nonce = p.issue(presence.ENROL, MALLORY.fp)
    clock.t += presence.CHALLENGE_TTL_S + 1
    (status, _), _ = reenrol(p, MALLORY, ALICE, nonce=nonce)
    assert status == 403, "expired"
    nonce = p.issue(presence.ENROL, MALLORY.fp)
    bad = ALICE.sign_b64(presence.ENROL, presence.message(nonce, ALICE.fp))  # signed over another fingerprint
    assert p.enrol(MALLORY.b64, None, nonce, bad)[0] == 403
    assert p.current_fingerprint() == ALICE.fp and kinds(p) == ["enrolled", "enrolled"]


def test_every_accepted_enrolment_raises_one_alert_and_the_list_is_bounded(tmp_path):
    p = make(tmp_path / "agents")
    p.enrol(ALICE.b64)
    for _ in range(presence.MAX_ALERTS + 5):
        assert reenrol(p, ALICE, ALICE)[0][0] == 200
    alerts = p.status()["alerts"]
    assert len(alerts) == presence.MAX_ALERTS and {a["kind"] for a in alerts} == {"enrolled"}
    assert len({a["alert_id"] for a in alerts}) == presence.MAX_ALERTS and alerts[-1]["alert_id"].endswith(
        f"{presence.MAX_ALERTS + 6:012x}"), "the newest are kept"


def test_the_demo_key_is_refused_outside_demo_mode_and_accepted_in_it(tmp_path):
    real = make(tmp_path / "real")
    assert real.enrol(DEMO.b64) == (400, {"error": "demo key"})
    assert not (tmp_path / "real" / presence.KEY_FILE).exists()
    demo = make(tmp_path / "demo", demo=True)
    assert demo.enrol(DEMO.b64)[0] == 200
    nonce = demo.issue(presence.LAUNCH, "launch-1")
    assert demo.proof(presence.LAUNCH, "launch-1", nonce, DEMO.sign(presence.LAUNCH, b"m"), b"m")
    # a demo key file planted where the real collector reads it: presence is off, nothing verifies
    (tmp_path / "real" / presence.KEY_FILE).write_bytes((tmp_path / "demo" / presence.KEY_FILE).read_bytes())
    fresh = make(tmp_path / "real")
    assert fresh.status()["off_reason"] in ("changed", "demo_key")
    assert not fresh.verify(presence.LAUNCH, b"m", DEMO.sign(presence.LAUNCH, b"m"))
    p = make(tmp_path / "real2")
    p.enrol(ALICE.b64)
    nonce = p.issue(presence.ENROL, DEMO.fp)
    assert p.enrol(DEMO.b64, None, nonce, ALICE.sign_b64(presence.ENROL, presence.message(nonce, DEMO.fp))) == \
        (400, {"error": "demo key"}), "not even signed by the current key"


def test_the_demo_key_file_alone_is_off_with_its_own_reason(tmp_path):
    """The demo key written by an accepted enrolment in a folder whose baseline then matches (as if a demo build wrote
    the real folder): the baseline is fine, the key is the demo key, so presence is off for that reason."""
    demo = make(tmp_path / "agents", demo=True)
    demo.enrol(DEMO.b64)
    real = make(tmp_path / "agents")
    assert real.status()["off_reason"] == "demo_key"
    assert not real.verify(presence.LAUNCH, b"m", DEMO.sign(presence.LAUNCH, b"m"))
    # and the demo key (whose private half is public) can't vouch for a new key either
    nonce = real.issue(presence.ENROL, ALICE.fp)
    assert real.enrol(ALICE.b64, None, nonce, DEMO.sign_b64(presence.ENROL, presence.message(nonce, ALICE.fp))) == \
        (409, {"error": "reset needed"}), "second review R2-4: no proof can work here, so the hand reset is named"
    assert real.current_fingerprint() == DEMO.fp


@pytest.mark.parametrize("value", ["", "!!!!", base64.b64encode(b"\x30\x00").decode(), ALICE.b64[:-4],
                                   base64.b64encode(spki(outer_tail=b"\0")).decode(), 5, None])
def test_a_malformed_key_is_400_and_changes_nothing(tmp_path, value):
    p = make(tmp_path / "agents")
    assert p.enrol(value) == (400, {"error": "invalid key"})
    assert p.status()["enrolled"] is False and kinds(p) == []
    assert p.enrol(ALICE.b64, "yes") == (400, {"error": "invalid request"})


# --- 5. tamper: live and across a restart -----------------------------------------------------------------------------------------
def swap_key_file(folder: Path, key: VecKey) -> None:
    """What a same-user agent could do: write a well-formed key file of its own (it bypasses the collector)."""
    doc = {"version": 1, "public_key_spki_der_b64": key.b64, "fingerprint": key.fp,
           "enrolled_at": "2026-11-18T13:00:00.000Z", "tpm_backed": None}
    (folder / presence.KEY_FILE).write_text(json.dumps(doc, separators=(",", ":"), sort_keys=True))


def test_a_live_swap_turns_presence_off_with_one_alert_and_nothing_verifies(tmp_path):
    folder = tmp_path / "agents"
    p = make(folder)
    p.enrol(ALICE.b64)
    assert p.verify(presence.LAUNCH, b"m", ALICE.sign(presence.LAUNCH, b"m"))
    swap_key_file(folder, MALLORY)
    s = p.status()
    assert s["off_reason"] == "changed" and s["fingerprint"] == MALLORY.fp
    assert kinds(p) == ["enrolled", "changed"]
    assert not p.verify(presence.LAUNCH, b"m", MALLORY.sign(presence.LAUNCH, b"m")), "the swapped-in key"
    assert not p.verify(presence.LAUNCH, b"m", ALICE.sign(presence.LAUNCH, b"m")), "the old key either"
    nonce = p.issue(presence.LAUNCH, "l1")
    assert not p.proof(presence.LAUNCH, "l1", nonce, MALLORY.sign(presence.LAUNCH, b"m"), b"m")
    for _ in range(3):
        p.status()
    assert kinds(p) == ["enrolled", "changed"], "one alert per change, not per look"
    swap_key_file(folder, ALICE)  # and changed again (other bytes than enrolled)
    p.status()
    assert kinds(p) == ["enrolled", "changed", "changed"]


def test_a_swap_during_the_check_can_not_slip_between_the_hash_and_the_read(tmp_path):
    """Review R1: the bytes hashed are the bytes parsed. A swap timed inside the check (here: during the ACL check, between
    the moments a hash and a second read would happen) and swapped back afterwards never gets its key used."""
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)
    original = (folder / presence.KEY_FILE).read_bytes()
    swap_key_file(folder, MALLORY)
    evil = (folder / presence.KEY_FILE).read_bytes()
    (folder / presence.KEY_FILE).write_bytes(original)
    flips = []

    def racing_check(path):
        if Path(path).name == presence.KEY_FILE and not flips:
            flips.append(1)
            Path(path).write_bytes(evil)

    p = make(folder, check=racing_check)
    accepted = p.verify(presence.LAUNCH, b"m", MALLORY.sign(presence.LAUNCH, b"m"))
    (folder / presence.KEY_FILE).write_bytes(original)
    assert flips and not accepted
    assert "changed" in kinds(p), "the swapped bytes were seen and raised the alert"


def test_a_swap_right_after_the_hash_is_never_parsed(tmp_path, monkeypatch):
    """Review R1, the other side: the file swapped just after its bytes were hashed (and before any second read) is
    not what gets parsed: the hashed, matching bytes are."""
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)
    original = (folder / presence.KEY_FILE).read_bytes()
    swap_key_file(folder, MALLORY)
    evil = (folder / presence.KEY_FILE).read_bytes()
    (folder / presence.KEY_FILE).write_bytes(original)
    real = hashlib.sha256

    class Racing:
        @staticmethod
        def sha256(data=b""):
            out = real(data)
            if data == original:
                (folder / presence.KEY_FILE).write_bytes(evil)
            return out

    p = make(folder)
    monkeypatch.setattr(presence, "hashlib", Racing)
    try:
        assert not p.verify(presence.LAUNCH, b"m", MALLORY.sign(presence.LAUNCH, b"m"))
    finally:
        monkeypatch.setattr(presence, "hashlib", hashlib)
        (folder / presence.KEY_FILE).write_bytes(original)


def test_a_removal_deletes_only_the_key_that_was_proved(tmp_path):
    """Review R2: an enrolment landing between the removal proof and the removal leaves the new key alone."""
    p = make(tmp_path / "agents")
    p.enrol(ALICE.b64)
    nonce = p.issue(presence.REMOVE, ALICE.fp)
    msg = presence.message(nonce, ALICE.fp)
    assert p.proof(presence.REMOVE, ALICE.fp, nonce, ALICE.sign(presence.REMOVE, msg), msg)
    (status, _), _n = reenrol(p, MALLORY, ALICE)  # rotation lands in between
    assert status == 200
    assert p.remove() == (409, {"error": "key changed"})
    assert p.current_fingerprint() == MALLORY.fp
    assert p.remove() == (409, {"error": "key changed"}), "no proof: nothing deleted"


def test_a_deleted_or_garbled_key_file_is_a_change_too(tmp_path):
    folder = tmp_path / "agents"
    p = make(folder)
    p.enrol(ALICE.b64)
    (folder / presence.KEY_FILE).unlink()
    assert p.status() == {**p.status(), "enrolled": False, "off_reason": "changed"}
    assert p.enrol(ALICE.b64) == (409, {"error": "key exists"}), "no first-key rule after a deletion"
    q = make(tmp_path / "b")
    q.enrol(ALICE.b64)
    (tmp_path / "b" / presence.KEY_FILE).write_text("{not json")
    s = q.status()
    assert s["off_reason"] == "changed" and s["enrolled"] is False


def test_a_swap_while_the_collector_is_down_is_caught_at_its_next_start(tmp_path):
    folder = tmp_path / "agents"
    first = make(folder)
    first.start()
    first.enrol(ALICE.b64)
    del first  # the collector stops
    swap_key_file(folder, MALLORY)
    second = make(folder)  # a new process: nothing in memory
    second.start()
    assert second.status()["off_reason"] == "changed"
    assert [a["kind"] for a in second.status()["alerts"]] == ["enrolled", "changed"], "the baseline was persisted"
    assert not second.verify(presence.LAUNCH, b"m", MALLORY.sign(presence.LAUNCH, b"m"))
    third = make(folder)  # and it stays off across another restart, with no second alert
    assert third.status()["off_reason"] == "changed" and kinds(third) == ["enrolled", "changed"]


def test_an_unchanged_key_survives_a_restart(tmp_path):
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)
    again = make(folder)
    again.start()
    assert again.status()["off_reason"] is None
    assert again.verify(presence.LAUNCH, b"m", ALICE.sign(presence.LAUNCH, b"m"))


@pytest.mark.parametrize("damage", ["delete", "garble", "rewrite-baseline-absent", "accepted-garbled",
                                    "accepted-missing", "accepted-dropped"])
def test_a_missing_or_garbled_state_file_with_a_key_present_is_a_change(tmp_path, damage):
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)
    state = folder / presence.STATE_FILE
    if damage == "delete":
        state.unlink()
    elif damage == "garble":
        state.write_text("[]")
    else:
        doc = json.loads(state.read_text())
        if damage == "rewrite-baseline-absent":  # an agent resets the baseline to "nothing enrolled"
            doc["baseline"] = "absent"
        elif damage == "accepted-garbled":
            doc["accepted"] = ALICE.b64[:-8] + "AAAAAAA="
        elif damage == "accepted-missing":  # a baseline with no accepted key
            doc["accepted"] = None
        else:
            del doc["accepted"]
        state.write_text(json.dumps(doc))
    p = make(folder)
    p.start()
    assert p.status()["off_reason"] == "changed"
    assert not p.verify(presence.LAUNCH, b"m", ALICE.sign(presence.LAUNCH, b"m"))
    assert reenrol(p, ALICE, ALICE)[0] == (409, {"error": "reset needed"}), "no trusted accepted key: the hand reset"


def test_while_running_the_baseline_in_memory_wins_over_an_edited_state_file(tmp_path):
    """An agent that swaps the key AND rewrites the state file to match fools nothing while the collector runs."""
    folder = tmp_path / "agents"
    p = make(folder)
    p.enrol(ALICE.b64)
    swap_key_file(folder, MALLORY)
    forged = json.loads((folder / presence.STATE_FILE).read_text())
    forged["baseline"] = "sha256:" + hashlib.sha256((folder / presence.KEY_FILE).read_bytes()).hexdigest()
    forged["accepted"] = MALLORY.b64
    (folder / presence.STATE_FILE).write_text(json.dumps(forged))
    assert p.status()["off_reason"] == "changed"
    assert reenrol(p, MALLORY, MALLORY)[0][0] == 403, "the accepted key in memory wins over the edited file too"


def test_the_first_start_ever_is_on_with_nothing_enrolled(tmp_path):
    folder = tmp_path / "agents"
    p = make(folder)
    p.start()
    assert p.status()["off_reason"] is None and (folder / presence.STATE_FILE).exists()
    assert not p.verify(presence.LAUNCH, b"m", ALICE.sign(presence.LAUNCH, b"m")), "nothing enrolled"


def test_a_key_planted_before_the_first_start_is_a_change(tmp_path):
    folder = tmp_path / "agents"
    folder.mkdir()
    swap_key_file(folder, MALLORY)
    p = make(folder)
    p.start()
    assert p.status()["off_reason"] == "changed" and kinds(p) == ["changed"]
    # no key was ever accepted, so nothing can sign a re-enrolment: only the hand reset helps
    assert reenrol(p, MALLORY, MALLORY)[0] == (409, {"error": "reset needed"})
    assert reenrol(p, ALICE, ALICE)[0] == (409, {"error": "reset needed"})
    (folder / presence.KEY_FILE).unlink()  # deleting the planted key alone (while running) doesn't reopen the rule
    assert p.enrol(MALLORY.b64) == (409, {"error": "key exists"}) and p.status()["off_reason"] == "changed"


def test_re_confirming_with_the_key_file_s_own_key_is_refused_after_a_swap(tmp_path):
    """Second review item 1(b), flipped: an agent that swaps in its key and re-enrols it signed by that same key (the
    key file's own) gets nowhere. Only the last ACCEPTED key can sign a re-enrolment."""
    folder = tmp_path / "agents"
    p = make(folder)
    p.enrol(ALICE.b64)
    swap_key_file(folder, MALLORY)
    assert p.status()["off_reason"] == "changed"
    assert reenrol(p, MALLORY, MALLORY)[0] == (403, {"error": "proof refused"}), "the key file's own key"
    assert reenrol(p, ALICE, MALLORY)[0] == (403, {"error": "proof refused"}), "nor vouching for the user's key"
    assert p.status()["off_reason"] == "changed" and kinds(p) == ["enrolled", "changed"]
    assert not p.verify(presence.LAUNCH, b"m", MALLORY.sign(presence.LAUNCH, b"m"))


def test_a_tampered_key_re_confirmed_by_the_last_accepted_key_is_on_again(tmp_path):
    folder = tmp_path / "agents"
    p = make(folder)
    p.enrol(ALICE.b64)
    swap_key_file(folder, ALICE)  # the same key, other bytes (say, a tool rewrote the file: the hand check's step 6)
    assert p.status()["off_reason"] == "changed"
    (status, _), _ = reenrol(p, ALICE, ALICE)  # the user re-confirms in Settings (Hello signs)
    assert status == 200 and p.status()["off_reason"] is None
    assert kinds(p) == ["enrolled", "changed", "enrolled"]
    assert p.verify(presence.LAUNCH, b"m", ALICE.sign(presence.LAUNCH, b"m"))
    swap_key_file(folder, MALLORY)  # and after a real swap, the user's key (the last accepted) re-confirms itself
    assert p.status()["off_reason"] == "changed"
    assert reenrol(p, ALICE, ALICE)[0][0] == 200 and p.status()["fingerprint"] == ALICE.fp
    assert p.status()["off_reason"] is None


def test_after_a_hand_deletion_the_first_key_rule_does_not_apply_again(tmp_path):
    """Second review item 1(a), flipped: deleting the key file while the collector runs (by an agent, or by hand) does
    not reopen the no-proof first-key path. Presence stays off until the last accepted key re-confirms."""
    folder = tmp_path / "agents"
    p = make(folder)
    p.enrol(ALICE.b64)
    swap_key_file(folder, MALLORY)
    assert p.status()["off_reason"] == "changed"
    (folder / presence.KEY_FILE).unlink()
    assert p.enrol(MALLORY.b64) == (409, {"error": "key exists"}), "an agent's key: no first-key path"
    assert p.enrol(ALICE.b64) == (409, {"error": "key exists"}), "not even the user's key without a proof"
    assert reenrol(p, MALLORY, MALLORY)[0] == (403, {"error": "proof refused"})
    assert p.status()["off_reason"] == "changed" and not (folder / presence.KEY_FILE).exists()
    assert reenrol(p, ALICE, ALICE)[0][0] == 200 and p.status()["off_reason"] is None


def test_a_deletion_while_the_collector_is_down_stays_off_at_the_next_start(tmp_path):
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)
    (folder / presence.KEY_FILE).unlink()
    p = make(folder)
    p.start()
    assert p.status()["off_reason"] == "changed"
    assert p.enrol(MALLORY.b64) == (409, {"error": "key exists"})
    assert reenrol(p, MALLORY, MALLORY)[0] == (403, {"error": "proof refused"})
    assert reenrol(p, ALICE, ALICE)[0][0] == 200, "the persisted last accepted key re-confirms"


def test_the_recovery_is_both_files_deleted_with_the_collector_stopped(tmp_path):
    """Second review item 1(iii): a lost Hello key (or a planted one): the user deletes BOTH files by hand with the
    collector stopped, and the next start is a first start. The same power a same-user agent has."""
    folder = tmp_path / "agents"
    make(folder).enrol(MALLORY.b64)  # say, an agent's key, or a key the user can no longer sign with
    (folder / presence.KEY_FILE).unlink()
    (folder / presence.STATE_FILE).unlink()
    p = make(folder)
    p.start()
    assert p.status()["off_reason"] is None and p.status()["enrolled"] is False
    assert p.enrol(ALICE.b64)[0] == 200 and p.status()["off_reason"] is None
    removed = make(tmp_path / "removed")  # the other way back to the first-key rule: a proved /presence/remove
    removed.enrol(ALICE.b64)
    nonce = removed.issue(presence.REMOVE, ALICE.fp)
    msg = presence.message(nonce, ALICE.fp)
    assert removed.proof(presence.REMOVE, ALICE.fp, nonce, ALICE.sign(presence.REMOVE, msg), msg)
    assert removed.remove() == (200, {"ok": True})
    restarted = make(tmp_path / "removed")  # the removal's state is a first start's, across a restart too
    assert restarted.status()["off_reason"] is None
    assert restarted.enrol(MALLORY.b64)[0] == 200


def test_known_gap_stopping_the_collector_and_rewriting_both_files_is_not_detected(tmp_path):
    """Second review item 1(c), pinned AS A KNOWN GAP (the report's threat table): an agent that stops the collector and
    rewrites BOTH files (its key, a matching baseline, itself as the accepted key, a clean alert list) is trusted at the
    next start. Only the desktop app's own check (the collector's key is not this device's Hello key) shows it. If
    this test starts failing because the gap got closed (say, TPM attestation), update the report and this name."""
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)
    swap_key_file(folder, MALLORY)
    forged = {"version": 1, "baseline": "sha256:" + hashlib.sha256((folder / presence.KEY_FILE).read_bytes()).hexdigest(),
              "observed": None, "off_reason": None, "accepted": MALLORY.b64, "alerts": []}
    (folder / presence.STATE_FILE).write_text(json.dumps(forged))
    p = make(folder)
    p.start()
    s = p.status()
    assert s["off_reason"] is None and s["fingerprint"] == MALLORY.fp and s["alerts"] == [], "undetected"
    assert p.verify(presence.LAUNCH, b"m", MALLORY.sign(presence.LAUNCH, b"m")), "the agent's signatures verify"


def test_a_state_file_rewritten_alone_while_down_is_a_change(tmp_path):
    """Second review R2-2: the key file untouched, the state file rewritten (a matching baseline, another key as the
    accepted one): presence is off with an alert at the next start, and nothing verifies."""
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)
    doc = json.loads((folder / presence.STATE_FILE).read_text())
    doc.update(accepted=MALLORY.b64, alerts=[])
    (folder / presence.STATE_FILE).write_text(json.dumps(doc))
    p = make(folder)
    p.start()
    assert p.status()["off_reason"] == "changed" and kinds(p) == ["changed"]
    assert not p.verify(presence.LAUNCH, b"m", ALICE.sign(presence.LAUNCH, b"m"))
    assert not p.verify(presence.LAUNCH, b"m", MALLORY.sign(presence.LAUNCH, b"m"))
    assert make(folder).status()["off_reason"] == "changed" and kinds(make(folder)) == ["changed"], "persisted, once"


@pytest.mark.parametrize("baseline", [1, [], None, {"a": 1}, True])
def test_a_state_file_with_a_non_string_baseline_is_untrusted_not_a_crash(tmp_path, baseline):
    """Second review R2-1: the collector must still start."""
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)
    doc = json.loads((folder / presence.STATE_FILE).read_text())
    doc["baseline"] = baseline
    (folder / presence.STATE_FILE).write_text(json.dumps(doc))
    p = make(folder)
    p.start()
    assert p.status()["off_reason"] == "changed"


def test_an_accepted_key_that_is_not_the_key_file_s_verifies_nothing(tmp_path):
    """verify() needs the key file's key to BE the last accepted key, even when the baseline matches (a state file
    rewritten with the old accepted key but a baseline for a swapped file)."""
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)
    swap_key_file(folder, MALLORY)
    doc = json.loads((folder / presence.STATE_FILE).read_text())
    doc["baseline"] = "sha256:" + hashlib.sha256((folder / presence.KEY_FILE).read_bytes()).hexdigest()
    (folder / presence.STATE_FILE).write_text(json.dumps(doc))
    p = make(folder)
    assert p.status()["off_reason"] == "changed", "second review R2-2: a key file that isn't the accepted key"
    assert kinds(p) == ["enrolled", "changed"]
    assert not p.verify(presence.LAUNCH, b"m", MALLORY.sign(presence.LAUNCH, b"m")), "the file's key"
    assert not p.verify(presence.LAUNCH, b"m", ALICE.sign(presence.LAUNCH, b"m")), "the accepted key, not in the file"


def test_a_key_file_that_fails_the_privacy_check_is_off_and_verifies_nothing(tmp_path):
    folder = tmp_path / "agents"
    make(folder).enrol(ALICE.b64)

    def not_private(path):
        if Path(path).name == presence.KEY_FILE:
            raise winsec.NotPrivate("readable by another principal")

    p = make(folder, check=not_private)
    assert p.status()["off_reason"] == "unreadable" and p.status()["enrolled"] is False
    assert not p.verify(presence.LAUNCH, b"m", ALICE.sign(presence.LAUNCH, b"m"))
    nonce = p.issue(presence.ENROL, ALICE.fp)  # the accepted key may re-confirm, but the file still fails the check
    assert p.enrol(ALICE.b64, None, nonce, ALICE.sign_b64(presence.ENROL, presence.message(nonce, ALICE.fp))) == \
        (500, {"error": "key not saved"})
    assert p.status()["off_reason"] == "unreadable"


def test_a_state_that_cannot_be_saved_stays_off_in_memory(tmp_path, monkeypatch, caplog):
    folder = tmp_path / "agents"
    p = make(folder)
    p.enrol(ALICE.b64)

    def broken(*_a, **_k):
        raise OSError("synthetic")

    monkeypatch.setattr(presence.agents_settings, "_write", broken)
    swap_key_file(folder, MALLORY)
    with caplog.at_level(logging.WARNING):
        assert p.status()["off_reason"] == "changed"
    assert "presence state not saved (OSError)" in caplog.text
    assert p.enrol(MALLORY.b64) == (409, {"error": "key exists"})


# --- 6. verify (B7's contract) and the PRESENCE proof --------------------------------------------------------------------------
def test_an_enrolment_with_a_known_nonce_burns_it_whatever_the_signature(tmp_path):
    """Second review item 5: the nonce is used up before the signature is even decoded."""
    p = make(tmp_path / "agents")
    p.enrol(ALICE.b64)
    for garbage in ("!!!", "AAAA", None, 5):
        nonce = p.issue(presence.ENROL, ALICE.fp)
        assert p.enrol(ALICE.b64, None, nonce, garbage)[0] in (403,)
        assert reenrol(p, ALICE, ALICE, nonce=nonce)[0] == (403, {"error": "proof refused"}), f"burnt by {garbage!r}"
    assert len(p.challenges) == 0


def test_a_proof_with_a_known_nonce_burns_it_whatever_the_signature(tmp_path):
    p = make(tmp_path / "agents")
    p.enrol(ALICE.b64)
    msg = presence.message(ALICE.fp)
    nonce = p.issue(presence.REMOVE, ALICE.fp)
    assert not p.proof(presence.REMOVE, ALICE.fp, nonce, None, msg)
    assert not p.proof(presence.REMOVE, ALICE.fp, nonce, ALICE.sign(presence.REMOVE, msg), msg), "burnt"


def test_verify_and_proof_are_purpose_bound(tmp_path):
    p = make(tmp_path / "agents")
    p.enrol(ALICE.b64)
    msg = presence.message("0a1b2c3d-0000-4000-8000-000000000001", "0" * 32, "a" * 64)
    assert p.verify(presence.LAUNCH, msg, ALICE.sign(presence.LAUNCH, msg))
    assert not p.verify(presence.REMOVE, msg, ALICE.sign(presence.LAUNCH, msg))
    assert not p.verify("mc-approve-v1", msg, ALICE.sign(presence.LAUNCH, msg))
    nonce = p.issue(presence.LAUNCH, "L")
    assert not p.proof(presence.LAUNCH, "L", nonce, ALICE.sign(presence.LAUNCH, b"other"), msg)
    assert not p.proof(presence.LAUNCH, "L", nonce, ALICE.sign(presence.LAUNCH, msg), msg), "the failed try used it up"
    nonce = p.issue(presence.LAUNCH, "L")
    assert p.proof(presence.LAUNCH, "L", nonce, ALICE.sign(presence.LAUNCH, msg), msg)
    assert not p.proof("mc-approve-v1", "L", p.issue(presence.LAUNCH, "L"), ALICE.sign(presence.LAUNCH, msg), msg)


def test_nothing_is_logged_but_fixed_words(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    folder = tmp_path / "agents"
    p = make(folder)
    p.enrol(ALICE.b64)
    (status, _), nonce = reenrol(p, ALICE, ALICE)
    swap_key_file(folder, MALLORY)
    p.status()
    for secret in (ALICE.fp, MALLORY.fp, ALICE.b64[:40], nonce, str(folder)):
        assert secret not in caplog.text


# --- 7. the channel: routes, principals, the whole hop through server.py ---------------------------------------------------------
class Channel:
    """A real ChannelServer with the collector's routes and a real Presence (temp folder), plus a real CollectorClient."""

    def __init__(self, folder: Path, store_dir: Path):
        self.store = Store(store_dir / "events.sqlite3", Salt.fixed())
        self.collector = collector.Collector(self.store, {})
        self.collector.presence = make(folder)
        self.routes = collector.build_routes(self.collector, KEY)
        self.server = channel.ChannelServer(0, self.routes)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.client = api.CollectorClient(KEY, self.server.port)

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.store.close()


@pytest.fixture
def ch(tmp_path):
    c = Channel(tmp_path / "agents", tmp_path)
    try:
        yield c
    finally:
        c.close()


def test_the_routes_and_their_principals(ch):
    table = {(r.method, r.path): r.principal for r in ch.routes}
    for route in (("GET", "/presence"), ("POST", "/presence/challenge"), ("POST", "/presence/enrol")):
        assert type(table[route]) is channel.AppPrincipal
    remover = table[("POST", "/presence/remove")]
    assert type(remover) is channel.PresencePrincipal and remover.purpose == presence.REMOVE
    assert remover.app is table[("POST", "/wipe")], "one app principal: one nonce cache for every route"
    without = collector.build_routes(collector.Collector(ch.store, {}), KEY)
    assert not [r for r in without if r.path.startswith("/presence")], "no presence, no routes"


def test_enrol_challenge_and_remove_over_the_channel(ch):
    c = ch.client
    assert c.presence_status().body == {"ok": True, "enrolled": False, "fingerprint": None, "enrolled_at": None,
                                        "tpm_backed": None, "off_reason": None, "alerts": []}
    assert c.presence_enrol({"public_key_spki_der_b64": ALICE.b64, "tpm_backed": None}).state == "ok"
    answer = c.presence_challenge(presence.REMOVE, ALICE.fp)
    assert answer.state == "ok" and answer.body["expires_in_s"] == 120
    nonce = answer.body["nonce"]
    bad = c.presence_remove({"nonce": nonce, "signature": MALLORY.sign_b64(presence.REMOVE,
                                                                           presence.message(nonce, ALICE.fp))})
    assert (bad.state, bad.status) == ("unverified", 401), "the PRESENCE principal: a 401, unsigned"
    good_sig = ALICE.sign_b64(presence.REMOVE, presence.message(nonce, ALICE.fp))
    assert c.presence_remove({"nonce": nonce, "signature": good_sig}).status == 401, "the failed try used the nonce"
    nonce = c.presence_challenge(presence.REMOVE, ALICE.fp).body["nonce"]
    sig = ALICE.sign_b64(presence.REMOVE, presence.message(nonce, ALICE.fp))
    ok = c.presence_remove({"nonce": nonce, "signature": sig})
    assert ok.state == "ok" and ok.body == {"ok": True}
    assert c.presence_remove({"nonce": nonce, "signature": sig}).status == 401, "no replay"
    assert c.presence_status().body["enrolled"] is False
    assert [a["kind"] for a in c.presence_status().body["alerts"]] == ["enrolled", "removed"]


def test_a_removal_proof_needs_the_app_signature_too(ch):
    ch.client.presence_enrol({"public_key_spki_der_b64": ALICE.b64})
    nonce = ch.client.presence_challenge(presence.REMOVE, ALICE.fp).body["nonce"]
    sig = ALICE.sign_b64(presence.REMOVE, presence.message(nonce, ALICE.fp))
    stranger = api.CollectorClient(bytes(32), ch.server.port)
    assert stranger.presence_remove({"nonce": nonce, "signature": sig}).status == 401
    assert ch.collector.presence.current_fingerprint() == ALICE.fp
    assert len(ch.collector.presence.challenges) == 1, "a bad app signature never reaches the challenge"
    assert ch.client.presence_remove({"nonce": nonce, "signature": sig}).state == "ok"


@pytest.mark.parametrize("body", [
    {"nonce": "0" * 32}, {"signature": "x"}, {"nonce": "0" * 31, "signature": "x"}, {},
    {"nonce": "0" * 32, "signature": "AAAA"},
])
def test_a_malformed_removal_is_refused_by_the_principal(ch, body):
    ch.client.presence_enrol({"public_key_spki_der_b64": ALICE.b64})
    assert ch.client.presence_remove(body).status == 401
    assert ch.collector.presence.current_fingerprint() == ALICE.fp


@pytest.mark.parametrize("body", [
    {"purpose": presence.LAUNCH, "bind": ALICE.fp}, {"purpose": "mc-approve-v1", "bind": ALICE.fp},
    {"purpose": presence.REMOVE, "bind": "launch-1"}, {"purpose": presence.REMOVE}, {"purpose": presence.REMOVE,
                                                                                     "bind": ALICE.fp, "x": 1},
])
def test_the_challenge_route_issues_enrol_and_remove_challenges_only(ch, body):
    answer = ch.client._call("POST", "/presence/challenge", body, 5)
    assert (answer.state, answer.status, answer.body) == ("error", 400, {"error": "invalid request"})


@pytest.mark.parametrize("signature", ["AAAA", "!!!!", "A" * 400])
def test_a_removal_with_a_known_nonce_and_a_garbled_signature_burns_it(ch, signature):
    """Second review item 5, in the PRESENCE principal: a garbled signature still uses the nonce up."""
    ch.client.presence_enrol({"public_key_spki_der_b64": ALICE.b64})
    nonce = ch.client.presence_challenge(presence.REMOVE, ALICE.fp).body["nonce"]
    assert ch.client.presence_remove({"nonce": nonce, "signature": signature}).status == 401
    assert len(ch.collector.presence.challenges) == 0, "burnt"
    good = ALICE.sign_b64(presence.REMOVE, presence.message(nonce, ALICE.fp))
    assert ch.client.presence_remove({"nonce": nonce, "signature": good}).status == 401
    assert ch.collector.presence.current_fingerprint() == ALICE.fp


def test_a_removal_with_no_key_left_still_burns_the_nonce(ch):
    ch.client.presence_enrol({"public_key_spki_der_b64": ALICE.b64})
    nonce = ch.client.presence_challenge(presence.REMOVE, ALICE.fp).body["nonce"]
    (ch.collector.presence.key_path).unlink()  # no current fingerprint: no bind for the principal
    good = ALICE.sign_b64(presence.REMOVE, presence.message(nonce, ALICE.fp))
    assert ch.client.presence_remove({"nonce": nonce, "signature": good}).status == 401
    assert len(ch.collector.presence.challenges) == 0


def test_the_enrol_route_maps_every_refusal(ch):
    c = ch.client
    assert c.presence_enrol({"public_key_spki_der_b64": DEMO.b64}).body == {"error": "demo key"}
    assert c.presence_enrol({"public_key_spki_der_b64": "AAAA"}).body == {"error": "invalid key"}
    assert c.presence_enrol({"public_key_spki_der_b64": ALICE.b64, "nonce": "0" * 32}).status == 400
    assert c.presence_enrol({"public_key_spki_der_b64": ALICE.b64, "extra": 1}).status == 400
    assert c.presence_enrol({"public_key_spki_der_b64": ALICE.b64}).state == "ok"
    assert c.presence_enrol({"public_key_spki_der_b64": MALLORY.b64}).body == {"error": "key exists"}
    nonce = c.presence_challenge(presence.ENROL, MALLORY.fp).body["nonce"]
    forged = MALLORY.sign_b64(presence.ENROL, presence.message(nonce, MALLORY.fp))
    answer = c.presence_enrol({"public_key_spki_der_b64": MALLORY.b64, "nonce": nonce, "signature": forged})
    assert (answer.status, answer.body) == (403, {"error": "proof refused"})


# --- through server.py ---------------------------------------------------------------------------------------------------------------
def server_app(tmp_path, collector_client):
    import test_agents_a3b as a3b
    return a3b.app_for(tmp_path, collector=collector_client)[0], a3b.signed


def test_server_py_forwards_the_whole_flow_and_signs_every_answer(tmp_path, ch):
    app, signed = server_app(tmp_path, ch.client)
    with TestClient(app) as client:
        r = signed(client, "GET", "/api/agents/presence")
        assert r.status_code == 200 and r.verified and r.json()["enrolled"] is False and "ok" not in r.json()
        r = signed(client, "POST", "/api/agents/presence/enrol", {"public_key_spki_der_b64": ALICE.b64,
                                                                  "tpm_backed": True})
        assert r.status_code == 200 and r.verified and r.json()["fingerprint"] == ALICE.fp
        r = signed(client, "POST", "/api/agents/presence/enrol", {"public_key_spki_der_b64": MALLORY.b64})
        assert r.status_code == 409 and r.verified and r.json()["detail"]["error"] == "key exists"
        r = signed(client, "POST", "/api/agents/presence/challenge", {"purpose": presence.REMOVE, "bind": ALICE.fp})
        nonce = r.json()["nonce"]
        assert r.status_code == 200 and r.json()["expires_in_s"] == 120
        wrong = MALLORY.sign_b64(presence.REMOVE, presence.message(nonce, ALICE.fp))
        r = signed(client, "POST", "/api/agents/presence/remove", {"nonce": nonce, "signature": wrong})
        assert r.status_code == 403 and r.verified and r.json()["detail"]["error"] == "proof refused"
        nonce = signed(client, "POST", "/api/agents/presence/challenge",
                       {"purpose": presence.REMOVE, "bind": ALICE.fp}).json()["nonce"]
        good = ALICE.sign_b64(presence.REMOVE, presence.message(nonce, ALICE.fp))
        r = signed(client, "POST", "/api/agents/presence/remove", {"nonce": nonce, "signature": good})
        assert r.status_code == 200 and r.verified and r.json() == {"ok": True}
        alerts = signed(client, "GET", "/api/agents/presence").json()["alerts"]
        assert [a["kind"] for a in alerts] == ["enrolled", "removed"]


@pytest.mark.parametrize("path, body", [
    ("/api/agents/presence/challenge", {"purpose": presence.LAUNCH, "bind": ALICE.fp}),
    ("/api/agents/presence/challenge", {"purpose": presence.REMOVE, "bind": "x"}),
    ("/api/agents/presence/enrol", {"public_key_spki_der_b64": ALICE.b64, "tpm_backed": "yes"}),
    ("/api/agents/presence/enrol", {"public_key_spki_der_b64": ALICE.b64, "nonce": "0" * 32}),
    ("/api/agents/presence/enrol", {"key": ALICE.b64}),
    ("/api/agents/presence/remove", {"nonce": "0" * 32}),
    ("/api/agents/presence/remove", {"nonce": "x" * 32, "signature": "AAAA"}),
    ("/api/agents/presence/remove", None),
])
def test_server_py_refuses_bad_shapes_before_the_collector(tmp_path, path, body):
    class Never:
        def presence_status(self):
            raise AssertionError("forwarded")
        presence_challenge = presence_enrol = presence_remove = presence_status

    app, signed = server_app(tmp_path, Never())
    with TestClient(app) as client:
        r = signed(client, "POST", path, body)
        assert r.status_code == 400 and r.verified


def test_server_py_treats_an_unverified_or_odd_collector_answer_as_no_answer(tmp_path):
    class Odd:
        def __init__(self, answer):
            self.answer = answer

        def presence_status(self):
            return self.answer

    cases = [
        (api.CollectorAnswer("down"), 503, "collector down"),
        (api.CollectorAnswer("unverified", status=200), 502, "collector unverified"),
        # an unsigned 401 is "proof refused" on the removal route only; here it is no answer
        (api.CollectorAnswer("unverified", status=401), 502, "collector unverified"),
        (api.CollectorAnswer("ok", {"ok": True, "enrolled": True, "fingerprint": "X" * 64, "enrolled_at": None,
                                    "tpm_backed": None, "off_reason": None, "alerts": []}, 200), 502,
         "collector unverified"),
        (api.CollectorAnswer("ok", {"ok": True, "enrolled": False, "fingerprint": None, "enrolled_at": None,
                                    "tpm_backed": None, "off_reason": "hacked", "alerts": []}, 200), 502,
         "collector unverified"),
        (api.CollectorAnswer("error", {"error": "something new"}, 418), 502, "collector refused"),
    ]
    for answer, status, word in cases:
        app, signed = server_app(tmp_path, Odd(answer))
        with TestClient(app) as client:
            r = signed(client, "GET", "/api/agents/presence")
            assert (r.status_code, r.json()["detail"]["error"]) == (status, word) and r.verified


def test_the_served_status_rejects_every_field_off_its_shape():
    good = {"enrolled": True, "fingerprint": ALICE.fp, "enrolled_at": "2026-11-18T12:00:00.000Z", "tpm_backed": True,
            "off_reason": None, "alerts": [{"alert_id": "00000000-0000-4000-8000-000000000001", "kind": "enrolled",
                                            "raised_at": "2026-11-18T12:00:00.000Z"}]}
    assert presence.served_status({"ok": True, **good}) == good
    for field, value in [("enrolled", 1), ("fingerprint", ALICE.fp.upper()), ("enrolled_at", "today"),
                         ("tpm_backed", "yes"), ("off_reason", "nope"), ("alerts", [{"kind": "enrolled"}]),
                         ("alerts", [good["alerts"][0]] * (presence.MAX_ALERTS + 1)), ("fingerprint", None)]:
        assert presence.served_status({**good, field: value}) is None, field
    assert presence.served_status({}) is None and presence.served_status(None) is None


# --- 8. the collector wires it in, and the demo stand-in uses the same rules ------------------------------------------------
def test_the_collector_checks_the_key_at_start_before_serving(tmp_path, monkeypatch):
    local = tmp_path / "home" / "localappdata"
    folder = local / "MissionControl" / "agents"
    local.mkdir(parents=True)
    collector.ensure_private_dir(local / "MissionControl")
    collector.ensure_private_dir(folder, name="store folder")
    make(folder).enrol(ALICE.b64)
    swap_key_file(folder, MALLORY)
    started = []
    real_start = presence.Presence.check

    def spy(self):
        started.append(self.folder)
        return real_start(self)

    monkeypatch.setattr(presence.Presence, "start", spy)
    env = {"LOCALAPPDATA": str(local), "USERPROFILE": str(tmp_path / "home" / "userprofile")}
    # a store path of its own: the default one would share the real collector's mutex name (and be refused)
    code = collector.main(["--once", "--no-channel", "--store", str(folder / "test-events.sqlite3"),
                           "--secret-dir", str(tmp_path / "mc"), "--claude-dir", str(tmp_path / "claude"),
                           "--claude-data-dir", str(tmp_path / "data")], env)
    assert code == 0 and started == [folder]
    assert make(folder).status()["off_reason"] == "changed"
    assert [a["kind"] for a in make(folder).status()["alerts"]] == ["enrolled", "changed"]


def test_the_demo_stand_in_answers_with_the_real_rules_in_demo_mode(tmp_path):
    from tools import demo_agents as da
    c = da.DemoCollector(tmp_path / "agents-demo.sqlite3")
    assert c.presence_status().body["enrolled"] is False
    assert c.presence_enrol({"public_key_spki_der_b64": DEMO.b64}).state == "ok"
    nonce = c.presence_challenge(presence.REMOVE, DEMO.fp).body["nonce"]
    assert c.presence_remove({"nonce": nonce, "signature": ALICE.sign_b64(presence.REMOVE,
                                                                          presence.message(nonce, DEMO.fp))}).status == 401
    nonce = c.presence_challenge(presence.REMOVE, DEMO.fp).body["nonce"]
    assert c.presence_remove({"nonce": nonce, "signature": DEMO.sign_b64(presence.REMOVE,
                                                                         presence.message(nonce, DEMO.fp))}).state == "ok"
    c.presence_reset()
    assert c.presence_status().body["alerts"] == []
    c.stopped = True
    assert c.presence_status().state == "down"


def test_the_frontend_demo_key_is_the_one_the_collector_knows():
    """frontend/src/security/demoPresenceKey.ts holds the demo signer's key (public on purpose): the same numbers."""
    text = (Path(__file__).resolve().parent.parent / "frontend" / "src" / "security" / "demoPresenceKey.ts").read_text(
        encoding="utf-8")
    text = re.sub(r'"\s*\+\s*"', "", text)  # the long strings are split over lines
    assert VECTORS["demo"]["spki_der_b64"] in text and VECTORS["demo"]["jwk"]["n"] in text
    assert VECTORS["demo"]["jwk"]["d"] in text and VECTORS["demo"]["fingerprint"] in text
    rust = (Path(__file__).resolve().parent.parent / "frontend" / "src-tauri" / "src" / "presence.rs").read_text(
        encoding="utf-8")
    rust = re.sub(r'concat!\(((?:"[^"]*",?\s*)+)\)', lambda m: '"' + "".join(re.findall(r'"([^"]*)"', m.group(1))) + '"',
                  rust)  # the long constants are written in concat! pieces (the public copy's scan)
    assert f'DEMO_FINGERPRINT: &str = "{presence.DEMO_FINGERPRINT}"' in rust
