"""F0: the Origin check and CORS. The Host check stops DNS rebinding, but any web page can still SEND a POST to
127.0.0.1 with a valid Host (a "simple" cross-site request): a request that carries an Origin which is not on the
allowlist is a 403 in the app's error shape before any route runs, /api/stream included. A request with no Origin
(curl, tests) passes. Requests go through the raw ASGI interface so the headers (repeated, empty, non-ASCII) are exactly
what the test says; CORS (preflight, response headers) goes through TestClient.
"""

import asyncio
import json
import runpy

import pytest
from fastapi.testclient import TestClient
from helpers import ROOT, make_app

import server

REFUSED_BODY = json.dumps({"detail": {"message": "origin not allowed", "error": "bad origin"}}, separators=(",", ":")).encode()
TAURI = "http://tauri.localhost"
ROUTES = [("GET", "/api/pipeline-log"), ("POST", "/api/weather/refresh"), ("GET", "/api/stream")]


def drive(app, headers, path, method="GET", until=None):
    """(status, response headers, body) through the raw ASGI interface. A stream is read for its status and headers only,
    or, with `until`, until its body contains that text."""
    sent = []
    started = asyncio.Event()
    seen = asyncio.Event()
    disconnected = asyncio.Event()

    async def receive():
        if path == "/api/stream":  # a GET has no body; a stream then waits for the client to go away
            await disconnected.wait()
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.start":
            started.set()
        if until and until in b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8", "replace"):
            seen.set()

    scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"", "headers": headers,
             "server": ("127.0.0.1", 8000), "scheme": "http", "client": ("127.0.0.1", 1), "http_version": "1.1", "root_path": ""}

    async def go():
        task = asyncio.ensure_future(app(scope, receive, send))
        if path == "/api/stream":
            await asyncio.wait_for((seen if until else started).wait(), 10)
            disconnected.set()
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(go(), 20))
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], dict(start["headers"]), b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def hdrs(*origins, host=b"127.0.0.1", extra=()):
    return [(b"host", host)] + [(b"origin", o if isinstance(o, bytes) else o.encode("latin-1")) for o in origins] + list(extra)


OK, NO = 200, 403
CASES = [
    ((), OK, "no Origin header (curl, tests)"),
    ((TAURI,), OK, "the Tauri origin on Windows"),
    (("tauri://localhost",), OK, "the Tauri origin on macOS / Linux"),
    (("HTTP://TAURI.LOCALHOST",), NO, "an allowed origin in upper case (compared exactly, as CORS does; browsers send lower case)"),
    (("Tauri://LocalHost",), NO, "mixed case"),
    (("http://evil.example",), NO, "an unknown origin"),
    (("http://127.0.0.1:8000",), NO, "the server's own address is not special"),
    (("http://localhost:5173",), NO, "a dev origin is not in the default allowlist"),
    (("null",), NO, "null (a sandboxed page or a file)"),
    ((b"",), NO, "an empty value"),
    ((TAURI, TAURI), NO, "two Origin headers, both allowed"),
    ((TAURI, "http://evil.example"), NO, "two Origin headers, one bad"),
    ((b"http://t\xe4uri.localhost",), NO, "a non-ASCII value"),
    ((TAURI + "/",), NO, "a trailing slash"),
    ((TAURI + "/index.html",), NO, "a path"),
    ((TAURI + ":80",), NO, "a port"),
    (("https://tauri.localhost",), NO, "the wrong scheme"),
    ((" " + TAURI,), NO, "a leading space"),
    (("http://tauri.localhost.evil.example",), NO, "a longer host"),
    (("http://evil.tauri.localhost",), NO, "a subdomain"),
    (("*",), NO, "a wildcard"),
]


@pytest.mark.parametrize("origins, expected, label", CASES, ids=[c[2] for c in CASES])
def test_the_origin_table_on_a_get_route_a_post_refresh_route_and_the_stream(origins, expected, label):
    app = make_app()
    for method, path in ROUTES:
        status, headers, body = drive(app, hdrs(*origins), path, method)
        assert status == expected, (method, path)
        if expected == NO:
            assert body == REFUSED_BODY and headers[b"content-type"].startswith(b"application/json")
            assert b"text/event-stream" not in headers.values()  # a refused stream is a plain JSON 403, not an event stream
        elif path == "/api/stream":
            assert headers[b"content-type"].startswith(b"text/event-stream") and headers[b"cache-control"] == b"no-cache"


