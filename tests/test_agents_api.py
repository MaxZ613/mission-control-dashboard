"""Stage 3 A3: the agents API on server.py. Auth (the app principal on the Tauri hop), signed answers, the stream ticket,
store-absent, the collector client (signed both ways), no content in any answer, privacy masking, and the demo key rule.

Synthetic data only: stores are made in tmp_path from tools/demo_agents.py's builders; the app secret is a test key or a
file under a temp LOCALAPPDATA. No real store, secret or collector is touched.
"""

import json
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient
from helpers import make_app, wait_until

import server
from core.agents import api, channel, winsec
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

KEY = bytes(range(32))
# 5.2 AS: every wipe carries a Hello answer (the collector checks it; these fakes record what reached them)
HELLO = {"id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "a" * 32, "signature": "QUFBQQ=="}
NOW = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)
TAURI = "http://tauri.localhost"
ROUTES = ("/api/agents/live", "/api/agents/attention", "/api/agents/usage", "/api/agents/health")


# --- helpers ---------------------------------------------------------------------------------------------------------------
def make_store(path, events=None, now=NOW):
    store = Store(path, Salt.fixed())
    store.append(da.demo_events(now) if events is None else events)
    return store


def agents_app(store_path, *, key=KEY, collector=None, pricer=None, demo=False, clock=None, agent_settings=None, **kw):
    # the demo store's projects are hashes named by the demo settings (A3b); a test passes its own to change them
    settings = agent_settings if agent_settings is not None else da.demo_settings()
    config = api.AgentsConfig(key, store_path, collector, pricer=pricer, demo=demo, stream_poll_s=0.05,
                              local_tz=timezone.utc, load_agents_settings=lambda: settings)
    return make_app(agents=config, clock=clock or (lambda: NOW), **kw)


def signed(client, method, path, body=None, *, key=KEY, headers=None, header=None):
    raw = b"" if body is None else json.dumps(body).encode()
    auth = header or api.sign_api_request(key, method, path, raw)
    all_headers = {"X-MC-Auth": auth, **(headers or {})}
    if body is not None:
        all_headers["Content-Type"] = "application/json"
    response = client.request(method, path, content=raw if body is not None else None, headers=all_headers)
    response.auth = auth
    response.verified = api.verify_api_response(key, auth, response.status_code, response.content,
                                                 response.headers.get("X-MC-Auth-Response"))
    return response


def is_generic_401(response):
    return (response.status_code == 401 and response.json() == {"detail": {"message": "unauthorized", "error": "unauthorized"}}
            and "X-MC-Auth-Response" not in response.headers)


@pytest.fixture
def store_path(tmp_path):
    path = tmp_path / "agents" / "events.sqlite3"
    path.parent.mkdir()
    make_store(path).close()
    return path


@pytest.fixture
def client(store_path):
    with TestClient(agents_app(store_path)) as c:
        yield c


# --- auth ------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("route", ROUTES)
def test_every_read_route_answers_signed_requests_and_the_answer_verifies(client, route):
    response = signed(client, "GET", route + "?privacy=off")
    assert response.status_code == 200
    assert response.verified
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("route", ROUTES)
def test_every_read_route_refuses_a_request_without_a_signature_with_a_generic_401(client, route):
    assert is_generic_401(client.get(route))


@pytest.mark.timing_budget  # 5.3 E4 fix 1: load-sensitive; mutation_check leaves it out
@pytest.mark.parametrize("route", ROUTES + ("/api/agents/wipe", "/api/agents/stream-ticket"))
def test_bad_signatures_replays_old_times_and_wrong_paths_are_refused_alike(client, route):
    method = "GET" if route in ROUTES else "POST"
    body = None if method == "GET" else {}
    raw = b"" if body is None else b"{}"
    now_ms = int(time.time() * 1000)
    cases = {
        "garbage": "v1.abc",
        "wrong key": api.sign_api_request(b"x" * 32, method, route, raw),
        "old": api.sign_api_request(KEY, method, route, raw, now_ms=now_ms - 31_000),
        "future": api.sign_api_request(KEY, method, route, raw, now_ms=now_ms + 31_000),
        "other path": api.sign_api_request(KEY, method, "/api/agents/other", raw),
        "other method": api.sign_api_request(KEY, "PUT", route, raw),
        "other body": api.sign_api_request(KEY, method, route, b'{"include_salt":true}'),
        "upper case mac": api.sign_api_request(KEY, method, route, raw).upper().replace("V1.", "v1."),
    }
    for name, header in cases.items():
        response = signed(client, method, route, body, header=header)
        assert is_generic_401(response), name
    first = signed(client, method, route, body)
    assert first.status_code in (200, 400, 403, 503) and first.verified  # (5.2 AS: a wipe without Hello: 403)
    replay = signed(client, method, route, body, header=first.auth)
    assert is_generic_401(replay)


def test_the_signature_covers_the_query_so_the_privacy_level_cannot_be_lowered(client):
    header = api.sign_api_request(KEY, "GET", "/api/agents/live?privacy=full")
    assert is_generic_401(client.get("/api/agents/live?privacy=off", headers={"X-MC-Auth": header}))
    assert client.get("/api/agents/live?privacy=full", headers={"X-MC-Auth": header}).status_code == 200


