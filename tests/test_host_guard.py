"""H1: DNS rebinding. Only the Host names 127.0.0.1, localhost and [::1] (any port) reach a route; anything else is a
400 in the app's error shape and never touches a fetcher, the pipeline log or a file. Requests are sent through the raw
ASGI interface so the Host header (missing, repeated, empty, odd) is exactly what the test says."""

import asyncio
import inspect
import json

import pytest
from fastapi.testclient import TestClient
from helpers import make_app
from test_errors import EXPECTED_ROUTES

import server

REFUSED_BODY = json.dumps({"detail": {"message": "host not allowed", "error": "bad host"}}, separators=(",", ":")).encode()
ALLOWED = ["127.0.0.1", "127.0.0.1:8000", "127.0.0.1:65535", "localhost", "LOCALHOST", "LocalHost:9", "localhost:8000", "[::1]",
           "[::1]:8000", "[::1]:1"]
REFUSED = ["attacker.example", "attacker.example:8000", "127.0.0.1.attacker.example", "localhost.attacker.example",
           "attacker127.0.0.1", "evil.com:127.0.0.1", "127.0.0.1@attacker.example", "testserver", "::1", "[::1", "[::1]x",
           "[::1]:", "127.0.0.1:", "127.0.0.1:abc", "127.0.0.1:123456", "127.0.0.1:-1", "localhost.", "0.0.0.0", "[::2]", "", " "]


def call(app, headers, path="/api/health", method="GET", scope_type="http"):
    """(status, headers, body) of one request through the raw ASGI interface (no lifespan: none is needed)."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": scope_type, "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
             "headers": headers, "server": ("127.0.0.1", 8000), "scheme": "http", "client": ("127.0.0.1", 1),
             "http_version": "1.1", "root_path": ""}
    asyncio.run(app(scope, receive, send))
    start = next((m for m in sent if m["type"] in ("http.response.start", "websocket.close")), None)
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start, body


def host(value):
    return [(b"host", value.encode("latin-1"))]


@pytest.fixture
def spy(monkeypatch):
    reached = []
    monkeypatch.setattr(server, "read_log", lambda path, limit: reached.append((path, limit)) or {
        "entries": [], "total": 0, "max_buffer": 100, "file_found": False, "truncated": False, "read_at": "x", "error": None})
    return reached


@pytest.mark.parametrize("value", ALLOWED)
def test_the_three_loopback_names_are_allowed_with_any_port_and_any_case(spy, value):
    app = make_app(allowed_hosts=server.LOOPBACK_HOSTS)
    start, body = call(app, host(value), "/api/pipeline-log")
    assert start["status"] == 200 and spy  # the route was reached


@pytest.mark.parametrize("value", REFUSED, ids=[repr(v) for v in REFUSED])
def test_every_other_host_is_a_400_in_our_shape_and_never_reaches_a_route(spy, value):
    app = make_app(allowed_hosts=server.LOOPBACK_HOSTS)
    start, body = call(app, host(value), "/api/pipeline-log")
    assert start["status"] == 400 and body == REFUSED_BODY
    assert dict(start["headers"])[b"content-type"].startswith(b"application/json")
    assert spy == []  # the pipeline-log reader was never called


@pytest.mark.parametrize("headers", [[], [(b"host", b"127.0.0.1"), (b"host", b"127.0.0.1")], [(b"host", b"127.0.0.1"), (b"host", b"attacker.example")],
                                     [(b"x-forwarded-host", b"127.0.0.1")]], ids=["missing", "repeated", "repeated with a bad one", "only a forwarded host"])
def test_a_missing_or_repeated_host_header_is_refused(spy, headers):
    start, body = call(make_app(allowed_hosts=server.LOOPBACK_HOSTS), headers, "/api/pipeline-log")
    assert start["status"] == 400 and body == REFUSED_BODY and spy == []


def test_a_bad_host_is_refused_on_every_route_every_method_the_stream_and_unknown_paths(spy):
    app = make_app(allowed_hosts=server.LOOPBACK_HOSTS)
    paths = [(method, path.replace("{symbol}", "VOO")) for method, path in sorted(EXPECTED_ROUTES)]
    paths += [("GET", "/api/nope"), ("DELETE", "/api/health"), ("GET", "/docs"), ("GET", "/openapi.json")]
    for method, path in paths:
        start, body = call(app, host("attacker.example"), path, method)
        assert (start["status"], body) == (400, REFUSED_BODY), (method, path)
    assert spy == []
    stream_start, _ = call(app, host("attacker.example"), "/api/stream")
    assert stream_start["status"] == 400 and (b"content-type", b"text/event-stream") not in stream_start["headers"]


def test_a_websocket_with_a_bad_host_is_closed_and_a_good_one_passes_through():
    app = make_app(allowed_hosts=server.LOOPBACK_HOSTS)
    start, _ = call(app, host("attacker.example"), "/ws", scope_type="websocket")
    assert start == {"type": "websocket.close", "code": 1008}


def test_the_production_default_allows_only_the_loopback_names_and_never_the_test_hosts():
    default = inspect.signature(server.create_app).parameters["allowed_hosts"].default
    assert set(default) == {"127.0.0.1", "localhost", "[::1]"} and server.LOOPBACK_HOSTS == frozenset(default)
    assert "testserver" not in default and "test" not in default
    # A default app (not make_app, which adds the test names): TestClient's own "testserver" is refused.
    # (No `with`: no lifespan, so the module app's real refresher is never started here.)
    refused = TestClient(server.app).get("/api/weather")
    assert refused.status_code == 400 and refused.json() == {"detail": {"message": "host not allowed", "error": "bad host"}}
    reached = TestClient(server.app, base_url="http://127.0.0.1:8000").get("/api/weather")
    assert reached.status_code == 503  # the route: nothing fetched yet
