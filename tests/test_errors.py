"""P4: every error response has the shape {detail: {message, error}}, and our own errors did not change at all.
Also the route inventory: a route cannot be added or removed without updating the list below (and plan section 5)."""

import json

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from helpers import make_app

import server
from core.deadlines import DeadlinesUnreadable

EXPECTED_ROUTES = {
    ("GET", "/api/health"),
    ("GET", "/api/weather"), ("POST", "/api/weather/refresh"),
    ("GET", "/api/finance"), ("POST", "/api/finance/refresh"), ("GET", "/api/finance/{symbol}"),
    ("GET", "/api/hn"), ("POST", "/api/hn/refresh"),
    ("GET", "/api/news"), ("POST", "/api/news/refresh"),
    ("GET", "/api/system"),
    ("GET", "/api/projects"),  # widget improvements P0 (/api/gcp-usage was removed in W0)
    ("GET", "/api/stage-progress"),  # widget improvements W4 (wi-e)
    ("GET", "/api/test-health"),  # widget improvements wi-d (W3)
    ("GET", "/api/git"), ("POST", "/api/git/refresh"),  # widget improvements W2 (wi-c)
    ("GET", "/api/pipeline-log"),
    ("GET", "/api/stream"),
    ("GET", "/api/deadlines"), ("GET", "/api/deadlines/archive"),
    ("POST", "/api/deadlines/{task_id}/complete"), ("POST", "/api/deadlines/{task_id}/uncomplete"),
    ("POST", "/api/deadlines"), ("PUT", "/api/deadlines/{task_id}"), ("DELETE", "/api/deadlines/{task_id}"),  # wi-b
    ("GET", "/api/layouts"), ("PUT", "/api/layouts"),
    ("GET", "/api/widget-settings"), ("PUT", "/api/widget-settings/{widget}"), ("GET", "/api/geocode"),
    # stage 3 A3: the agents API (signed; 503 without the app secret) and its notices stream
    ("GET", "/api/agents/live"), ("GET", "/api/agents/attention"), ("GET", "/api/agents/usage"),
    ("GET", "/api/agents/health"), ("POST", "/api/agents/wipe"), ("GET", "/api/agents/projects"),
    ("POST", "/api/agents/settings"), ("POST", "/api/agents/stream-ticket"),
    ("GET", "/api/agents/stream"),
    # stage 3 A7: the collector's start-at-logon switch (signed)
    ("GET", "/api/agents/autostart"), ("POST", "/api/agents/autostart"),
    # stage 4 B6a: one run's detail (signed)
    ("GET", "/api/agents/run"),
    # stage 4 B7: the launcher (signed; prepare/commit/stop/settings are forwarded to the collector)
    ("GET", "/api/agents/launches"), ("POST", "/api/agents/launch/prepare"), ("POST", "/api/agents/launch/commit"),
    ("POST", "/api/agents/launch/stop"), ("POST", "/api/agents/launch/settings"),
    # stage 4 B8a: the launch dialog's options, and a Hello-approved settings change (signed; forwarded)
    ("POST", "/api/agents/launch/options"), ("POST", "/api/agents/launch/settings/prepare"),
    ("POST", "/api/agents/launch/settings/commit"),
    # stage 4 B8c: dismiss open launch requests (signed; forwarded)
    ("POST", "/api/agents/launch/requests/dismiss"),
    # stage 4 B1: the presence proof (signed; remove needs a Hello signature at the collector)
    ("GET", "/api/agents/presence"), ("POST", "/api/agents/presence/challenge"),
    ("POST", "/api/agents/presence/enrol"), ("POST", "/api/agents/presence/remove"),
    # stage 4 HC-lag: the webview's change-notice counters (signed; counts only)
    ("POST", "/api/agents/diag"),
    # stage 4 B8b: the datasets the kept scores name (signed; ids at privacy off only)
    ("GET", "/api/agents/datasets"),
    # stage 5.1 C5b: the improvement loops (signed; forwarded to the collector's loop wiring)
    ("GET", "/api/agents/loops"), ("GET", "/api/agents/loops/{run_id}"), ("POST", "/api/agents/loops/options"),
    ("POST", "/api/agents/loops/pin"), ("POST", "/api/agents/loops/prepare"), ("POST", "/api/agents/loops/commit"),
    ("POST", "/api/agents/loops/card/prepare"), ("POST", "/api/agents/loops/card/commit"), ("POST", "/api/agents/loops/stop"),
    # stage 5.2 D1: the lineage and timeline read routes (numbers, hashes and labels only)
    ("POST", "/api/agents/loops/lineage"), ("POST", "/api/agents/loops/timeline"),
    # stage 5.2 D3: the promotion moves (go-live, revert, shadow start; each its own Hello purpose) and ending a shadow
    ("POST", "/api/agents/loops/promote/prepare"), ("POST", "/api/agents/loops/promote/commit"),
    ("POST", "/api/agents/loops/shadow/stop"),
    # stage 5.2 D4: what the user did next after a piece of advice (signed; a fixed word, no Hello)
    ("POST", "/api/agents/loops/next-action"),
    ("POST", "/api/agents/loops/ab/prepare"),  # 5.2 D5: A/B
    ("POST", "/api/agents/loops/ab/commit"),
    ("POST", "/api/agents/loops/ab/stop"),
}
DOCS_ROUTES = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}