def test_a_repeated_auth_header_or_an_oversized_body_is_refused(client):
    header = api.sign_api_request(KEY, "GET", "/api/agents/live")
    response = client.get("/api/agents/live", headers=[("X-MC-Auth", header), ("X-MC-Auth", header)])
    assert is_generic_401(response)
    big = b"{" + b" " * 2000 + b"}"
    header = api.sign_api_request(KEY, "POST", "/api/agents/wipe", big)
    response = client.post("/api/agents/wipe", content=big, headers={"X-MC-Auth": header, "Content-Type": "application/json"})
    assert is_generic_401(response)


def test_an_oversized_body_without_a_content_length_is_refused_too(client):
    """Review R4: a chunked body is read only up to the cap; a signed oversized one is still a generic 401."""
    big = b'{"include_salt": false' + b" " * 2000 + b"}"
    header = api.sign_api_request(KEY, "POST", "/api/agents/wipe", big)

    def chunks():
        for i in range(0, len(big), 100):
            yield big[i:i + 100]

    response = client.post("/api/agents/wipe", content=chunks(),
                           headers={"X-MC-Auth": header, "Content-Type": "application/json"})
    assert is_generic_401(response)


def test_a_browser_shaped_request_is_refused_by_the_existing_guards_even_when_signed(client):
    path = "/api/agents/live"
    for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
                    {"Host": "evil.example"}):
        header = api.sign_api_request(KEY, "GET", path)
        response = client.get(path, headers={"X-MC-Auth": header, **headers})
        assert response.status_code in (400, 403), headers
        assert "X-MC-Auth-Response" not in response.headers


def test_the_tauri_origin_may_send_the_signature_and_read_the_proof_through_cors(client):
    preflight = client.options("/api/agents/wipe", headers={"Origin": TAURI, "Access-Control-Request-Method": "POST",
                                                            "Access-Control-Request-Headers": "content-type,x-mc-auth"})
    assert preflight.status_code == 200
    assert "x-mc-auth" in preflight.headers["access-control-allow-headers"].lower()
    response = signed(client, "GET", "/api/agents/live?privacy=off", headers={"Origin": TAURI})
    assert response.status_code == 200 and response.verified
    assert "x-mc-auth-response" in response.headers["access-control-expose-headers"].lower()


def test_a_tampered_answer_does_not_verify(client):
    response = signed(client, "GET", "/api/agents/live?privacy=off")
    proof = response.headers["X-MC-Auth-Response"]
    assert api.verify_api_response(KEY, response.auth, 200, response.content, proof)
    assert not api.verify_api_response(KEY, response.auth, 200, response.content + b" ", proof)
    assert not api.verify_api_response(KEY, response.auth, 500, response.content, proof)
    other = api.sign_api_request(KEY, "GET", "/api/agents/live?privacy=off")
    assert not api.verify_api_response(KEY, other, 200, response.content, proof)  # bound to the request's nonce


def test_the_api_hop_has_its_own_domain_strings_so_a_collector_signature_never_verifies_here(client):
    """Review S5: the app key signs both hops; a request or proof made for the collector channel (mc-req-v1 / mc-resp-v1)
    must not pass on the Tauri -> server.py hop (mc-api-req-v1 / mc-api-resp-v1), and the other way round."""
    path = "/api/agents/live?privacy=full"
    collector_signed = channel.sign_request(KEY, "GET", path)
    assert is_generic_401(client.get(path, headers={"X-MC-Auth": collector_signed}))
    response = signed(client, "GET", path)
    assert response.status_code == 200 and response.verified
    proof = response.headers["X-MC-Auth-Response"]
    assert not channel.verify_response(KEY, response.auth, 200, response.content, proof)
    nonces = channel.NonceCache()
    assert not channel.verify_request(KEY, api.sign_api_request(KEY, "GET", "/health"), "GET", "/health", b"", nonces)
    assert api.verify_api_request(KEY, api.sign_api_request(KEY, "GET", "/h"), "GET", "/h", b"", nonces)
    assert api.API_REQ_DOMAIN != b"mc-req-v1" and api.API_RESP_DOMAIN != b"mc-resp-v1"


def test_no_collector_route_lives_under_the_api_prefix():
    """Review S5, belt and braces: even with the same key and construction, no collector path can be an API path."""
    from core.agents import collector
    routes = collector.build_routes(object(), KEY)  # the handlers only touch the collector when called
    paths = [route.path for route in routes]
    assert len(paths) >= 3 and all(isinstance(p, str) and p.startswith("/") for p in paths)
    assert not [p for p in paths if p.startswith("/api/agents/") or p.startswith("/api/")]


