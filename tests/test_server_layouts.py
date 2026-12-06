"""GET and PUT /api/layouts. Every layouts file is under tmp_path; the real dashboard-layouts.json is never touched."""

import json
import logging
import sys
from pathlib import Path

import children
import pytest
from _needs import needs_private_gitignore
from fastapi.testclient import TestClient
from helpers import make_app

import server
from core import layouts as lo

TAURI = "http://tauri.localhost"
ORIGIN = {"Origin": TAURI}
SECRET = "SE" "CRET-VALUE-9931"
EMPTY = {"version": 2, "active": None, "layouts": []}
ROOT = Path(server.__file__).parent


def doc(**over):
    base = {"version": 2, "active": "overview", "layouts": [{"id": "overview", "name": "Overview", "hint": "", "builtin": "overview", "items": [
        {"id": "system-1", "widget": "system", "x": 0, "y": 0, "w": 6, "h": 4}]}]}
    return {**base, **over}


def with_item(**over):
    value = doc()
    value["layouts"][0]["items"][0].update(over)
    return value


@pytest.fixture
def path(tmp_path):
    return tmp_path / "dashboard-layouts.json"


def put(client, body, headers=ORIGIN):
    return client.put("/api/layouts", content=body if isinstance(body, (bytes, str)) else json.dumps(body), headers=headers)


def compact(value) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def test_get_with_nothing_saved_is_the_empty_document(path):
    with TestClient(make_app(layouts_path=path)) as client:
        response = client.get("/api/layouts")
    assert response.status_code == 200 and response.json() == EMPTY and not path.exists()


def test_put_saves_returns_what_was_saved_and_get_reads_it_back(path):
    with TestClient(make_app(layouts_path=path)) as client:
        response = put(client, doc())
        assert response.status_code == 200 and response.json() == doc()
        assert client.get("/api/layouts").json() == doc()
    assert json.loads(path.read_text(encoding="utf-8")) == doc()


def test_a_new_app_loads_the_saved_layouts(path):
    with TestClient(make_app(layouts_path=path)) as client:
        put(client, doc())
    with TestClient(make_app(layouts_path=path)) as client:
        assert client.get("/api/layouts").json() == doc()


def test_the_default_app_in_tests_is_memory_only_and_never_the_real_file():
    assert server.LAYOUTS_FILE is None  # tests/conftest.py
    real = ROOT / "dashboard-layouts.json"
    before = real.read_bytes() if real.exists() else None
    with TestClient(make_app()) as client:  # no layouts_path: the default (None here)
        assert put(client, doc()).status_code == 200
        assert client.get("/api/layouts").json() == doc()
    assert (real.read_bytes() if real.exists() else None) == before


def test_put_replaces_the_whole_document(path):
    with TestClient(make_app(layouts_path=path)) as client:
        put(client, doc())
        put(client, doc(active=None, layouts=[]))
        assert client.get("/api/layouts").json() == EMPTY


# --- Origin ------------------------------------------------------------------------------------------------------------

def test_put_without_an_origin_is_403_and_changes_nothing(path):
    with TestClient(make_app(layouts_path=path)) as client:
        response = client.put("/api/layouts", content=json.dumps(doc()))
        assert response.status_code == 403 and response.json() == {"detail": {"message": "origin required", "error": "no origin"}}
        assert client.get("/api/layouts").json() == EMPTY
    assert not path.exists()


@pytest.mark.parametrize("origin", ["http://evil.example", "http://tauri.localhost.evil.example", "null", "http://tauri.localhost/"])
def test_put_from_a_foreign_origin_is_403_and_the_value_is_not_echoed(path, origin):
    with TestClient(make_app(layouts_path=path)) as client:
        response = put(client, doc(), headers={"Origin": origin})
    assert response.status_code == 403 and origin not in response.text and not path.exists()


def test_put_with_two_origin_headers_is_403(path):
    with TestClient(make_app(layouts_path=path)) as client:
        response = client.put("/api/layouts", content=json.dumps(doc()), headers=[("Origin", TAURI), ("Origin", TAURI)])
    assert response.status_code == 403 and not path.exists()