def compact(body) -> bytes:
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()


def test_the_route_inventory_is_exactly_the_expected_list():
    actual = {(method, route.path) for route in make_app().routes if isinstance(route, APIRoute)
              for method in route.methods if route.path not in DOCS_ROUTES}
    assert actual == EXPECTED_ROUTES  # (a new route: add it here, and to plan section 5)


ERRORS = [
    ("GET", "/api/nope", 404, "Not Found", "not found", None),
    ("GET", "/", 404, "Not Found", "not found", None),
    ("GET", "/api/gcp-usage", 404, "Not Found", "not found", None),  # removed in widget improvements W0: an ordinary 404
    ("POST", "/api/gcp-usage/refresh", 404, "Not Found", "not found", None),
    ("POST", "/api/system/refresh", 404, "Not Found", "not found", None),
    ("POST", "/api/weather", 405, "Method Not Allowed", "method not allowed", "GET"),
    ("DELETE", "/api/health", 405, "Method Not Allowed", "method not allowed", "GET"),
    ("GET", "/api/weather/refresh", 405, "Method Not Allowed", "method not allowed", "POST"),
    ("POST", "/api/stream", 405, "Method Not Allowed", "method not allowed", "GET"),
    ("GET", "/api/pipeline-log?limit=abc", 422, "invalid request", "invalid query.limit", None),
    ("GET", "/api/pipeline-log?limit=1.5", 422, "invalid request", "invalid query.limit", None),
]


@pytest.mark.parametrize("method, url, status, message, error, allow", ERRORS, ids=[f"{m} {u}" for m, u, *_ in ERRORS])
def test_framework_errors_have_the_detail_message_error_shape_with_the_same_status_and_the_allow_header(method, url, status, message, error, allow):
    with TestClient(make_app()) as client:
        response = client.request(method, url)
    assert response.status_code == status
    assert response.json() == {"detail": {"message": message, "error": error}}
    assert response.headers["content-type"].startswith("application/json")
    if allow:
        assert allow in response.headers["allow"]  # the 405's Allow header is kept
    else:
        assert "allow" not in response.headers


@pytest.mark.parametrize("value", ["<script>alert(1)</script>", "SECRET-VALUE-12345", "x%00%0d%0ainjected", "a" * 500])
def test_a_rejected_value_is_never_echoed_back(value):
    with TestClient(make_app()) as client:
        response = client.get("/api/pipeline-log", params={"limit": value})
    assert response.status_code == 422 and response.json() == {"detail": {"message": "invalid request", "error": "invalid query.limit"}}
    assert value not in response.text and "SECRET" not in response.text and "script" not in response.text


def test_our_own_error_bodies_are_byte_identical_to_what_they_always_were(monkeypatch):
    def unreadable(path, now):
        raise DeadlinesUnreadable("PermissionError")

    monkeypatch.setattr(server, "read_deadlines", unreadable)
    app = make_app()
    cases = [
        ("/api/weather", 503, {"detail": {"message": "weather not available yet", "error": None}}),
        ("/api/finance", 503, {"detail": {"message": "finance not available yet", "error": None}}),
        ("/api/hn", 503, {"detail": {"message": "hacker news not available yet", "error": None}}),
        ("/api/news", 503, {"detail": {"message": "news not available yet", "error": None}}),
        ("/api/system", 503, {"detail": {"message": "system stats not available yet", "error": None}}),
        ("/api/finance/XYZ", 404, {"detail": {"message": "unknown symbol: XYZ", "error": None}}),
        ("/api/finance/VOO", 503, {"detail": {"message": "finance not available yet", "error": None}}),
        ("/api/deadlines", 503, {"detail": {"message": "deadlines unreadable", "error": "PermissionError"}}),
    ]
    with TestClient(app) as client:
        for path, status, body in cases:
            response = client.get(path)
            assert (response.status_code, response.content) == (status, compact(body)), path
        app.state.hub.close()
        closed = client.get("/api/stream")
    assert (closed.status_code, closed.content) == (503, compact({"detail": {"message": "stream closed", "error": None}}))