def test_the_shared_signing_vectors_are_the_api_hops_construction():
    """Review S5: signing_vectors.json (read by the Rust and the TypeScript tests) must be what api.py's API-hop helpers
    make, so the three signers cannot drift apart or back onto the collector's domain strings."""
    import hashlib
    from pathlib import Path
    vectors = Path(__file__).resolve().parents[1] / "frontend" / "src-tauri" / "src" / "signing_vectors.json"
    if not vectors.exists():
        pytest.skip("no frontend folder in this copy")
    doc = json.loads(vectors.read_text(encoding="utf-8"))
    keys = {name: bytes.fromhex(value) for name, value in doc["keys"].items()}
    assert keys["demo"] == api.DEMO_KEY
    bodies = {hashlib.sha256(b).hexdigest(): b for b in (b"", b"{}", b'{"include_salt":false}', b'{"include_salt":true}')}
    for case in doc["cases"]:
        key, body = keys[case["key"]], bodies[case["body_sha256"]]
        assert case["header"] == api.sign_api_request(key, case["method"], case["path"], body, now_ms=case["ts_ms"],
                                                      nonce=case["nonce"])
        assert case["header"] != channel.sign_request(key, case["method"], case["path"], body, now_ms=case["ts_ms"],
                                                      nonce=case["nonce"])
        assert api.verify_api_request(key, case["header"], case["method"], case["path"], body, channel.NonceCache(),
                                      now_ms=case["ts_ms"])
        nonce = case["nonce"]
        for status, proof in ((200, case["proof"]), (401, case["proof_if_401"])):
            fake_header = f"v1.{'0' * 13}.{nonce}.{'0' * 64}"  # the proof only reads the request's nonce
            expected = hmac_hex(key, [api.API_RESP_DOMAIN, nonce.encode(), str(status).encode(),
                                      case["response_body_sha256"].encode()])
            assert proof == expected
            assert len(api.sign_api_response(key, fake_header, status, b"")) == 64


def hmac_hex(key, parts):
    import hashlib
    import hmac
    return hmac.new(key, bytes([0]).join(parts), hashlib.sha256).hexdigest()


def test_errors_after_the_signature_are_signed_too(client):
    response = signed(client, "POST", "/api/agents/wipe", {"include_salt": "yes"})
    assert response.status_code == 400 and response.verified
    response = signed(client, "POST", "/api/agents/stream-ticket", {"x": 1})
    assert response.status_code == 400 and response.verified


def test_without_a_secret_the_agents_routes_answer_503_and_the_rest_of_the_dashboard_works(store_path):
    with TestClient(make_app(agents=api.AgentsConfig(None, store_path, reason="secret file missing"))) as c:
        for route in ROUTES:
            assert c.get(route).status_code == 503
        assert c.get("/api/agents/stream?ticket=" + "0" * 32).status_code == 503
        assert c.get("/api/health").status_code == 200
    with TestClient(make_app()) as c:  # the default: no agents config at all (imports and tests never read a secret)
        assert c.get("/api/agents/live").status_code == 503


def test_the_real_server_never_accepts_the_demo_key(store_path):
    with TestClient(agents_app(store_path, key=api.DEMO_KEY)) as c:
        response = signed(c, "GET", "/api/agents/live", key=api.DEMO_KEY)
        assert response.status_code == 503
    with TestClient(agents_app(store_path, key=api.DEMO_KEY, demo=True)) as c:  # only the demo server sets demo=True
        assert signed(c, "GET", "/api/agents/live", key=api.DEMO_KEY).status_code == 200


def test_the_demo_key_is_the_one_the_frontend_demo_signer_holds():
    from pathlib import Path
    signer = Path(server.ROOT) / "frontend" / "src" / "api" / "agentsSigner.ts"
    if not (Path(server.ROOT) / "frontend").is_dir():  # the mutation tool's copy has no frontend (the JS side has its own test)
        pytest.skip("no frontend folder in this copy")
    source = re.sub(r'"\s*\+\s*"', "", signer.read_text(encoding="utf-8"))  # written in pieces (the public copy's scan)
    assert api.DEMO_KEY.hex() in source


# --- the secret file -------------------------------------------------------------------------------------------------------
def write_secret(directory, text):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / channel.SECRET_FILE).write_text(text, encoding="ascii", newline="\n")


def test_load_app_key_reads_the_collectors_file_and_fails_closed_on_anything_else(tmp_path):
    ok = lambda path: None  # noqa: E731
    secret = tmp_path / "MissionControl"
    with pytest.raises(api.SecretUnavailable, match="missing"):
        api.load_app_key(secret, check=ok)
    assert not (secret / channel.SECRET_FILE).exists()  # never created by server.py
    write_secret(secret, "ab" * 32 + "\n")
    assert api.load_app_key(secret, check=ok) == bytes.fromhex("ab" * 32)
    for bad in ("ab" * 31, "AB" * 32, "ab" * 32 + "\n\n", "zz" * 32, ""):
        write_secret(secret, bad)
        with pytest.raises(api.SecretUnavailable, match="malformed"):
            api.load_app_key(secret, check=ok)
    write_secret(secret, api.DEMO_KEY.hex() + "\n")
    with pytest.raises(api.SecretUnavailable, match="demo key"):
        api.load_app_key(secret, check=ok)
    write_secret(secret, "ab" * 32)

    def broad(path):
        raise winsec.NotPrivate("x")

    with pytest.raises(api.SecretUnavailable, match="ACL"):
        api.load_app_key(secret, check=broad)
    with pytest.raises(api.SecretUnavailable):
        api.load_app_key(None, check=ok)


def test_config_from_environment_reads_only_under_the_given_localappdata(tmp_path):
    env = {"LOCALAPPDATA": str(tmp_path)}
    config = api.config_from_environment(env, check=lambda p: None)
    assert config.key is None and config.reason == "secret file missing"
    assert config.store_path == tmp_path / "MissionControl" / "agents" / "events.sqlite3"
    write_secret(tmp_path / "MissionControl", "cd" * 32)
    config = api.config_from_environment({**env, "MC_COLLECTOR_PORT": "9123"}, check=lambda p: None)
    assert config.key == bytes.fromhex("cd" * 32) and config.collector.port == 9123
    assert api.config_from_environment({}, check=lambda p: None).key is None


