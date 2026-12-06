"""Stage 3 A2: the collector's command channel (docs/v3-collector-channel.md): request rules, signing, principals, limits."""

import hashlib
import hmac
import inspect
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from core.agents import channel, winsec

KEY = bytes(range(32))


def ok_check(path):
    return None


@pytest.fixture
def server():
    calls = []

    def health(request):
        return 200, ({"ok": True, "detail": 1} if request.authed else {"ok": True})

    def record(request):
        calls.append(request.json)
        return 200, {"ok": True}

    app = channel.AppPrincipal(KEY)
    routes = [channel.Route("GET", "/health", channel.OptionalAppPrincipal(KEY, app._nonces), health),
              channel.Route("POST", "/wipe", app, record), channel.Route("POST", "/rebuild", app, record)]
    srv = channel.ChannelServer(0, routes)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    srv.calls = calls
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def raw(port, data: bytes, *, timeout=5.0):
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.sendall(data)
        chunks = []
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        except (ConnectionError, socket.timeout):
            pass
    text = b"".join(chunks)
    if not text:
        return None, {}, b""
    head, _, body = text.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers.setdefault(name.strip().lower(), []).append(value.strip())
    return status, headers, body


def request(port, method="GET", path="/health", body=None, *, sign=True, headers=None, host=None, key=KEY):
    data = b"" if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
    lines = [f"{method} {path} HTTP/1.1", f"Host: {host or f'127.0.0.1:{port}'}"]
    if sign:
        lines.append(f"X-MC-Auth: {channel.sign_request(key, method, path.split('?')[0], data)}")
    if body is not None:
        lines += ["Content-Type: application/json", f"Content-Length: {len(data)}"]
    lines += list(headers or [])
    return raw(port, ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + data)


# --- the happy path and the minimal health -------------------------------------------------------------------------------------
def test_signed_requests_work_and_unsigned_health_says_only_ok(server):
    status, headers, body = request(server.port, sign=False)
    assert status == 200 and json.loads(body) == {"ok": True}
    status, _, body = request(server.port)
    assert status == 200 and json.loads(body) == {"ok": True, "detail": 1}
    status, _, body = request(server.port, "POST", "/wipe", {"include_salt": False})
    assert status == 200 and server.calls == [{"include_salt": False}]


def test_responses_carry_no_cors_no_server_version_and_close(server):
    for args in ((), ("POST", "/wipe", {}), ("OPTIONS", "/wipe")):
        status, headers, _ = request(server.port, *args, headers=["Access-Control-Request-Method: POST"])
        assert not any(name.startswith("access-control") for name in headers)
        assert headers["server"] == ["mc-collector"] and headers["connection"] == ["close"]
        assert headers["content-type"] == ["application/json"] and headers["cache-control"] == ["no-store"]


# --- browser-shaped and misdirected requests ----------------------------------------------------------------------------------
@pytest.mark.parametrize("extra, status", [
    (["Origin: http://127.0.0.1:1234"], 403), (["Origin: null"], 403), (["Origin: http://evil.example"], 403),
    (["Sec-Fetch-Site: cross-site"], 403), (["Sec-Fetch-Mode: no-cors"], 403), (["Sec-Fetch-Dest: image"], 403),
    (["Referer: http://evil.example/"], 403),
])
def test_anything_browser_shaped_is_refused_even_with_a_valid_signature(server, extra, status):
    assert request(server.port, "POST", "/wipe", {}, headers=extra)[0] == status
    assert request(server.port, headers=extra, sign=False)[0] == status
    assert server.calls == []


@pytest.mark.parametrize("host", ["evil.example:{port}", "127.0.0.1", "127.0.0.1:1", "localhost.evil:{port}",
                                  "[::1]:{port}", "0.0.0.0:{port}"])
def test_a_wrong_host_is_refused_dns_rebinding(server, host):
    assert request(server.port, "POST", "/wipe", {}, host=host.format(port=server.port))[0] == 421
    assert server.calls == []


def test_localhost_with_the_port_is_allowed(server):
    assert request(server.port, host=f"LOCALHOST:{server.port}")[0] == 200