def test_get_works_without_an_origin_and_is_refused_from_a_foreign_one(path):
    with TestClient(make_app(layouts_path=path)) as client:
        assert client.get("/api/layouts").status_code == 200
        assert client.get("/api/layouts", headers={"Origin": "http://evil.example"}).status_code == 403
        assert client.get("/api/layouts", headers=ORIGIN).status_code == 200


def test_the_cors_preflight_allows_put_from_the_app(path):
    with TestClient(make_app(layouts_path=path)) as client:
        ok = client.options("/api/layouts", headers={"Origin": TAURI, "Access-Control-Request-Method": "PUT"})
    assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == TAURI


# --- 422 ---------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("body, error", [
    (with_item(w=99), "invalid layouts.items.w"),
    (doc(layouts=[{**doc()["layouts"][0], "name": ""}]), "invalid layouts.name"),
    (doc(version=1), "invalid version"),
    (doc(active="NOT VALID"), "invalid active"),
    ({"version": 2}, "invalid active"),
    ([], "invalid body"),
])
def test_an_invalid_document_is_422_naming_only_the_field(path, body, error):
    with TestClient(make_app(layouts_path=path)) as client:
        response = put(client, body)
        after = client.get("/api/layouts").json()
    assert response.status_code == 422 and response.json() == {"detail": {"message": "invalid layouts", "error": error}}
    assert after == EMPTY and not path.exists()


def test_a_422_never_contains_the_submitted_values(path):
    body = doc(layouts=[{"id": SECRET.lower(), "name": SECRET, "hint": "", "items": [
        {"id": "a", "widget": SECRET, "x": 0, "y": 0, "w": 1, "h": 1, "settings": {"k": SECRET}}]}], active=SECRET)
    with TestClient(make_app(layouts_path=path)) as client:
        response = put(client, body)
    assert response.status_code == 422 and SECRET not in response.text and SECRET.lower() not in response.text


@pytest.mark.parametrize("raw", [b"", b"not json", b"\xff\xfe", b"{", b"null", b"[" * 100_000, b'{"a":' * 50_000])
def test_a_body_that_is_not_json_or_too_deeply_nested_is_422_not_500(path, raw):
    with TestClient(make_app(layouts_path=path)) as client:
        response = put(client, raw)
    assert response.status_code == 422 and response.json()["detail"]["message"] == "invalid layouts" and not path.exists()


def test_deeply_nested_settings_do_not_crash_the_server(path):
    nested = "[" * 3000 + "]" * 3000
    raw = ('{"version":2,"active":null,"layouts":[{"id":"a","name":"A","items":[{"id":"x-1","widget":"x","x":0,"y":0,"w":1,"h":1,'
           '"settings":{"deep":' + nested + '}}]}]}')
    with TestClient(make_app(layouts_path=path)) as client:
        response = put(client, raw)
        assert response.status_code in (200, 422)  # fine either way: it must not be a 500
        assert client.get("/api/health").status_code == 200


def test_the_body_limit_is_256_kb_by_bytes(path):
    base = {"version": 2, "active": None, "layouts": [{"id": "a", "name": "A", "hint": "", "items": [
        {"id": "x-1", "widget": "x", "x": 0, "y": 0, "w": 1, "h": 1, "settings": {"pad": ""}}]}]}
    size = len(compact(base))
    fits = json.loads(json.dumps(base))
    fits["layouts"][0]["items"][0]["settings"]["pad"] = "x" * (lo.MAX_BYTES - size)
    over = json.loads(json.dumps(base))
    over["layouts"][0]["items"][0]["settings"]["pad"] = "x" * (lo.MAX_BYTES - size + 1)
    with TestClient(make_app(layouts_path=path)) as client:
        too_big = put(client, compact(over))
        assert too_big.status_code == 422 and too_big.json() == {"detail": {"message": "invalid layouts", "error": "too large"}}
        assert client.get("/api/layouts").json() == EMPTY
        ok = put(client, compact(fits))
    assert ok.status_code == 200 and len(compact(fits)) == lo.MAX_BYTES


def test_a_padded_body_over_the_limit_is_422_too_large_before_it_is_parsed(path):
    padded = '{"version":2,"active":null,"layouts":[]}' + " " * lo.MAX_BYTES  # valid JSON, but the body is over the limit
    with TestClient(make_app(layouts_path=path)) as client:
        response = put(client, padded)
    assert response.status_code == 422 and response.json()["detail"]["error"] == "too large"