def test_a_missing_secret_is_looked_for_again_at_most_every_ten_seconds():
    """Review S7: the collector may make the secret after server.py started; it is picked up without a restart."""
    clock = [100.0]
    answers = [api.SecretUnavailable(api.SECRET_MISSING), KEY]
    calls = []

    def load():
        calls.append(clock[0])
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    source = api.KeySource(load, lambda key: ("collector", key), mono=lambda: clock[0])
    assert source.poll() is None and calls == []  # the start-up load was the first try: nothing before 10 s
    clock[0] = 109.9
    assert source.poll() is None and calls == []
    clock[0] = 110.0
    assert source.poll() is None and calls == [110.0]  # still missing
    clock[0] = 115.0
    assert source.poll() is None and calls == [110.0]  # throttled again
    clock[0] = 120.0
    assert source.poll() == (KEY, ("collector", KEY)) and source.final
    clock[0] = 500.0
    assert source.poll() is None and calls == [110.0, 120.0]  # loaded once: done


@pytest.mark.parametrize("reason", ["secret file ACL", "secret file malformed", "secret file holds the demo key",
                                    "secret file unreadable (PermissionError)"])
def test_a_bad_secret_is_never_retried_into_success(reason):
    clock = [0.0]
    answers = [api.SecretUnavailable(reason), KEY]
    source = api.KeySource(lambda: (_ for _ in ()).throw(answers.pop(0)) if isinstance(answers[0], Exception)
                           else answers.pop(0), lambda key: None, mono=lambda: clock[0])
    clock[0] = 10.0
    assert source.poll() is None and source.final
    for later in (20.0, 30.0, 3600.0):
        clock[0] = later
        assert source.poll() is None
    assert answers == [KEY]  # never read again


def test_server_py_turns_the_agents_routes_on_when_the_secret_appears(tmp_path, monkeypatch):
    """End to end: the secret is missing at start (503), the collector writes it, and the next request after the throttle
    is served and signed; a malformed secret at start stays off even when a good one is written later."""
    env = {"LOCALAPPDATA": str(tmp_path)}
    ok = lambda path: None  # noqa: E731
    config = api.config_from_environment(env, check=ok)
    assert config.key is None and config.retry is not None
    clock = [0.0]
    config.retry.mono = lambda: clock[0]
    config.retry._last = 0.0
    store = make_store(config.store_path.parent.mkdir(parents=True, exist_ok=True) or config.store_path)
    store.close()
    config.stream_poll_s, config.local_tz = 0.05, timezone.utc
    with TestClient(make_app(agents=config, clock=lambda: NOW)) as c:
        assert c.get("/api/agents/live").status_code == 503
        write_secret(tmp_path / "MissionControl", "cd" * 32)
        clock[0] = 5.0
        assert signed(c, "GET", "/api/agents/live", key=bytes.fromhex("cd" * 32)).status_code == 503  # throttled
        clock[0] = 10.0
        response = signed(c, "GET", "/api/agents/live?privacy=off", key=bytes.fromhex("cd" * 32))
        assert response.status_code == 200 and response.verified
        assert c.app.state.agents_view is not None

    write_secret(tmp_path / "MissionControl", "zz" * 32)
    bad = api.config_from_environment(env, check=ok)
    assert bad.key is None and bad.reason == "secret file malformed" and bad.retry is None
    with TestClient(make_app(agents=bad, clock=lambda: NOW)) as c:
        write_secret(tmp_path / "MissionControl", "cd" * 32)
        assert signed(c, "GET", "/api/agents/live", key=bytes.fromhex("cd" * 32)).status_code == 503


def test_a_real_secret_made_by_the_collector_passes_the_real_acl_check(tmp_path):
    secret_dir = tmp_path / "MissionControl"
    secret_dir.mkdir()
    winsec.harden_dir(secret_dir)
    key = channel.ensure_secret(secret_dir)
    assert api.load_app_key(secret_dir) == key


# --- store absent, collector down ------------------------------------------------------------------------------------------
def test_a_store_that_does_not_exist_yet_is_a_normal_empty_state(tmp_path):
    with TestClient(agents_app(tmp_path / "nope" / "events.sqlite3")) as c:
        live = signed(c, "GET", "/api/agents/live?privacy=off").json()
        assert live["store"] == "absent" and live["groups"] == [] and live["counts"] == {"working": 0, "waiting": 0, "idle": 0, "older_idle": 0}
        assert signed(c, "GET", "/api/agents/attention").json()["items"] == []
        usage = signed(c, "GET", "/api/agents/usage").json()
        assert all(w["kinds"] == {} for w in usage["windows"].values())
        health = signed(c, "GET", "/api/agents/health").json()
        assert health["store"]["present"] is False and health["collector"] == "not_running"


def test_with_the_collector_down_health_says_so_and_the_other_routes_still_answer_from_the_store(store_path):
    collector = api.CollectorClient(KEY, port=free_port())
    with TestClient(agents_app(store_path, collector=collector)) as c:
        health = signed(c, "GET", "/api/agents/health").json()
        assert health["collector"] == "not_running" and health["store"]["present"] and health["store"]["events"] > 0
        assert signed(c, "GET", "/api/agents/live?privacy=off").json()["counts"]["working"] == 3


