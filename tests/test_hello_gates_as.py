"""Stage 5.2 AS: Windows Hello on the wipe, turning start-at-logon off, and desk pairing (docs/briefs/s5-2-as-hello-gates.md).

The gate (core/agents/hello_gate.py) over B1's REAL presence verifier on temp folders, then the collector's real channel
routes (a real store and desk state, the test thread as the writer), then the whole hop through server.py, then the
autostart switch through server.py and the demo stand-in's gate over an in-memory Task Scheduler. Synthetic keys only
(tests/presence_vectors.json); never the app secret, the desk key or a real store.
"""

from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import agents_a5_fixtures as a5
import pytest
import test_agents_api as tapi
import test_agents_autostart as tauto
from as_hello import ALICE, DEMO, MALLORY, answer, demo_hello
from fastapi.testclient import TestClient

from core.agents import agents_settings as st
from core.agents import api, desk, hello_gate as hg, presence
from core.agents.store import CARRY_REFUSED, Store
from core.agents.salt import Salt
from tools import demo_agents as da

ROOT = Path(__file__).resolve().parents[1]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def enrolled(folder: Path, key=ALICE, mono=None) -> presence.Presence:
    folder.mkdir(parents=True, exist_ok=True)
    p = presence.Presence(folder, mono=mono or Clock())
    p.start()
    assert p.enrol(key.b64)[0] == 200
    return p