def test_the_handler_converts_other_framework_style_errors_and_passes_conforming_dicts_through():
    app = make_app()

    def raiser(status, detail, headers=None):
        def route():
            raise HTTPException(status_code=status, detail=detail, headers=headers)
        return route

    def typed(n: int):
        return {"n": n}

    app.add_api_route("/t/string", raiser(401, "go away"))
    app.add_api_route("/t/teapot", raiser(418, "short and stout", {"X-Tea": "pot"}))
    app.add_api_route("/t/partial", raiser(400, {"message": "only a message"}))
    app.add_api_route("/t/conforming", raiser(409, {"message": "taken", "error": "id 7", "extra": [1]}))
    app.add_api_route("/t/nobody", raiser(304, ""))
    app.add_api_route("/t/reset", raiser(205, ""))
    app.add_api_route("/t/int/{n}", typed)
    with TestClient(app) as client:
        assert client.get("/t/string").json() == {"detail": {"message": "go away", "error": "http 401"}}
        teapot = client.get("/t/teapot")
        assert teapot.status_code == 418 and teapot.headers["x-tea"] == "pot"
        assert teapot.json() == {"detail": {"message": "short and stout", "error": "http 418"}}
        assert client.get("/t/partial").json() == {"detail": {"message": "error", "error": "http 400"}}
        conforming = client.get("/t/conforming")
        assert (conforming.status_code, conforming.content) == (409, compact({"detail": {"message": "taken", "error": "id 7", "extra": [1]}}))
        nobody = client.get("/t/nobody")
        assert nobody.status_code == 304 and nobody.content == b""
        reset = client.get("/t/reset")  # 205 carries no body either, as FastAPI's own check has it
        assert reset.status_code == 205 and reset.content == b""
        invalid = client.get("/t/int/not-a-number")
        assert invalid.status_code == 422 and invalid.json() == {"detail": {"message": "invalid request", "error": "invalid path.n"}}
        assert "not-a-number" not in invalid.text


def test_a_client_chosen_name_in_the_error_location_is_not_echoed_either():
    app = make_app()

    def takes_a_dict(body: dict[str, int]):
        return body

    app.add_api_route("/t/body", takes_a_dict, methods=["POST"])
    with TestClient(app) as client:
        response = client.post("/t/body", json={"evil <name>": "not an int"})
    assert response.status_code == 422
    assert response.json() == {"detail": {"message": "invalid request", "error": "invalid body"}}
    assert "evil" not in response.text and "not an int" not in response.text


def test_an_unhandled_exception_is_a_500_in_our_shape_with_the_exception_type_and_never_its_text():
    app = make_app()

    def boom():
        raise RuntimeError("secret value 12345 at C:\\private\\path")

    app.add_api_route("/t/boom", boom)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/t/boom")
    assert response.status_code == 500 and response.headers["content-type"].startswith("application/json")
    assert response.json() == {"detail": {"message": "internal error", "error": "RuntimeError"}}
    assert "secret" not in response.text and "private" not in response.text and "12345" not in response.text


def test_more_of_our_own_error_bodies_with_real_reasons_are_byte_identical(monkeypatch):
    from core.deadlines import DeadlinesUnreadable
    from core.finance import TRACKED
    from core.errors import SourceUnavailable
    from helpers import Script, finance_result

    def unreadable(path):
        raise DeadlinesUnreadable("PermissionError")

    monkeypatch.setattr(server, "read_archive", unreadable)
    partial = finance_result({"VOO": 600.0}, errors={"SCHD": "no data"})
    app = make_app(news=Script(SourceUnavailable("HTTP 403")), finance=Script(partial))
    with TestClient(app) as client:
        import asyncio

        asyncio.run(app.state.refresher.refresh("news"))
        asyncio.run(app.state.refresher.refresh("finance"))
        cases = [
            ("/api/news", 503, {"detail": {"message": "news not available yet", "error": "HTTP 403"}}),
            ("/api/finance/SCHD", 503, {"detail": {"message": "SCHD not available yet", "error": "no data"}}),
            ("/api/deadlines/archive", 503, {"detail": {"message": "deadlines unreadable", "error": "PermissionError"}}),
        ]
        assert "SCHD" in TRACKED
        for path, status, body in cases:
            response = client.get(path)
            assert (response.status_code, response.content) == (status, compact(body)), path