# --- the collector, signed both ways ---------------------------------------------------------------------------------------
def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeCollector:
    """A real channel server (the collector's own router and principals) with recording handlers."""

    def __init__(self, key=KEY):
        self.calls = []

        def wipe(request):
            self.calls.append(("wipe", request.json))
            return 200, {"ok": True, "events_before": 42}

        def health(request):
            self.calls.append(("health", request.authed))
            if not request.authed:
                return 200, {"ok": True}
            return 200, {"ok": True, "uptime_s": 12, "pid": 1, "store": {"events": 7, "runs": 2, "max_seq": 7},
                         "live": {"working": 1, "idle": 0, "waiting_approval": 1, "waiting_input": 0, "unknown": 0}}

        self.server = channel.ChannelServer(0, [
            channel.Route("POST", "/wipe", channel.AppPrincipal(key), wipe),
            channel.Route("GET", "/health", channel.OptionalAppPrincipal(key), health)])
        self.port = self.server.port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


class Squatter:
    """Something else on the collector's port: answers {"ok": true} to everything, with no proof (or a forged one)."""

    def __init__(self, proof=None):
        outer = self
        self.seen_headers = []

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                outer.seen_headers.append(dict(self.headers))
                body = b'{"ok": true, "events_before": 1}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                if proof:
                    self.send_header("X-MC-Auth-Response", proof)
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _answer

            def log_message(self, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


@pytest.fixture
def fake_collector():
    collector = FakeCollector()
    yield collector
    collector.close()


def test_the_wipe_goes_to_the_collector_signed_and_its_verified_answer_is_relayed(store_path, fake_collector):
    client = api.CollectorClient(KEY, port=fake_collector.port)
    with TestClient(agents_app(store_path, collector=client)) as c:
        signed(c, "GET", "/api/agents/live?privacy=off")
        response = signed(c, "POST", "/api/agents/wipe", {"include_salt": True, "hello": HELLO})
        assert response.status_code == 200 and response.verified
        assert response.json() == {"ok": True, "salt_reset": True, "events_before": 42}
        # it passed the collector's own AppPrincipal, with the Hello answer for the collector to check (5.2 AS)
        assert fake_collector.calls == [("wipe", {"include_salt": True, "hello": HELLO})]
        assert c.app.state.agents_view.rebuilds.get("wipe") == 1
        signed(c, "POST", "/api/agents/wipe", {"hello": HELLO})
        assert fake_collector.calls[-1] == ("wipe", {"include_salt": False, "hello": HELLO})  # the salt is off by default


def test_health_reads_the_collectors_signed_health(store_path, fake_collector):
    client = api.CollectorClient(KEY, port=fake_collector.port)
    with TestClient(agents_app(store_path, collector=client)) as c:
        health = signed(c, "GET", "/api/agents/health").json()
    assert health["collector"] == "running"
    assert health["collector_detail"] == {"uptime_s": 12, "store_events": 7, "store_runs": 2,
                                          "live": {"working": 1, "idle": 0, "waiting_approval": 1, "waiting_input": 0,
                                                   "unknown": 0}}
    assert fake_collector.calls == [("health", True)]


@pytest.mark.parametrize("proof", [None, "0" * 64, "zz"])
def test_an_unsigned_or_forged_ok_from_a_squatter_on_the_collector_port_is_a_failure(store_path, proof):
    squatter = Squatter(proof)
    try:
        client = api.CollectorClient(KEY, port=squatter.port)
        with TestClient(agents_app(store_path, collector=client)) as c:
            response = signed(c, "POST", "/api/agents/wipe", {"include_salt": False, "hello": HELLO})
            assert response.status_code == 502 and response.verified
            assert response.json()["detail"]["error"] == "collector unverified"
            assert "wipe" not in c.app.state.agents_view.rebuilds
            assert signed(c, "GET", "/api/agents/health").json()["collector"] == "unverified"
        assert all(channel.AUTH_RX.fullmatch(h["X-MC-Auth"]) for h in squatter.seen_headers)  # it saw MACs, never the key
        assert not any(KEY.hex() in json.dumps(h) for h in squatter.seen_headers)
    finally:
        squatter.close()


def test_a_wipe_with_the_collector_not_running_says_so(store_path):
    with TestClient(agents_app(store_path, collector=api.CollectorClient(KEY, port=free_port()))) as c:
        response = signed(c, "POST", "/api/agents/wipe", {"hello": HELLO})
        assert response.status_code == 503 and response.verified
        assert response.json()["detail"]["error"] == "collector down"
    with TestClient(agents_app(store_path, collector=None)) as c:
        assert signed(c, "POST", "/api/agents/wipe", {"hello": HELLO}).status_code == 503


def test_a_verified_error_from_the_collector_is_not_a_wipe(store_path):
    collector = FakeCollector(key=b"z" * 32)  # a collector with ANOTHER key: it refuses our signature with a 401
    try:
        with TestClient(agents_app(store_path, collector=api.CollectorClient(KEY, port=collector.port))) as c:
            response = signed(c, "POST", "/api/agents/wipe", {"hello": HELLO})
            assert response.status_code == 502 and collector.calls == []
    finally:
        collector.close()


# --- the stream ------------------------------------------------------------------------------------------------------------
def ticket(c):
    response = signed(c, "POST", "/api/agents/stream-ticket", {})
    assert response.status_code == 200 and response.verified
    return response.json()["ticket"]


def run_stream(c, url, *, during=None, close_after=0.6):
    def later():
        if during:
            time.sleep(close_after / 2)
            during()
        time.sleep(close_after / 2)
        c.app.state.hub.close_threadsafe()

    threading.Thread(target=later, daemon=True).start()
    return c.get(url)


@pytest.mark.timing_budget  # 5.3 E4 fix 1: load-sensitive; mutation_check leaves it out
def test_a_ticket_opens_one_stream_that_carries_change_notices_only(store_path):
    with TestClient(agents_app(store_path)) as c:
        t = ticket(c)

        def append():
            store = Store(store_path, Salt.fixed())
            store.append([da.status(da.run_id("claude-code", 1), to_ts(NOW), "idle")])
            store.close()

        response = run_stream(c, "/api/agents/stream?ticket=" + t, during=append)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[:2] == [{"version": 1}, {"version": 2}]  # the open, then the append
    assert "DemoProject" not in response.text and "run_id" not in response.text


def test_a_rewrite_in_place_sends_a_notice_though_seq_did_not_move(store_path, monkeypatch):
    """A rewrite keeps its seq but bumps meta.rewrite_gen (A5); the notices compare both."""
    from core.agents.store import StoreReader
    gen = [0]
    monkeypatch.setattr(StoreReader, "rewrite_gen", lambda self: gen[0], raising=False)
    with TestClient(agents_app(store_path)) as c:
        t = ticket(c)
        response = run_stream(c, "/api/agents/stream?ticket=" + t, during=lambda: gen.__setitem__(0, 1),
                              close_after=2.0)
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[:2] == [{"version": 1}, {"version": 2}]  # the open, then the new generation


def test_hc_app_a_rebuild_swapped_in_sends_a_notice_though_seq_and_generation_did_not_move(store_path):
    """HC-app: a rewrite's shadow rebuild is swapped in later, often with seq and rewrite_gen unchanged; the fill it
    brings must not wait for the 15 s poll, so the notices compare the view's swaps too."""
    with TestClient(agents_app(store_path)) as c:
        t = ticket(c)
        view = c.app.state.agents_view

        def swap():
            view.swaps += 1

        response = run_stream(c, "/api/agents/stream?ticket=" + t, during=swap, close_after=2.0)
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[:2] == [{"version": 1}, {"version": 2}]  # the open, then the swap


@pytest.mark.timing_budget  # 5.3 E4 fix 1: load-sensitive; mutation_check leaves it out
def test_hc_app_a_real_rewrite_sends_one_notice_at_once_and_another_when_its_rebuild_is_swapped_in(store_path,
                                                                                                      monkeypatch):
    """HC-app: a real fill in place on a store too big for one refresh. The new generation sends a notice at once (the
    view still serves its newest events); the rebuild swapped in later sends another, so the fill shows without waiting
    for the 15 s poll."""
    monkeypatch.setattr(api, "REFRESH_MIN_S", 0.02)
    runs = [da.run_id("claude-code", 500 + n) for n in range(5)]
    fill, ts = da.run_id("claude-code", 600), to_ts(NOW - timedelta(minutes=5))
    store = Store(store_path, Salt.fixed())
    store.append([da.status(runs[n % 5], to_ts(NOW - timedelta(hours=2, seconds=n)), "working" if n % 2 else "idle")
                  for n in range(1500)])
    store.append([da.started(fill, ts)])
    store.close()
    with TestClient(agents_app(store_path)) as c:
        view = c.app.state.agents_view
        view.max_events = 100  # about 15 refreshes per rebuild
        while view.refresh(force=True)["partial"]:
            pass
        t = ticket(c)

        def rewrite():
            w = Store(store_path, Salt.fixed())
            w.append([da.started(fill, ts, project="Fill")])
            w.close()

        response = run_stream(c, "/api/agents/stream?ticket=" + t, during=rewrite, close_after=4.0)
        assert view.swaps == 1 and view.rebuilds == {"rewritten": 1}
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events == [{"version": 1}, {"version": 2}, {"version": 3}]  # the open, the generation, the swap


def test_s4_perf_a_swap_on_the_background_runner_sends_its_notice_on_a_later_poll(store_path, monkeypatch):
    """S4-perf (second review): with the production runner the rebuild steps run on their own thread, so the swap lands
    between polls, not inside one. The notice key (seq, rewrite_gen, swaps) still moves, and a later poll sends it."""
    monkeypatch.setattr(api, "SHADOW_RUNNER", None)  # the real runner: a daemon thread per step (conftest runs inline)
    monkeypatch.setattr(api, "REFRESH_MIN_S", 0.02)
    runs = [da.run_id("claude-code", 500 + n) for n in range(5)]
    fill, ts = da.run_id("claude-code", 600), to_ts(NOW - timedelta(minutes=5))
    store = Store(store_path, Salt.fixed())
    store.append([da.status(runs[n % 5], to_ts(NOW - timedelta(hours=2, seconds=n)), "working" if n % 2 else "idle")
                  for n in range(1500)])
    store.append([da.started(fill, ts)])
    store.close()
    with TestClient(agents_app(store_path)) as c:
        view = c.app.state.agents_view
        view.max_events = 100  # several steps per rebuild
        while view.refresh(force=True)["partial"]:
            pass
        t = ticket(c)

        def rewrite_then_close():
            time.sleep(0.3)
            w = Store(store_path, Salt.fixed())
            w.append([da.started(fill, ts, project="Fill")])
            w.close()
            deadline = time.monotonic() + 20
            while view.swaps < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.5)  # several polls after the swap
            c.app.state.hub.close_threadsafe()

        threading.Thread(target=rewrite_then_close, daemon=True).start()
        response = c.get("/api/agents/stream?ticket=" + t)
        assert view.swaps == 1 and view.rebuilds == {"rewritten": 1} and view.shadow_errors == 0
        assert view.state().meta[fill]["project"] == "l:Fill"
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events == [{"version": 1}, {"version": 2}, {"version": 3}]  # the open, the generation, the swap