@pytest.fixture(autouse=True)
def temp_homes(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home" / name.lower()))


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def gate(tmp_path, clock):
    return hg.HelloGate(enrolled(tmp_path / "presence", mono=clock), mono=clock)


def prepared(gate, action):
    status, body = gate.prepare({"action": action})
    assert status == 200, body
    return body


# --- 1. the gate ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("action", hg.ACTIONS)
def test_prepare_issues_a_challenge_bound_to_a_fresh_id_with_the_action_s_fixed_summary(gate, action):
    body = prepared(gate, action)
    assert set(body) == {"ok", "id", "nonce", "summary", "expires_in_s", "presence"}
    assert hg.UUID_RX.fullmatch(body["id"]) and hg.NONCE_RX.fullmatch(body["nonce"])
    assert body["summary"] == hg.SUMMARIES[action] and body["expires_in_s"] == 120 and body["presence"] is True
    assert prepared(gate, action)["id"] != body["id"]  # every prepare is its own approval


@pytest.mark.parametrize("body", [None, {}, {"action": "wipe", "x": 1}, {"action": "enable"}, {"action": "Wipe"},
                                  {"action": ["wipe"]}, [], "wipe"])
def test_prepare_refuses_anything_but_one_known_action(gate, body):
    assert gate.prepare(body) == (400, {"error": "invalid request"})


def test_without_an_enrolled_key_or_with_presence_off_nothing_is_prepared_or_passed(tmp_path):
    folder = tmp_path / "bare"
    folder.mkdir()
    bare = presence.Presence(folder)
    bare.start()
    for g in (hg.HelloGate(bare), hg.HelloGate(None)):
        assert g.prepare({"action": "wipe"}) == (503, {"error": "presence unavailable"})
        assert g.refusal("wipe", None) == (503, {"error": "presence unavailable"})
    assert hg.refusal_of(None, "wipe", None) == (503, {"error": "presence unavailable"})


def test_a_valid_answer_passes_once_and_its_replay_is_refused(gate):
    body = prepared(gate, "wipe")
    proof = answer(body)
    assert gate.refusal("wipe", proof) is None
    assert gate.refusal("wipe", proof) == (409, {"error": "unknown change"})  # single use
    assert gate.presence.challenges.consume(hg.PURPOSE, body["id"], body["nonce"]) is False  # the challenge is spent


def test_no_answer_at_all_is_hello_required_and_spends_nothing(gate):
    body = prepared(gate, "desk_pair")
    assert gate.refusal("desk_pair", None) == (403, {"error": "hello required"})
    assert gate.refusal("desk_pair", answer(body)) is None  # the prepared approval was untouched


@pytest.mark.parametrize("make", [
    lambda b: answer(b, MALLORY),  # another key (not the enrolled one)
    lambda b: answer(b, ALICE, purpose=presence.LAUNCH),  # the right key, another purpose
    lambda b: answer(b, ALICE, summary=hg.SUMMARIES["wipe"]),  # a signature over another summary
    lambda b: {**answer(b), "signature": answer(b)["signature"][:-8] + "AAAAAAA="},  # one block changed
    lambda b: {**answer(b), "signature": "not base64!"},
])
def test_a_wrong_signature_is_refused_and_spends_the_approval(gate, make):
    body = prepared(gate, "desk_unpair")
    assert gate.refusal("desk_unpair", make(body)) == (403, {"error": "proof refused"})
    assert gate.refusal("desk_unpair", answer(body)) == (409, {"error": "unknown change"})  # no second try


@pytest.mark.parametrize("signed_for,used_for", [("wipe", "wipe_salt"), ("wipe_salt", "wipe"),
                                                 ("desk_pair", "desk_unpair"), ("desk_unpair", "desk_pair"),
                                                 ("autostart_off", "wipe"), ("wipe", "autostart_off")])
def test_an_answer_for_one_move_never_does_another(gate, signed_for, used_for):
    body = prepared(gate, signed_for)
    assert gate.refusal(used_for, answer(body)) == (403, {"error": "proof refused"})
    assert gate.refusal(signed_for, answer(body)) == (409, {"error": "unknown change"})  # and it is spent


def test_an_expired_approval_is_refused(gate, clock):
    body = prepared(gate, "wipe")
    clock.t += hg.TTL_S + 1
    assert gate.refusal("wipe", answer(body)) == (409, {"error": "expired"})


def test_a_nonce_other_than_the_issued_one_is_refused(gate):
    body = prepared(gate, "wipe")
    other = {**body, "nonce": "f" * 32 if body["nonce"] != "f" * 32 else "e" * 32}
    assert gate.refusal("wipe", answer(other)) == (403, {"error": "proof refused"})
    assert gate.refusal("wipe", answer(body)) == (409, {"error": "unknown change"})


@pytest.mark.parametrize("proof", [{}, "x", ["a"], {"id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "a" * 32},
                                   {"id": "not-a-uuid", "nonce": "a" * 32, "signature": "QQ=="},
                                   {"id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "A" * 32, "signature": "QQ=="},
                                   {"id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "a" * 32, "signature": ""},
                                   {"id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "a" * 32,
                                    "signature": "Q" * 401},
                                   {"id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "a" * 32, "signature": "QQ==",
                                    "x": 1}])
def test_a_malformed_answer_is_an_invalid_request(gate, proof):
    assert gate.refusal("wipe", proof) == (400, {"error": "invalid request"})


def test_presence_turned_off_between_prepare_and_answer_refuses(gate, tmp_path):
    body = prepared(gate, "wipe")
    (tmp_path / "presence" / presence.KEY_FILE).write_text("{}", encoding="utf-8")  # a swapped key file: presence off
    assert gate.refusal("wipe", answer(body)) == (503, {"error": "presence unavailable"})
    assert gate.prepare({"action": "wipe"}) == (503, {"error": "presence unavailable"})


def test_at_most_eight_approvals_wait_and_expired_ones_make_room(gate, clock):
    for _ in range(hg.MAX_PENDING):
        prepared(gate, "wipe")
    assert gate.prepare({"action": "wipe"}) == (503, {"error": "too many pending"})
    clock.t += hg.TTL_S + 1
    prepared(gate, "wipe")


def test_a_verifier_that_raises_is_a_refusal_never_a_pass(gate, monkeypatch):
    body = prepared(gate, "wipe")

    def boom(*_a, **_k):
        raise RuntimeError("verifier")

    monkeypatch.setattr(gate.presence, "proof", boom)
    assert gate.refusal("wipe", answer(body)) == (403, {"error": "proof refused"})
    monkeypatch.setattr(gate.presence, "issue", boom)
    assert gate.prepare({"action": "wipe"}) == (503, {"error": "too many pending"})


def test_a_challenge_issued_elsewhere_for_the_same_purpose_cannot_pass_the_gate(gate):
    """A launch-settings change (B8a) shares the purpose: its challenge is bound to its own change id, which this gate
    never prepared, so even a valid signature over it is refused here."""
    change_id = "00000000-0000-4000-8000-000000000123"
    nonce = gate.presence.issue(presence.SETTINGS, change_id)
    forged = answer({"id": change_id, "nonce": nonce, "summary": hg.SUMMARIES["wipe"]})
    assert gate.refusal("wipe", forged) == (409, {"error": "unknown change"})


def test_the_summaries_can_never_hash_like_a_stored_launch_approval():
    """The launcher re-verifies stored mc-settings-v1 proofs over sha256(approval JSON); these sentences are never JSON."""
    for text in hg.SUMMARIES.values():
        assert not text.lstrip().startswith(("{", "[")) and re.fullmatch(r"[ -~]{1,200}", text)


def test_check_is_only_for_the_switch_server_py_runs(gate):
    body = prepared(gate, "autostart_off")
    assert gate.check({"action": "wipe", "hello": answer(body)}) == (400, {"error": "invalid request"})
    assert gate.check({"action": "autostart_off"}) == (400, {"error": "invalid request"})
    assert gate.check({"action": "autostart_off", "hello": answer(body)}) == (200, {"ok": True,
                                                                                   "action": "autostart_off"})
    assert gate.check({"action": "autostart_off", "hello": answer(body)}) == (409, {"error": "unknown change"})


@pytest.mark.parametrize("body,action", [({}, "wipe"), ({"include_salt": False}, "wipe"), ({"include_salt": True}, "wipe_salt"),
                                         ({"include_salt": "yes"}, "wipe"), (None, "wipe")])
def test_every_wipe_is_gated_and_the_salt_reset_is_its_own_move(body, action):
    assert hg.wipe_action(body) == action


@pytest.mark.parametrize("body,action", [({"desk": "pair"}, "desk_pair"), ({"desk": "unpair", "hello": {}}, "desk_unpair"),
                                         ({"desk": "approve"}, None), ({"desk": "pair", "x": 1}, None),
                                         ({"titles": False}, None), ({"snooze": "r", "minutes": 15}, None),
                                         ({"desk_reply": "view", "id": "x"}, None), ({"desk": True}, None), (None, None)])
def test_only_desk_pairing_is_gated_among_the_settings_changes(body, action):
    assert hg.pairing_action(body) == action


def test_the_app_holds_the_same_summaries_and_purpose():
    source = (ROOT / "frontend" / "src" / "security" / "helloGate.ts").read_text(encoding="utf-8")
    for action, text in hg.SUMMARIES.items():
        # the formatter may wrap a long entry after its key: any whitespace between key and text
        assert re.search(rf'\b{re.escape(action)}:\s*"{re.escape(text)}"', source), action
    assert f'HELLO_GATE_PURPOSE: PresencePurpose = "{hg.PURPOSE}"' in source
    assert hg.PURPOSE == presence.SETTINGS


def test_served_prepare_checks_every_field_again():
    good = {"ok": True, "id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "a" * 32,
            "summary": hg.SUMMARIES["wipe"], "expires_in_s": 120, "presence": True}
    assert hg.served_prepare(good, "wipe") == {**good, "action": "wipe"}
    for bad in ({**good, "summary": hg.SUMMARIES["wipe_salt"]}, {**good, "id": "x"}, {**good, "nonce": "z" * 32},
                {**good, "expires_in_s": True}, {**good, "expires_in_s": 0}, {**good, "presence": False}, None):
        assert hg.served_prepare(bad, "wipe") is None


def test_nothing_is_logged_by_the_gate(gate, caplog):
    caplog.set_level("DEBUG")
    body = prepared(gate, "wipe")
    gate.refusal("wipe", answer(body, MALLORY))
    for secret in (body["id"], body["nonce"], body["summary"]):
        assert secret not in caplog.text


# --- 2. the collector's channel routes (the real router; the test thread is the writer) -------------------------------------
class Host:
    """a5's Harness (a real store, Collector and ChannelServer with the collector's app routes) plus a real presence,
    gate and desk state, all in temp folders."""

    def __init__(self, tmp: Path, clock: Clock):
        self.h = a5.Harness(tmp)
        self.store = self.h.store
        self.store.append(da.demo_events(datetime.now(timezone.utc)))
        c = self.h.collector
        c.presence = enrolled(tmp / "presence", mono=clock)
        c.hello_gate = hg.HelloGate(c.presence, mono=clock)
        (tmp / "agents").mkdir(exist_ok=True)
        c.desk = desk.DeskState(self.h.secret_dir, tmp / "agents" / st.SETTINGS_FILE)
        self.collector = c
        self.client = api.CollectorClient(a5.APP_KEY, self.h.port)
        self.key_file = self.h.secret_dir / desk.KEY_FILE

    def call(self, fn, *args):
        """Run one client call on its own thread while this (writer) thread runs the queued commands."""
        out = {}
        worker = threading.Thread(target=lambda: out.setdefault("answer", fn(*args)))
        worker.start()
        deadline = time.monotonic() + 15
        while worker.is_alive() and time.monotonic() < deadline:
            self.collector._run_commands()
            time.sleep(0.01)
        worker.join(5)
        return out["answer"]

    def hello(self, action):
        prep = self.client.hello_prepare(action)
        assert prep.state == "ok", prep
        return answer(prep.body)

    def close(self):
        self.h.close()


@pytest.fixture
def host(tmp_path, clock):
    h = Host(tmp_path, clock)
    try:
        yield h
    finally:
        h.close()


def test_a_wipe_without_a_valid_hello_answer_changes_nothing_and_with_one_it_wipes(host, monkeypatch):
    before = host.store.count()
    assert before > 0
    queued = []
    real_submit = host.collector.submit
    monkeypatch.setattr(host.collector, "submit", lambda name, **a: (queued.append(name), real_submit(name, **a))[1])
    refused = host.call(host.client.wipe, False)
    assert (refused.state, refused.status, refused.body) == ("error", 403, {"error": "hello required"})
    wrong = answer(host.client.hello_prepare("wipe").body, MALLORY)
    assert host.call(host.client.wipe, False, wrong).body == {"error": "proof refused"}
    salted = host.hello("wipe_salt")  # an answer for the salt reset never does a plain wipe
    assert host.call(host.client.wipe, False, salted).body == {"error": "proof refused"}
    assert queued == [] and host.store.count() == before  # nothing was even queued
    good = host.hello("wipe")
    done = host.call(host.client.wipe, False, good)
    assert done.state == "ok" and done.body == {"ok": True, "events_before": before}
    assert queued == ["wipe"] and host.store.count() == 0
    assert host.call(host.client.wipe, False, good).body == {"error": "unknown change"}  # a replay


def test_the_salt_reset_wipe_needs_its_own_answer(host):
    before = host.store.count()
    plain = host.hello("wipe")
    assert host.call(host.client.wipe, True, plain).body == {"error": "proof refused"}
    assert host.store.count() == before
    assert host.call(host.client.wipe, True, host.hello("wipe_salt")).state == "ok"
    assert host.store.count() == 0


def test_pairing_and_unpairing_need_hello_and_a_refusal_leaves_the_desk_as_it_was(host):
    settings = host.client.settings
    assert host.call(settings, {"desk": "pair"}).body == {"error": "hello required"}
    assert not host.key_file.exists() and not host.collector.desk.paired()
    unpair_answer = host.hello("desk_unpair")
    assert host.call(settings, {"desk": "pair", "hello": unpair_answer}).body == {"error": "proof refused"}
    assert not host.key_file.exists()
    paired = host.call(settings, {"desk": "pair", "hello": host.hello("desk_pair")})
    assert paired.state == "ok" and paired.body == {"ok": True, "paired": True} and host.key_file.is_file()
    key_before = host.key_file.read_bytes()
    assert host.call(settings, {"desk": "unpair"}).body == {"error": "hello required"}
    stale = host.hello("desk_unpair")
    stale_body = {**stale, "signature": answer({**stale, "summary": hg.SUMMARIES["desk_unpair"]}, MALLORY)["signature"]}
    assert host.call(settings, {"desk": "unpair", "hello": stale_body}).body == {"error": "proof refused"}
    assert host.collector.desk.paired() and host.key_file.read_bytes() == key_before  # still paired, same key
    assert host.call(settings, {"desk": "unpair", "hello": host.hello("desk_unpair")}).body == {"ok": True,
                                                                                              "paired": False}
    assert not host.key_file.exists()


def test_the_other_settings_changes_stay_app_key_only(host):
    """Accepted (docs/v5-stage5-2-plan.md AS): labels, hides, quiet and the titles switch need no Hello."""
    host.collector.settings_path = host.h.tmp / "agents" / st.SETTINGS_FILE
    for change in ({"side_sessions": False}, {"titles": False}):
        assert host.call(host.client.settings, change).state == "ok", change


def test_the_switch_check_route_answers_server_py_once(host):
    check = host.client.hello_check
    assert check("autostart_off", {"id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "a" * 32,
                                   "signature": "QQ=="}).body == {"error": "unknown change"}
    good = host.hello("autostart_off")
    assert check("autostart_off", good).body == {"ok": True, "action": "autostart_off"}
    assert check("autostart_off", good).body == {"error": "unknown change"}
    assert check("wipe", host.hello("wipe")).body == {"error": "invalid request"}


def test_the_gate_routes_need_the_app_signature(host):
    stranger = api.CollectorClient(bytes(32), host.h.port)
    assert stranger.hello_prepare("wipe").status == 401
    assert len(host.collector.hello_gate._pending) == 0


def test_a_collector_without_a_gate_refuses_every_gated_move(host):
    host.collector.hello_gate = None
    assert host.client.hello_prepare("wipe").body == {"error": "presence unavailable"}
    assert host.call(host.client.wipe, False, host_proof()).body == {"error": "presence unavailable"}
    assert host.call(host.client.settings, {"desk": "pair"}).body == {"error": "presence unavailable"}
    assert host.store.count() > 0 and not host.collector.desk.paired()


def host_proof():
    return {"id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "a" * 32, "signature": "QQ=="}


def test_the_real_collector_builds_its_gate_over_its_presence():
    source = (ROOT / "core" / "agents" / "collector.py").read_text(encoding="utf-8")
    assert "collector.hello_gate = hello_gate.HelloGate(collector.presence)" in source


# --- 3. the whole hop through server.py ------------------------------------------------------------------------------------
@pytest.fixture
def served(host, tmp_path):
    store_path = tmp_path / "srv" / "events.sqlite3"
    store_path.parent.mkdir()
    tapi.make_store(store_path).close()
    with TestClient(tapi.agents_app(store_path, key=a5.APP_KEY, collector=host.client)) as client:
        yield client


def srv(client, path, body):
    return tapi.signed(client, "POST", path, body, key=a5.APP_KEY)


def threaded(host, fn):
    out = {}
    worker = threading.Thread(target=lambda: out.setdefault("r", fn()))
    worker.start()
    deadline = time.monotonic() + 15
    while worker.is_alive() and time.monotonic() < deadline:
        host.collector._run_commands()
        time.sleep(0.01)
    worker.join(5)
    return out["r"]


def test_the_app_prepares_signs_and_wipes_through_server_py(host, served):
    before = host.store.count()
    missing = threaded(host, lambda: srv(served, "/api/agents/wipe", {"include_salt": False}))
    assert missing.status_code == 403 and missing.verified
    assert missing.json()["detail"] == {"message": "This change needs Windows Hello.", "error": "hello required"}
    prep = srv(served, "/api/agents/settings", {"hello_prepare": "wipe"})
    assert prep.status_code == 200 and prep.verified
    body = prep.json()
    assert body["action"] == "wipe" and body["summary"] == hg.SUMMARIES["wipe"]
    bad = threaded(host, lambda: srv(served, "/api/agents/wipe", {"hello": answer(body, MALLORY)}))
    assert bad.status_code == 403 and bad.json()["detail"]["error"] == "proof refused"
    assert host.store.count() == before
    body = srv(served, "/api/agents/settings", {"hello_prepare": "wipe"}).json()
    ok = threaded(host, lambda: srv(served, "/api/agents/wipe", {"hello": answer(body)}))
    assert ok.status_code == 200 and ok.json()["ok"] is True and host.store.count() == 0
    replay = threaded(host, lambda: srv(served, "/api/agents/wipe", {"hello": answer(body)}))
    assert replay.status_code == 409 and replay.json()["detail"]["error"] == "unknown change"


def test_the_app_pairs_the_desk_through_server_py_only_with_hello(host, served):
    missing = threaded(host, lambda: srv(served, "/api/agents/settings", {"desk": "pair"}))
    assert missing.status_code == 403 and missing.json()["detail"]["error"] == "hello required"
    malformed = threaded(host, lambda: srv(served, "/api/agents/settings", {"desk": "pair", "hello": {"id": "x"}}))
    assert malformed.status_code == 400
    assert not host.collector.desk.paired()
    body = srv(served, "/api/agents/settings", {"hello_prepare": "desk_pair"}).json()
    ok = threaded(host, lambda: srv(served, "/api/agents/settings", {"desk": "pair", "hello": answer(body)}))
    assert ok.status_code == 200 and host.collector.desk.paired()


@pytest.mark.parametrize("body", [{"hello_prepare": "enable"}, {"hello_prepare": "wipe", "x": 1},
                                  {"hello_prepare": None}])
def test_server_py_refuses_an_unknown_prepare(served, body):
    assert srv(served, "/api/agents/settings", body).status_code == 400


def test_a_squatter_s_prepare_answer_is_no_answer(tmp_path):
    squatter = tapi.Squatter()
    try:
        store_path = tmp_path / "s" / "events.sqlite3"
        store_path.parent.mkdir()
        tapi.make_store(store_path).close()
        client = api.CollectorClient(a5.APP_KEY, port=squatter.port)
        with TestClient(tapi.agents_app(store_path, key=a5.APP_KEY, collector=client)) as c:
            response = srv(c, "/api/agents/settings", {"hello_prepare": "wipe"})
            assert response.status_code == 502 and response.json()["detail"]["error"] == "collector unverified"
    finally:
        squatter.close()


# --- 4. the autostart switch: off needs Hello, on stays app-key only (server.py + the demo's gate) ---------------------------
@pytest.fixture
def demo_switch(tmp_path):
    app, switch, collector = tauto._demo_app_with_switch(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield client, switch, collector


def auto(client, body):
    return tauto._demo_signed(client, "POST", body)


def test_turning_autostart_on_needs_no_hello_but_off_does(demo_switch):
    client, switch, collector = demo_switch
    for action in ("repair", "enable"):
        assert auto(client, {"action": action}).status_code == 200, action  # the on direction: app key only
    assert switch.status().registered is True
    refused = auto(client, {"action": "disable"})
    assert refused.status_code == 403 and refused.json()["detail"]["error"] == "hello required"  # (refused in server.py)
    demo_hello(collector, "wipe")  # (enrols the demo key)
    assert auto(client, {"action": "disable"}).json()["detail"]["error"] == "hello required"
    wrong = answer(collector.hello_gate().prepare({"action": "autostart_off"})[1], MALLORY)
    assert auto(client, {"action": "disable", "hello": wrong}).json()["detail"]["error"] == "proof refused"
    for_wipe = answer(collector.hello_gate().prepare({"action": "wipe"})[1], DEMO)
    assert auto(client, {"action": "disable", "hello": for_wipe}).json()["detail"]["error"] == "proof refused"
    assert switch.status().registered is True and not collector.stopped  # still on, the collector still running
    good = demo_hello(collector, "autostart_off")
    off = auto(client, {"action": "disable", "hello": good})
    assert off.status_code == 200 and off.json()["note"] == "stopped"
    assert switch.status().registered is False and collector.stopped


def test_a_replayed_answer_does_not_turn_it_off_twice(demo_switch):
    client, switch, collector = demo_switch
    good = demo_hello(collector, "autostart_off")
    auto(client, {"action": "enable"})
    assert auto(client, {"action": "disable", "hello": good}).status_code == 200
    collector.stopped = False
    auto(client, {"action": "enable"})
    again = auto(client, {"action": "disable", "hello": good})
    assert again.status_code == 409 and again.json()["detail"]["error"] == "unknown change"
    assert switch.status().registered is True


def test_with_the_collector_down_nothing_is_turned_off(demo_switch):
    client, switch, collector = demo_switch
    good = demo_hello(collector, "autostart_off")
    auto(client, {"action": "enable"})
    collector.stopped = True
    down = auto(client, {"action": "disable", "hello": good})
    assert down.status_code == 503 and down.json()["detail"]["error"] == "collector down"
    assert switch.status().registered is True


@pytest.mark.parametrize("action", ["enable", "repair", "start"])
def test_a_hello_field_on_any_other_action_is_refused(demo_switch, action):
    client, switch, _ = demo_switch
    response = auto(client, {"action": action, "hello": host_proof()})
    assert response.status_code == 400 and switch.runner.calls == []


def test_the_demo_wipe_and_pairing_use_the_same_gate(tmp_path):
    demo = da.DemoCollector(da.populate_demo_store(tmp_path / "agents-demo.sqlite3"))
    store = Store(demo.path, Salt.fixed())
    try:
        before = store.count()
    finally:
        store.close()
    assert demo.wipe(False).body == {"error": "presence unavailable"}
    demo_hello(demo, "wipe")
    assert demo.wipe(False).body == {"error": "hello required"}
    assert demo.wipe(True, demo_hello(demo, "wipe")).body == {"error": "proof refused"}
    assert demo.wipes == 0
    store = Store(demo.path, Salt.fixed())
    try:
        assert store.count() == before
    finally:
        store.close()
    assert demo.settings({"desk": "pair"}).body == {"error": "hello required"} and not demo.desk.paired()
    assert demo.settings({"desk": "pair", "hello": demo_hello(demo, "desk_pair")}).body == {"ok": True, "paired": True}


@pytest.fixture
def store_path_fake(tmp_path):
    path = tmp_path / "f" / "events.sqlite3"
    path.parent.mkdir()
    tapi.make_store(path).close()
    fake = tapi.FakeCollector()
    try:
        yield path, fake
    finally:
        fake.close()


def test_server_py_refuses_a_gated_request_with_no_answer_before_reaching_the_collector(store_path_fake):
    store_path, fake = store_path_fake
    client = api.CollectorClient(tapi.KEY, port=fake.port)
    with TestClient(tapi.agents_app(store_path, collector=client)) as c:
        for path, body in (("/api/agents/wipe", {}), ("/api/agents/wipe", {"include_salt": True}),
                           ("/api/agents/settings", {"desk": "pair"}), ("/api/agents/settings", {"desk": "unpair"})):
            response = tapi.signed(c, "POST", path, body)
            assert response.status_code == 403 and response.json()["detail"]["error"] == "hello required", path
    assert [call for call in fake.calls if call[0] == "wipe"] == []  # no gated move reached the collector


def test_an_ok_from_the_check_that_does_not_name_the_switch_turns_nothing_off(demo_switch, monkeypatch):
    client, switch, collector = demo_switch
    auto(client, {"action": "enable"})
    monkeypatch.setattr(collector, "hello_check", lambda action, hello: api.CollectorAnswer("ok", {"ok": True}, 200))
    response = auto(client, {"action": "disable", "hello": host_proof()})
    assert response.status_code == 502 and response.json()["detail"]["error"] == "collector unverified"
    assert switch.status().registered is True and not collector.stopped


# --- review AS #5: the collector gates ANY settings body that names "desk", whatever the desk code's own shape check ---
@pytest.mark.parametrize("body", [{"desk": "pair", "x": 1}, {"desk": "pair "}, {"desk": 1}, {"desk": None},
                                  {"desk": ["pair"]}, {"desk": "pair", "label": "x"}])
def test_every_settings_body_that_names_the_desk_is_gated_and_never_pairs_without_hello(host, body):
    answer_ = host.call(host.client.settings, body)
    assert (answer_.state, answer_.status, answer_.body) == ("error", 403, {"error": "hello required"}), body
    assert not host.collector.desk.paired() and not host.key_file.exists()


def test_an_odd_desk_body_with_a_valid_pairing_answer_still_pairs_nothing(host):
    odd = host.call(host.client.settings, {"desk": "pair", "x": 1, "hello": host.hello("desk_pair")})
    assert odd.state == "error" and not host.collector.desk.paired() and not host.key_file.exists()


@pytest.mark.parametrize("body, action", [({"desk": "pair"}, "desk_pair"), ({"desk": "unpair"}, "desk_unpair"),
                                          ({"desk": "unpair", "x": 1}, "desk_unpair"), ({"desk": 3}, "desk_pair"),
                                          ({"titles": False}, None), ({"desk_reply": "view"}, None), ([], None)])
def test_the_collector_s_desk_gate_names_every_desk_body(body, action):
    assert hg.desk_gate_action(body) == action


# --- planted-bug follow-ups (as: survivors in the first run) ----------------------------------------------------------
def test_a_refused_answer_spends_its_challenge_at_presence_too(gate):
    import base64

    def direct(body, summary):
        message = hg.signed_message(body["id"], body["nonce"], summary)
        signature = base64.b64decode(ALICE.sign_b64(hg.PURPOSE, message))
        return gate.presence.proof(hg.PURPOSE, body["id"], body["nonce"], signature, message)

    control = prepared(gate, "wipe")
    assert direct(control, hg.SUMMARIES["wipe"]) is True  # a live challenge verifies
    for used_for, other in (("desk_pair", None), ("wipe", "nonce")):
        body = prepared(gate, "wipe")
        sent = body if other is None else {**body, "nonce": "f" * 32 if body["nonce"] != "f" * 32 else "e" * 32}
        assert gate.refusal(used_for, answer(sent))[1] == {"error": "proof refused"}
        assert direct(body, hg.SUMMARIES["wipe"]) is not True  # spent: nothing can use it later


def test_server_py_names_the_collector_s_pairing_refusal(host, served):
    body = srv(served, "/api/agents/settings", {"hello_prepare": "desk_pair"}).json()
    bad = threaded(host, lambda: srv(served, "/api/agents/settings", {"desk": "pair", "hello": answer(body, MALLORY)}))
    assert bad.status_code == 403 and bad.verified
    assert bad.json()["detail"] == {"message": "The Windows Hello proof was not accepted.", "error": "proof refused"}
    assert not host.collector.desk.paired()


def test_server_py_passes_on_a_refused_salt_carry_and_nothing_is_wiped(host, served):
    # 5.2 DF-A: the collector's verified 409 "carry failed" reaches the page as its own sentence, not as 502 unverified
    class FailingCarry:
        def carry_salt(self, *_args, **_kwargs):
            raise OSError("the carry could not be written")

    host.collector.launcher = FailingCarry()
    before = host.store.count()
    body = srv(served, "/api/agents/settings", {"hello_prepare": "wipe_salt"}).json()
    refused = threaded(host, lambda: srv(served, "/api/agents/wipe", {"include_salt": True, "hello": answer(body)}))
    assert refused.status_code == 409 and refused.verified
    assert refused.json()["detail"] == {"message": CARRY_REFUSED, "error": "carry failed"}
    assert host.store.count() == before


def test_the_demo_gate_follows_a_presence_reset(tmp_path):
    demo = da.DemoCollector(da.populate_demo_store(tmp_path / "agents-demo.sqlite3"))
    good = demo_hello(demo, "wipe")
    demo.presence_reset()  # the e2e clean-up: no key enrolled any more
    assert demo.hello_prepare("wipe").body == {"error": "presence unavailable"}
    assert demo.wipe(False, good).body == {"error": "unknown change"}
    assert demo.wipes == 0