def test_missing_and_duplicate_hosts_are_refused(server):
    p = server.port
    assert raw(p, b"GET /health HTTP/1.1\r\n\r\n")[0] == 421
    assert raw(p, f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{p}\r\nHost: evil:{p}\r\n\r\n".encode())[0] == 421


# --- authentication ----------------------------------------------------------------------------------------------------------
def test_missing_wrong_or_tampered_signatures_are_401(server):
    p = server.port
    assert request(p, "POST", "/wipe", {}, sign=False)[0] == 401
    assert request(p, "POST", "/wipe", {}, key=b"x" * 32)[0] == 401
    assert request(p, headers=["X-MC-Auth: v1.123.abc.def"], sign=False)[0] == 401  # bad health header: 401, no fallback
    body = json.dumps({"include_salt": False}).encode()
    header = channel.sign_request(KEY, "POST", "/wipe", body)
    tampered = json.dumps({"include_salt": True}).encode()  # same length is irrelevant: the body hash is in the MAC
    for path, data in (("/wipe", tampered), ("/rebuild", body)):
        lines = [f"POST {path} HTTP/1.1", f"Host: 127.0.0.1:{p}", f"X-MC-Auth: {header}", "Content-Type: application/json",
                 f"Content-Length: {len(data)}"]
        assert raw(p, ("\r\n".join(lines) + "\r\n\r\n").encode() + data)[0] == 401
    assert server.calls == []
    assert server.counters.snapshot()["auth_failures"] == 5


def test_a_replayed_request_is_refused(server):
    p = server.port
    body = b"{}"
    header = channel.sign_request(KEY, "POST", "/rebuild", body)
    msg = (f"POST /rebuild HTTP/1.1\r\nHost: 127.0.0.1:{p}\r\nX-MC-Auth: {header}\r\nContent-Type: application/json\r\n"
           f"Content-Length: 2\r\n\r\n").encode() + body
    assert raw(p, msg)[0] == 200
    assert raw(p, msg)[0] == 401
    assert len(server.calls) == 1


def test_an_expired_signature_is_refused():
    nonces = channel.NonceCache()
    now = 1_800_000_000_000
    old = channel.sign_request(KEY, "GET", "/health", now_ms=now - channel.WINDOW_MS - 1)
    fresh = channel.sign_request(KEY, "GET", "/health", now_ms=now - channel.WINDOW_MS)
    future = channel.sign_request(KEY, "GET", "/health", now_ms=now + channel.WINDOW_MS + 1)
    assert not channel.verify_request(KEY, old, "GET", "/health", b"", nonces, now_ms=now)
    assert not channel.verify_request(KEY, future, "GET", "/health", b"", nonces, now_ms=now)
    assert channel.verify_request(KEY, fresh, "GET", "/health", b"", nonces, now_ms=now)


def test_the_signature_binds_method_path_and_body():
    nonces = channel.NonceCache()
    header = channel.sign_request(KEY, "POST", "/wipe", b'{"a":1}')
    assert not channel.verify_request(KEY, header, "GET", "/wipe", b'{"a":1}', nonces)
    assert not channel.verify_request(KEY, header, "POST", "/rebuild", b'{"a":1}', nonces)
    assert not channel.verify_request(KEY, header, "POST", "/wipe", b'{"a":2}', nonces)
    assert channel.verify_request(KEY, header, "POST", "/wipe", b'{"a":1}', nonces)


def test_the_mac_is_compared_in_constant_time(monkeypatch):
    source = inspect.getsource(channel.verify_request)
    assert "hmac.compare_digest" in source and "== mac" not in source and "mac ==" not in source
    seen = []
    real = hmac.compare_digest
    monkeypatch.setattr(channel.hmac, "compare_digest", lambda a, b: seen.append((len(a), len(b))) or real(a, b))
    channel.verify_request(KEY, channel.sign_request(KEY, "GET", "/h"), "GET", "/h", b"", channel.NonceCache())
    channel.verify_request(KEY, "v1." + "1" * 13 + "." + "a" * 32 + "." + "0" * 64, "GET", "/h", b"", channel.NonceCache())
    assert seen and all(a == b == 64 for a, b in seen)


def test_a_full_nonce_cache_refuses_instead_of_evicting():
    wall, mono = [1_000_000], [0.0]
    cache = channel.NonceCache(cap=2, wall=lambda: wall[0], mono=lambda: mono[0])
    assert cache.add("a", wall[0]) and cache.add("b", wall[0])
    assert not cache.add("c", wall[0]) and cache.full
    assert not cache.add("a", wall[0]) and not cache.full  # a replay, not "full"
    keep = 2 * channel.WINDOW_MS + channel.NONCE_MARGIN_MS
    wall[0] += keep + 1
    mono[0] += keep / 1000 + 1
    assert cache.add("c", wall[0]) and cache.add("a", wall[0])


def test_a_replay_at_the_far_edge_of_the_window_is_still_refused():
    """R3: a request signed at now+window must stay remembered until it can no longer pass the window (now+2*window)."""
    wall, mono = [1_800_000_000_000], [0.0]
    cache = channel.NonceCache(wall=lambda: wall[0], mono=lambda: mono[0])
    header = channel.sign_request(KEY, "POST", "/wipe", b"{}", now_ms=wall[0] + channel.WINDOW_MS)
    assert channel.verify_request(KEY, header, "POST", "/wipe", b"{}", cache, now_ms=wall[0])
    for step_ms in (30_000, 30_000):  # 60 s later the request is exactly at the other edge of the window
        wall[0] += step_ms
        mono[0] += step_ms / 1000
        assert not channel.verify_request(KEY, header, "POST", "/wipe", b"{}", cache, now_ms=wall[0])


def test_a_wall_clock_step_back_does_not_reopen_a_nonce():
    wall, mono = [1_800_000_000_000], [0.0]
    cache = channel.NonceCache(wall=lambda: wall[0], mono=lambda: mono[0])
    header = channel.sign_request(KEY, "GET", "/health", now_ms=wall[0])
    assert channel.verify_request(KEY, header, "GET", "/health", b"", cache, now_ms=wall[0])
    mono[0] += 50
    wall[0] -= 3_600_000  # the clock is set back an hour...
    wall[0] += 3_600_000 + 10_000  # ...and forward again, still inside the request's window
    assert not channel.verify_request(KEY, header, "GET", "/health", b"", cache, now_ms=wall[0])


def test_a_full_nonce_cache_answers_503_not_401(server, monkeypatch):
    monkeypatch.setattr(channel.NonceCache, "add", lambda self, nonce, ts: setattr(self, "full", True) or False)
    assert request(server.port, "POST", "/wipe", {})[0] == 503
    assert server.counters.snapshot()["auth_failures"] == 0


def test_every_answer_to_a_signed_request_is_signed_by_the_server(server):
    p = server.port
    for method, path, body in (("GET", "/health", None), ("POST", "/wipe", {"include_salt": False}),
                               ("POST", "/wipe", [1])):  # an error after authentication is signed too
        data = b"" if body is None else json.dumps(body).encode()
        header = channel.sign_request(KEY, method, path, data)
        lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{p}", f"X-MC-Auth: {header}"]
        if body is not None:
            lines += ["Content-Type: application/json", f"Content-Length: {len(data)}"]
        status, headers, answer = raw(p, ("\r\n".join(lines) + "\r\n\r\n").encode() + data)
        proof = headers["x-mc-auth-response"][0]
        assert channel.verify_response(KEY, header, status, answer, proof)
        assert not channel.verify_response(KEY, header, status, answer + b" ", proof)  # body bound
        assert not channel.verify_response(KEY, header, 200 if status != 200 else 500, answer, proof)  # status bound
        other = channel.sign_request(KEY, method, path, data)
        assert not channel.verify_response(KEY, other, status, answer, proof)  # bound to THIS request's nonce
        assert not channel.verify_response(b"y" * 32, header, status, answer, proof)
    status, headers, _ = request(p, sign=False)
    assert status == 200 and "x-mc-auth-response" not in headers  # nothing to bind an unsigned answer to
    status, headers, _ = request(p, "POST", "/wipe", {}, sign=False)
    assert status == 401 and "x-mc-auth-response" not in headers


def test_a_squatter_cannot_answer_a_signed_request():
    header = channel.sign_request(KEY, "POST", "/wipe", b"{}")
    body = b'{"ok":true}'
    assert not channel.verify_response(KEY, header, 200, body, None)
    assert not channel.verify_response(KEY, header, 200, body, "0" * 64)
    assert not channel.verify_response(KEY, header, 200, body, "not hex")
    assert channel.verify_response(KEY, header, 200, body, channel.sign_response(KEY, header, 200, body))


def test_a_bad_signature_does_not_consume_a_nonce():  # noqa: D103
    cache = channel.NonceCache()
    good = channel.sign_request(KEY, "GET", "/h", nonce="f" * 32)
    bad = good[:-1] + ("0" if good[-1] != "0" else "1")
    assert not channel.verify_request(KEY, bad, "GET", "/h", b"", cache)
    assert channel.verify_request(KEY, good, "GET", "/h", b"", cache)


def test_every_route_but_health_needs_the_app_principal(server):
    for method, path, principal in channel.routes_table(server):
        if path == "/health":
            assert isinstance(principal, channel.OptionalAppPrincipal)
        else:
            assert type(principal) is channel.AppPrincipal


# --- bodies --------------------------------------------------------------------------------------------------------------------
def test_body_rules(server):
    p = server.port

    def post(data: bytes, ctype="application/json", length=None, extra=()):
        header = channel.sign_request(KEY, "POST", "/wipe", data)
        lines = [f"POST /wipe HTTP/1.1", f"Host: 127.0.0.1:{p}", f"X-MC-Auth: {header}"]
        if ctype:
            lines.append(f"Content-Type: {ctype}")
        if length != "none":
            lines.append(f"Content-Length: {len(data) if length is None else length}")
        return raw(p, ("\r\n".join(lines + list(extra)) + "\r\n\r\n").encode() + data)[0]

    assert post(b"x" * (channel.DEFAULT_MAX_BODY + 1)) == 413
    assert post(b"not json") == 400
    assert post(b"[1, 2]") == 400
    assert post(b'{"a": 1, "a": 2}') == 400
    assert post(json.dumps({"a": [[[[[[[[[1]]]]]]]]]}).encode()) == 400
    assert post(b"\xff\xfe{}") == 400
    assert post(b"{}", ctype="text/plain") == 415
    assert post(b"{}", ctype="application/x-www-form-urlencoded") == 415
    assert post(b"{}", ctype=None) == 415
    assert post(b"{}", length="none") == 411
    assert post(b"{}", length="abc") == 400
    assert post(b"{}", extra=["Transfer-Encoding: chunked"]) == 400
    assert post(b"{}", extra=["Content-Length: 2"]) == 400  # a duplicate
    assert post(b"{}", ctype="application/json; charset=utf-8") == 200
    assert len(server.calls) == 1


def test_get_with_a_body_query_strings_unknown_paths_and_methods(server):
    p = server.port
    assert raw(p, f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{p}\r\nContent-Length: 2\r\n\r\n{{}}".encode())[0] == 400
    assert request(p, path="/health?challenge=" + "a" * 64)[0] == 400
    for path in ("/HEALTH", "/health/", "/./health", "/%68ealth", "/ingest/claude", "/approvals/x/decide"):
        assert request(p, path=path)[0] == 404, path
    assert request(p, path="//health")[0] == 400  # never normalised to /health
    assert request(p, "OPTIONS", "/wipe", sign=False)[0] == 405
    assert request(p, "DELETE", "/wipe")[0] == 405
    assert request(p, "GET", "/wipe")[0] == 405


# --- the stdlib's leaky defaults and malformed requests ------------------------------------------------------------------------
@pytest.mark.parametrize("line", [b"GARBAGE-CANARY-LINE\r\n\r\n", b"GET /x?CANARY HTTP/9.9\r\n\r\n",
                                  b"GET http://evil/CANARY HTTP/1.1\r\nHost: x\r\n\r\n", b"\x00\x01CANARY\r\n\r\n",
                                  b"GET /" + b"C" * 70000 + b" HTTP/1.1\r\n\r\n"])
def test_malformed_requests_get_a_fixed_body_and_nothing_is_echoed_or_logged(server, line, capsys):
    status, headers, body = raw(server.port, line)
    assert status is None or 400 <= status < 600
    assert b"CANARY" not in body and b"<html" not in body.lower()
    if status is not None:
        assert headers["content-type"] == ["application/json"] and "python" not in headers["server"][0].lower()
    captured = capsys.readouterr()
    assert "CANARY" not in captured.out + captured.err


# --- limits -------------------------------------------------------------------------------------------------------------------
def test_a_slow_client_is_cut_off_by_the_total_deadline(server):
    p = server.port
    started = time.monotonic()
    with socket.create_connection(("127.0.0.1", p), timeout=10) as sock:
        try:
            for ch in f"GET /health HTTP/1.1\r\nHost: 127.0.0.1:{p}\r\nX-Pad: {'a' * 40}\r\n\r\n".encode():
                sock.sendall(bytes([ch]))
                time.sleep(0.1)
            sock.recv(100)
        except OSError:
            pass
    assert time.monotonic() - started < channel.READ_DEADLINE_S + 4.5
    assert server.counters.snapshot()["rejected"].get("deadline", 0) >= 1


def test_connections_over_the_cap_are_closed_at_once(server, monkeypatch):
    p = server.port
    held = []
    try:
        for _ in range(channel.MAX_CONNECTIONS):
            sock = socket.create_connection(("127.0.0.1", p), timeout=5)
            sock.sendall(b"GET /health HTTP/1.1\r\n")  # never finishes the headers
            held.append(sock)
        started = time.monotonic()
        time.sleep(0.3)
        status, _, _ = request(p)
        assert status is None  # closed without an answer
        assert server.counters.snapshot()["dropped_connections"] >= 1
        # S5: the 16 idle sockets are STILL open: the slots must come back by the read deadline, not by the client
        answered = None
        while time.monotonic() - started < 2.5 and answered is None:
            answered = request(p)[0]
            if answered is None:
                time.sleep(0.1)
        assert answered == 200, "the slots did not come back within 2.5 s while the idle sockets stayed open"
    finally:
        for sock in held:
            sock.close()


def test_the_listener_is_loopback_only_and_exclusive(server):
    assert server.server_address[0] == "127.0.0.1"
    with pytest.raises(OSError):
        channel.ChannelServer(server.port, [])  # port taken: no fallback


# --- the secret file ----------------------------------------------------------------------------------------------------------
def test_the_secret_is_created_once_as_64_hex_and_reused(tmp_path):
    hardened = []
    key = channel.ensure_secret(tmp_path, token_source=lambda n: b"\x01" * n, harden_file=hardened.append, check=ok_check)
    assert key == b"\x01" * 32 and len(hardened) == 1 and hardened[0].name == "app-secret.tmp"
    assert (tmp_path / "app-secret").read_text(encoding="ascii") == "01" * 32 + "\n"
    again = channel.ensure_secret(tmp_path, token_source=lambda n: b"\x02" * n, harden_file=hardened.append, check=ok_check)
    assert again == key and len(hardened) == 1 and not (tmp_path / "app-secret.tmp").exists()


def test_a_stale_temp_file_does_not_block_creation(tmp_path):
    (tmp_path / "app-secret.tmp").write_text("half", encoding="ascii")
    assert len(channel.ensure_secret(tmp_path, harden_file=lambda p: None, check=ok_check)) == 32


def test_a_broad_secret_acl_refuses(tmp_path):
    def broad(path):
        raise winsec.NotPrivate("readable by another principal")
    with pytest.raises(channel.SecretError, match="secret file ACL"):
        channel.ensure_secret(tmp_path, harden_file=lambda p: None, check=broad)


@pytest.mark.parametrize("content", ["", "abc\n", "G" * 64, "a" * 63 + "\n", "a" * 65, "a" * 64 + "\n\n", "A" * 64])
def test_a_malformed_secret_refuses(tmp_path, content):
    (tmp_path / "app-secret").write_text(content, encoding="ascii")
    with pytest.raises(channel.SecretError, match="malformed"):
        channel.ensure_secret(tmp_path, harden_file=lambda p: None, check=ok_check)


@pytest.mark.parametrize("name", ["app-secret", "ingest-token"])
def test_the_demo_key_is_refused_as_a_secret(tmp_path, name):
    """A8 (security review L2): the published demo key must never sign /wipe or /shutdown, nor post hooks."""
    (tmp_path / name).write_bytes(channel.DEMO_KEY.hex().encode() + b"\n")
    with pytest.raises(channel.SecretError, match="demo key"):
        channel.ensure_secret(tmp_path, harden_file=lambda p: None, check=ok_check, name=name)
    from core.agents import api
    assert api.DEMO_KEY is channel.DEMO_KEY


@pytest.mark.skipif(not hasattr(winsec, "read_security"), reason="Windows only")
def test_the_real_secret_file_is_private(tmp_path):
    folder = tmp_path / "mc"
    folder.mkdir()
    winsec.harden_dir(folder)
    channel.ensure_secret(folder)
    winsec.check_private(folder / "app-secret")