def test_a_ticket_cannot_be_reused_guessed_or_used_without_one(store_path):
    with TestClient(agents_app(store_path)) as c:
        t = ticket(c)
        run_stream(c, "/api/agents/stream?ticket=" + t, close_after=0.2)
    with TestClient(agents_app(store_path)) as c:
        assert is_generic_401(c.get("/api/agents/stream?ticket=" + t))  # another app instance: unknown
        t = ticket(c)
        assert is_generic_401(c.get("/api/agents/stream"))
        assert is_generic_401(c.get("/api/agents/stream?ticket=" + "0" * 32))
        assert is_generic_401(c.get(f"/api/agents/stream?ticket={t}&ticket={t}"))
        assert is_generic_401(c.get(f"/api/agents/stream?ticket={t}&privacy=off"))
        assert run_stream(c, "/api/agents/stream?ticket=" + t, close_after=0.2).status_code == 200  # still unused
        assert is_generic_401(c.get("/api/agents/stream?ticket=" + t))  # single use


def test_a_full_stream_cap_answers_busy_without_burning_the_ticket_and_a_closed_stream_gives_its_slot_back(store_path,
                                                                                                         monkeypatch):
    """A8 (review): the cap is taken in the route (not when the generator first runs), checked before the ticket is
    redeemed, and given back when the response ends."""
    monkeypatch.setattr(server, "AGENTS_MAX_STREAMS", 1)
    with TestClient(agents_app(store_path)) as c:
        first, second = ticket(c), ticket(c)
        with c.stream("GET", "/api/agents/stream?ticket=" + first) as held:
            assert held.status_code == 200
            busy = c.get("/api/agents/stream?ticket=" + second)
            assert busy.status_code == 503 and busy.json()["detail"]["error"] == "busy"
        # the held stream is closed: its slot comes back, and the refused ticket was not used up

        def opens():
            with c.stream("GET", "/api/agents/stream?ticket=" + second) as again:
                return again.status_code == 200 or (again.status_code == 503 and None)

        assert wait_until(opens, timeout=10, interval=0.1)