def test_a_refusal_is_the_one_error_shape_never_echoes_the_origin_and_logs_nothing(caplog, capfd):
    evil = "http://evil-origin.example:4321"
    caplog.set_level(0)
    status, headers, body = drive(make_app(), hdrs(evil), "/api/weather/refresh", "POST")
    assert (status, body) == (403, REFUSED_BODY)
    for text in (b"evil-origin", b"4321"):
        assert text not in body and all(text not in key + value for key, value in headers.items())
    assert [r for r in caplog.records if r.name != "asyncio"] == [] and capfd.readouterr().err == ""  # no log line at all: a hostile page could flood the log


def test_a_refused_post_never_runs_the_refresh():
    calls = []
    app = make_app(weather=lambda: calls.append(1) or {"temperature": 1.0, "windspeed": 1.0, "condition_text": "X", "weathercode": 0, "source": "X"})
    assert drive(app, hdrs("http://evil.example"), "/api/weather/refresh", "POST")[0] == 403
    assert calls == []
    assert drive(app, hdrs(TAURI), "/api/weather/refresh", "POST")[0] == 200 and calls == [1]  # the same request from Tauri does run


def test_the_host_check_runs_before_the_origin_check():
    app = make_app(allowed_hosts=server.LOOPBACK_HOSTS)
    for origin in (TAURI, "http://evil.example"):  # a bad Host is a 400 whatever the Origin is
        status, _, body = drive(app, hdrs(origin, host=b"attacker.example"), "/api/pipeline-log")
        assert (status, json.loads(body)["detail"]["error"]) == (400, "bad host")
    assert drive(app, hdrs("http://evil.example"), "/api/pipeline-log")[0] == 403  # a good Host with a bad Origin
    assert drive(app, hdrs(TAURI), "/api/pipeline-log")[0] == 200


def test_the_middleware_order_is_host_then_origin_then_cors_and_nothing_buffers_the_stream():
    names = [middleware.cls.__name__ for middleware in make_app().user_middleware]
    assert names == ["HostGuard", "OriginGuard", "JsonCORSMiddleware"]  # outermost first; no GZip or other buffering middleware