def test_nan_in_settings_is_422_and_nothing_is_saved_so_get_keeps_working(path):
    raw = ('{"version":2,"active":null,"layouts":[{"id":"a","name":"A","items":[{"id":"x-1","widget":"x","x":0,"y":0,"w":1,"h":1,'
           '"settings":{"k":NaN}}]}]}')
    with TestClient(make_app(layouts_path=path)) as client:
        response = put(client, raw)
        assert response.status_code == 422 and response.json()["detail"]["error"] == "invalid body"
        assert client.get("/api/layouts").json() == EMPTY
    assert not path.exists()


def test_a_declared_length_over_the_limit_is_refused(path):
    with TestClient(make_app(layouts_path=path)) as client:
        response = client.put("/api/layouts", content=b"x" * (lo.MAX_BYTES + 1), headers=ORIGIN)
    assert response.status_code == 422 and response.json()["detail"]["error"] == "too large"


def test_a_chunked_body_over_the_limit_is_refused_too(path):
    def chunks():  # no Content-Length: only the check on the body itself can catch it
        yield b" " * (lo.MAX_BYTES // 2 + 1)
        yield b" " * (lo.MAX_BYTES // 2 + 1)

    with TestClient(make_app(layouts_path=path)) as client:
        response = client.put("/api/layouts", content=chunks(), headers=ORIGIN)
    assert response.status_code == 422 and response.json()["detail"]["error"] == "too large"


def test_an_extra_key_the_client_chose_is_not_echoed(path):
    with TestClient(make_app(layouts_path=path)) as client:
        response = put(client, with_item(SecretToken_abc=1))
    assert response.status_code == 422 and "Secret" not in response.text
    assert response.json()["detail"]["error"] == "invalid layouts.items"


# --- 503 and logging ---------------------------------------------------------------------------------------------------

def test_an_unwritable_file_is_503_with_only_the_exception_type(tmp_path):
    app = make_app(layouts_path=tmp_path / "missing-folder" / "dashboard-layouts.json")
    with TestClient(app) as client:
        response = put(client, doc())
        after = client.get("/api/layouts").json()
    assert response.status_code == 503 and response.json() == {"detail": {"message": "layouts not writable", "error": "FileNotFoundError"}}
    assert after == EMPTY


def test_a_save_logs_no_values_and_no_path(path, caplog):
    body = doc()
    body["layouts"][0]["name"] = SECRET
    body["layouts"][0]["items"][0]["settings"] = {"k": SECRET}
    with caplog.at_level(logging.DEBUG), TestClient(make_app(layouts_path=path)) as client:
        assert put(client, body).status_code == 200
    assert "layouts saved" in caplog.text and SECRET not in caplog.text and str(path) not in caplog.text


# --- the demo server and the environment -------------------------------------------------------------------------------

def test_the_demo_server_keeps_its_layouts_in_its_temp_directory(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import demo_server
    finally:
        sys.path.pop(0)
    app = demo_server.build_app("ok", tmp_path, start_refresher=False, allowed_hosts={"testserver"})
    with TestClient(app) as client:
        assert put(client, doc()).status_code == 200
    assert json.loads((tmp_path / "dashboard-layouts.json").read_text(encoding="utf-8")) == doc()


def test_the_environment_names_the_layouts_file_of_the_module_level_app(tmp_path):
    import os

    target = tmp_path / "from-env.json"
    code = "import server; print(server.app.state.layouts._path)"
    env = {**os.environ, "DASHBOARD_LAYOUTS_PATH": str(target)}
    done = children.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and done.stdout.strip() == str(target)
    env.pop("DASHBOARD_LAYOUTS_PATH")
    done = children.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == str(ROOT / "dashboard-layouts.json")  # the default; the file is only read, never written, here


@needs_private_gitignore
def test_the_real_file_is_gitignored():
    if not (ROOT / ".gitignore").exists():
        pytest.skip("no .gitignore here (the mutation tool's scratch copy)")
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "dashboard-layouts.json" in ignore and "dashboard-layouts.json.*.tmp" in ignore


def test_the_conftest_guard_covers_the_real_layouts_file():
    from conftest import REAL_DEADLINE_FILES

    assert ROOT / "dashboard-layouts.json" in REAL_DEADLINE_FILES