def test_ticket_book_binds_the_path_expires_and_is_bounded():
    clock = [0.0]
    book = api.TicketBook(ttl_s=30, cap=2, mono=lambda: clock[0])
    t = book.issue("/api/agents/stream")
    assert not book.redeem(t, "/api/stream")  # another path: refused AND burned
    assert not book.redeem(t, "/api/agents/stream")
    t = book.issue("/api/agents/stream")
    clock[0] = 31
    assert not book.redeem(t, "/api/agents/stream")  # expired
    clock[0] = 100
    a, b = book.issue(), book.issue()
    assert book.issue() is None  # full: refuse, never evict a live ticket
    assert book.redeem(a, api.STREAM_PATH) and not book.redeem(a, api.STREAM_PATH)
    assert book.redeem(b, api.STREAM_PATH)
    assert not book.redeem(None, api.STREAM_PATH) and not book.redeem("x" * 32, api.STREAM_PATH)


def test_the_stream_route_needs_no_signature_but_the_ticket_route_does(client):
    assert is_generic_401(client.post("/api/agents/stream-ticket", json={}))


# --- no content anywhere ---------------------------------------------------------------------------------------------------
PLANTED = ("AcmeSecretTitle", "C:\\\\Users\\\\someone\\\\victim", "/home/someone/victim", "victim@example.com", "feature/acme-branch",
           "sk-ant-PLANTED0000", "hostile <script>")


def plant(path):
    """Rows written straight into the store, past the schema: free text in every field an answer might copy."""
    run = da.run_id("claude-code", 99)
    text = PLANTED[0] + " " + " ".join(PLANTED[1:])
    started = da.started(run, to_ts(NOW - timedelta(minutes=5)), project="Fine")
    started["data"].update(title=text, cwd=PLANTED[1], branch=PLANTED[4], email=PLANTED[3],
                           project_label="l:" + text, model=text)
    started["agent"]["kind"] = text
    status = da.status(run, to_ts(NOW - timedelta(minutes=1)), "waiting_approval", "permission prompt")
    status["data"].update(status=text, waiting_for=text, title=text)
    status["link"] = text
    usage = da.usage(run, to_ts(NOW - timedelta(minutes=1)), 999)
    usage["data"].update(model=text, cost_basis=text)
    info = da.info(run, to_ts(NOW - timedelta(minutes=1)), da.demo_desktop_id(99))
    info["data"].update(desktop_id=text, title=text, model=text)
    bad = {"run_id": text, "type": "usage", "data": {"title": text}}
    # a run that is valid in every field but its project label (so only the label check stands between it and an answer)
    labelled = da.run_id("claude-code", 98)
    only_label = da.started(labelled, to_ts(NOW - timedelta(minutes=4)), project="Fine")
    only_label["data"]["project_label"] = "l:" + text
    working = da.status(labelled, to_ts(NOW - timedelta(minutes=2)), "working")
    conn = sqlite3.connect(path)
    for n, event in enumerate((started, status, usage, info, bad, only_label, working)):
        conn.execute("INSERT INTO events(event_id, ts, type, run_id, root_run_id, agent_kind, schema_v, body) "
                     "VALUES (?, ?, ?, ?, ?, ?, 1, ?)", (f"planted-{n}", event.get("ts", to_ts(NOW)), event["type"],
                                                         event["run_id"], event["run_id"], "claude-code", json.dumps(event)))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("level", ["off", "semi", "full"])