@pytest.mark.parametrize("origin", [TAURI, "tauri://localhost"])
def test_a_preflight_from_an_allowed_origin_gets_the_cors_headers_and_from_another_origin_a_403(origin):
    client = TestClient(make_app())
    ask = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
    allowed = client.options("/api/weather/refresh", headers={"Origin": origin, **ask})
    assert allowed.status_code == 200 and allowed.headers["access-control-allow-origin"] == origin
    assert {"GET", "POST"} <= set(allowed.headers["access-control-allow-methods"].replace(" ", "").split(","))
    # wi-b: DELETE is allowed for removing a deadline (its preflight is tested in test_deadlines_edit.py)
    assert "DELETE" in allowed.headers["access-control-allow-methods"] and allowed.headers["access-control-max-age"] == "600"
    assert "PATCH" not in allowed.headers["access-control-allow-methods"]
    assert "content-type" in allowed.headers["access-control-allow-headers"].lower()
    assert "access-control-allow-credentials" not in allowed.headers
    refused = client.options("/api/weather/refresh", headers={"Origin": "http://evil.example", **ask})
    assert refused.status_code == 403 and refused.json() == json.loads(REFUSED_BODY)
    assert not any(name.startswith("access-control") for name in refused.headers)
    for extra in ({"Access-Control-Request-Method": "PATCH"},  # a refused preflight (wi-b: DELETE is allowed now) is the one error shape, not Starlette's plain text
                  {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-evil"}):
        wrong = client.options("/api/weather/refresh", headers={"Origin": origin, **extra})
        assert wrong.status_code == 400 and wrong.headers["content-type"].startswith("application/json")
        assert wrong.json() == {"detail": {"message": "cors preflight refused", "error": "bad preflight"}}
    # F1: EventSource sends Last-Event-ID on a reconnect (the stream has `id:` lines), which is not CORS-safelisted
    reconnect = client.options("/api/stream", headers={"Origin": origin, "Access-Control-Request-Method": "GET",
                                                       "Access-Control-Request-Headers": "last-event-id"})
    assert reconnect.status_code == 200 and reconnect.headers["access-control-allow-origin"] == origin
    assert "last-event-id" in reconnect.headers["access-control-allow-headers"].lower()


def test_a_normal_get_from_an_allowed_origin_carries_the_allow_origin_header_and_one_without_does_not():
    client = TestClient(make_app())
    assert client.get("/api/health", headers={"Origin": TAURI}).headers["access-control-allow-origin"] == TAURI
    assert "access-control-allow-origin" not in client.get("/api/health").headers
    assert "access-control-allow-credentials" not in client.get("/api/health", headers={"Origin": TAURI}).headers


def test_create_app_takes_the_allowlist_exactly_and_the_default_ignores_the_dev_origin_variable(monkeypatch):
    monkeypatch.setenv("DASHBOARD_DEV_ORIGINS", "http://localhost:5173")
    assert server.DEFAULT_ALLOWED_ORIGINS == frozenset({TAURI, "tauri://localhost"})
    assert drive(make_app(), hdrs("http://localhost:5173"), "/api/pipeline-log")[0] == 403  # create_app's default: never dev origins
    custom = make_app(allowed_origins={"http://localhost:5173"})
    assert drive(custom, hdrs("http://localhost:5173"), "/api/pipeline-log")[0] == 200
    assert drive(custom, hdrs(TAURI), "/api/pipeline-log")[0] == 403  # exactly the given list


def test_python_server_py_adds_the_dev_origins_to_the_one_app_it_serves(monkeypatch):
    served = []
    monkeypatch.setattr("uvicorn.run", lambda application, **kwargs: served.append(application))
    monkeypatch.setattr("sys.argv", ["server.py"])
    monkeypatch.setenv("DASHBOARD_DEV_ORIGINS", "http://localhost:5173, http://127.0.0.1:5174")
    runpy.run_path(str(ROOT / "server.py"), run_name="__main__")
    ((application),) = served
    client = TestClient(application, base_url="http://127.0.0.1:8000")
    for origin in ("http://localhost:5173", "http://127.0.0.1:5174", TAURI):
        assert client.get("/api/weather", headers={"Origin": origin}).status_code == 503  # past both guards, into the route
    assert client.get("/api/weather", headers={"Origin": "http://localhost:5175"}).status_code == 403
    # imported as a module (`uvicorn server:app`, tests) the same file never reads the variable: dev origins are `python server.py` only
    imported = TestClient(runpy.run_path(str(ROOT / "server.py"), run_name="server_imported")["app"], base_url="http://127.0.0.1:8000")
    assert imported.get("/api/weather", headers={"Origin": "http://localhost:5173"}).status_code == 403
    assert imported.get("/api/weather", headers={"Origin": TAURI}).status_code == 503


DEV_OK = [
    (None, set()), ("", set()), ("   ", set()),
    ("http://localhost:5173", {"http://localhost:5173"}),
    ("http://127.0.0.1:1", {"http://127.0.0.1:1"}), ("http://localhost:65535", {"http://localhost:65535"}),
    ("http://localhost:5173\n", {"http://localhost:5173"}),
    (" http://localhost:5173 , http://127.0.0.1:5174 ,http://localhost:5173", {"http://localhost:5173", "http://127.0.0.1:5174"}),
]
DEV_BAD = ["https://localhost:5173", "http://example.com:5173", "http://localhost", "http://localhost:", "http://localhost:0",
           "http://localhost:65536", "http://localhost:123456", "http://localhost:5173/", "http://localhost:5173/app", "*",
           "http://localhost:5173,", ",", "http://localhost:5173,https://evil.example", "http://0.0.0.0:5173", "http://[::1]:5173",
           "HTTP://LOCALHOST:5173", "http://localhost:٥١٧٣", "http://localhost:5173\n:1", "http://user@localhost:5173"]


@pytest.mark.parametrize("raw, expected", DEV_OK, ids=[repr(r) for r, _ in DEV_OK])
def test_dev_origins_from_env_accepts_localhost_and_loopback_origins(monkeypatch, raw, expected):
    monkeypatch.delenv("DASHBOARD_DEV_ORIGINS", raising=False)
    if raw is not None:
        monkeypatch.setenv("DASHBOARD_DEV_ORIGINS", raw)
    assert server.dev_origins_from_env() == frozenset(expected)


@pytest.mark.parametrize("raw", DEV_BAD, ids=[repr(r) for r in DEV_BAD])
def test_dev_origins_from_env_exits_with_a_message_and_does_not_echo_the_value(monkeypatch, raw):
    monkeypatch.setenv("DASHBOARD_DEV_ORIGINS", raw)
    with pytest.raises(SystemExit) as exited:
        server.dev_origins_from_env()
    message = str(exited.value.code)
    assert "DASHBOARD_DEV_ORIGINS" in message and "http://localhost:<port>" in message and "evil" not in message


def test_an_invalid_dev_origin_stops_python_server_py_at_start_with_no_traceback(monkeypatch, capsys):
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: pytest.fail("the server must not start"))
    monkeypatch.setattr("sys.argv", ["server.py"])
    monkeypatch.setenv("DASHBOARD_DEV_ORIGINS", "https://evil.example")
    with pytest.raises(SystemExit) as exited:
        runpy.run_path(str(ROOT / "server.py"), run_name="__main__")
    assert "DASHBOARD_DEV_ORIGINS" in str(exited.value.code)


def test_the_origin_guard_leaves_other_scope_types_alone():
    reached = []

    async def inner(scope, receive, send):
        reached.append(scope["type"])

    guard = server.OriginGuard(inner, [TAURI])
    asyncio.run(guard({"type": "lifespan", "headers": [(b"origin", b"http://evil.example")]}, None, None))
    assert reached == ["lifespan"]


def test_a_stream_reconnect_with_last_event_id_gets_the_snapshot_again_through_both_guards():
    from helpers import WEATHER_OK

    app = make_app()
    app.state.cache.set_success("weather", WEATHER_OK)
    headers = hdrs(TAURI, extra=[(b"last-event-id", b"999")])
    status, response_headers, body = drive(app, headers, "/api/stream", until="event: weather")
    assert status == 200 and b"event: weather\nid: 1\n" in body  # the header is ignored: a snapshot, not a resume from 999


FETCH_OK, FETCH_NO = 200, 403
SEC_FETCH = [  # (origins, Sec-Fetch-Site header values, expected, label)
    ((), [], FETCH_OK, "no Origin, no Sec-Fetch headers (curl, tests)"),
    ((), [b"same-origin"], FETCH_OK, "no Origin, same-origin"),
    ((), [b"none"], FETCH_OK, "no Origin, none (a typed URL)"),
    ((), [b"cross-site"], FETCH_NO, "no Origin, cross-site (an <img> or <script> on a web page)"),
    ((), [b"same-site"], FETCH_NO, "no Origin, same-site"),
    ((), [b"same-origin", b"same-origin"], FETCH_NO, "no Origin, repeated Sec-Fetch-Site"),
    ((), [b"same-origin", b"cross-site"], FETCH_NO, "no Origin, one good and one bad Sec-Fetch-Site"),
    ((), [b"banana"], FETCH_NO, "no Origin, an unknown Sec-Fetch-Site (fails closed)"),
    ((), [b""], FETCH_NO, "no Origin, an empty Sec-Fetch-Site"),
    ((), [b"Same-Origin"], FETCH_NO, "no Origin, odd case (browsers send lower case)"),
    ((), [b"same-origin\xe4"], FETCH_NO, "no Origin, a non-ASCII Sec-Fetch-Site"),
    ((TAURI,), [b"cross-site"], FETCH_OK, "an allowed Origin passes whatever Sec-Fetch-Site says (the Tauri webview is cross-site)"),
    ((TAURI,), [b"banana"], FETCH_OK, "an allowed Origin with a junk Sec-Fetch-Site"),
    (("http://evil.example",), [b"same-origin"], FETCH_NO, "a bad Origin is refused whatever Sec-Fetch-Site says"),
]


@pytest.mark.parametrize("origins, fetch_site, expected, label", SEC_FETCH, ids=[c[3] for c in SEC_FETCH])
def test_without_an_origin_a_cross_site_fetch_metadata_header_is_refused_on_a_get_the_deadlines_route_and_the_stream(
        origins, fetch_site, expected, label):
    app = make_app()
    extra = [(b"sec-fetch-site", value) for value in fetch_site]
    for path in ("/api/pipeline-log", "/api/deadlines", "/api/stream"):  # (the deadlines route prunes files when pruning is on)
        status, _, body = drive(app, hdrs(*origins, extra=extra), path)
        assert status == expected, path
        if expected == FETCH_NO:
            assert body == REFUSED_BODY