def test_a_planted_title_path_or_email_in_a_store_row_never_reaches_any_answer(store_path, level):
    plant(store_path)
    with TestClient(agents_app(store_path)) as c:
        for route in ROUTES:
            text = signed(c, "GET", f"{route}?privacy={level}").text
            for marker in ("Acme", "victim", "example.com", "acme-branch", "sk-ant", "<script>", "Users", "home/"):
                assert marker not in text, (route, marker)
        t = ticket(c)
        assert "Acme" not in run_stream(c, "/api/agents/stream?ticket=" + t, close_after=0.2).text
    assert "Acme" not in json.dumps(c.app.state.agents_view.rebuilds)


def test_the_planted_rows_are_skipped_or_reduced_not_fatal(store_path):
    plant(store_path)
    with TestClient(agents_app(store_path)) as c:
        live = signed(c, "GET", "/api/agents/live?privacy=off").json()
    runs = [r for g in live["groups"] for r in g["runs"]]
    assert all(r["kind"] in ("claude-code", "antigravity", "other") for r in runs)
    assert c.app.state.agents_view.state().skipped >= 1


# --- privacy -------------------------------------------------------------------------------------------------------------
def all_runs(live):
    out = []

    def walk(nodes):
        for n in nodes:
            out.append(n)
            walk(n["children"])

    for g in live["groups"]:
        walk(g["runs"])
    return out


def test_privacy_off_shows_labels_semi_masks_them_full_keeps_only_counts(client):
    off = signed(client, "GET", "/api/agents/live?privacy=off").json()
    semi = signed(client, "GET", "/api/agents/live?privacy=semi").json()
    full = signed(client, "GET", "/api/agents/live?privacy=full").json()
    assert {r["project"] for r in all_runs(off)} >= {"DemoProject Orion", "DemoProject Vega"}
    assert all(r["project"] is None for r in all_runs(semi)) and any(r["project_masked"] for r in all_runs(semi))
    assert all(r["model"] for r in all_runs(semi))  # a model is not a name: shown at semi
    assert all(r["project"] is None and r["model"] is None and r["desktop_id"] is None for r in all_runs(full))
    assert off["counts"] == semi["counts"] == full["counts"]
    assert [r["tokens_today"] for r in all_runs(off)] == [r["tokens_today"] for r in all_runs(full)]
    for level in ("semi", "full"):
        for route in ROUTES:
            text = signed(client, "GET", f"{route}?privacy={level}").text
            assert not any(p in text for p in da.DEMO_PRIVATE), (route, level)


def test_a_missing_or_unknown_level_is_the_most_masked(client):
    for query in ("", "?privacy=OFF", "?privacy=none", "?privacy=off&privacy=off"):
        live = signed(client, "GET", "/api/agents/live" + query).json()
        assert live["privacy"] == "full" and all(r["project"] is None for r in all_runs(live))


def test_attention_and_usage_mask_the_same_way(client):
    att = {lv: signed(client, "GET", f"/api/agents/attention?privacy={lv}").json() for lv in ("off", "semi", "full")}
    assert any(i["project"] for i in att["off"]["items"])
    assert all(i["project"] is None for i in att["semi"]["items"])
    assert all(i["model"] is None and i["desktop_id"] is None for i in att["full"]["items"])
    assert att["off"]["count"] == att["full"]["count"] == 3
    usage = signed(client, "GET", "/api/agents/usage?privacy=full").json()
    for window in usage["windows"].values():
        for models in window["models"].values():
            assert list(models) == ["other"]  # model names fold at full


# --- the attention and live shapes -------------------------------------------------------------------------------------------
def test_attention_is_oldest_first_with_its_grouping_key_and_desktop_id(client):
    items = signed(client, "GET", "/api/agents/attention?privacy=off").json()["items"]
    assert [i["reason"] for i in items] == ["failed", "waiting_input", "waiting_approval"]
    assert [i["since"] for i in items] == sorted(i["since"] for i in items)
    assert all(i["group_key"] for i in items)
    waiting = items[-1]
    assert waiting["desktop_id"] == da.demo_desktop_id(2) and waiting["waiting_for"] == "permission prompt"


def test_the_live_board_folds_the_subagent_under_its_parent_and_omits_the_pid(client):
    live = signed(client, "GET", "/api/agents/live?privacy=off").json()
    main = next(r for g in live["groups"] for r in g["runs"] if r["desktop_id"] == da.demo_desktop_id(1))
    assert main["project"] == "DemoProject Orion" and main["title"] == da.DEMO_TITLES[0]
    assert [c["link"] for c in main["children"]] == ["subagent"]
    assert main["desktop_id"] == da.demo_desktop_id(1)
    assert "pid" not in json.dumps(live)
    # working: the main run, its subagent and the side session; idle: the Antigravity run and its image subagent; two
    # runs idle or unknown for longer than STALE_IDLE_S are on the "older idle" line, not the board
    assert live["counts"] == {"working": 3, "waiting": 2, "idle": 2, "older_idle": 2}
