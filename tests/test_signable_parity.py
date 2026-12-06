"""B5+B6a fix round (review HIGH): the desktop app signs only the (method, route) pairs in signing.rs's SIGNABLE, while
the browser signer has no allowlist. A signed route server.py serves but SIGNABLE lacks works in Vitest and e2e and fails
in the real app. This test keeps the two lists equal: every route whose handler calls `check()` (the signed agents
routes) is in SIGNABLE, and every SIGNABLE pair is such a route. A new signed route (B4's mark-seen, say) fails here
until SIGNABLE lists it too."""
import ast
import re
from pathlib import Path

from fastapi import Request
from fastapi.routing import APIRoute

from helpers import make_app

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "server.py"
SIGNING = ROOT / "frontend" / "src-tauri" / "src" / "signing.rs"
DECORATORS = {"get": "GET", "post": "POST", "put": "PUT", "delete": "DELETE", "patch": "PATCH"}


def _rust_pairs(text: str, name: str) -> set[tuple[str, str]]:
    block = re.search(r"const " + name + r": &\[\(&str, &str\)\] = &\[(.*?)\n\];", text, re.S)
    assert block is not None, f"{name} not found in signing.rs"
    body = re.sub(r"//[^\n]*", "", block.group(1))
    return set(re.findall(r'\(\s*"([A-Z]+)"\s*,\s*"([^"]+)"\s*\)', body))


def signable_pairs(text: str) -> set[tuple[str, str]]:
    """The pairs in `const SIGNABLE: &[(&str, &str)] = &[ ... ];` (comments ignored), plus each SIGNABLE_RUN_ID prefix
    as the server's route `<prefix>{run_id}` (C5b: one run-id segment, checked in Rust by is_run_id)."""
    pairs = _rust_pairs(text, "SIGNABLE")
    if "const SIGNABLE_RUN_ID" in text:
        for method, prefix in _rust_pairs(text, "SIGNABLE_RUN_ID"):
            assert prefix.endswith("/"), f"a SIGNABLE_RUN_ID prefix ends with '/': {prefix}"
            pairs.add((method, prefix + "{run_id}"))
    return pairs


def _calls_check_at_runtime(endpoint) -> bool:
    """The endpoint's own code names `check` (server.py's request check, a closure in create_app)."""
    code = getattr(endpoint, "__code__", None)
    return code is not None and ("check" in code.co_freevars or "check" in code.co_names)


def _calls_check(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "check" for n in ast.walk(node))


def _string(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def signed_routes(source: str) -> set[tuple[str, str]]:
    """The routes server.py registers with a handler that calls `check()` (the HMAC-signed ones): `read_route(path, ...)`
    (GET), `@app.<method>(path)` on a checking function, and `app.add_api_route(path, handler, methods=[...])`."""
    tree = ast.parse(source)
    functions = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    out: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _calls_check(node):
            for deco in node.decorator_list:
                if (isinstance(deco, ast.Call) and isinstance(deco.func, ast.Attribute) and deco.func.attr in DECORATORS
                        and deco.args and _string(deco.args[0])):
                    out.add((DECORATORS[deco.func.attr], _string(deco.args[0])))
        if not isinstance(node, ast.Call):
            continue
        name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", None)
        if name == "read_route" and node.args and _string(node.args[0]) and _calls_check(functions["read_route"]):
            out.add(("GET", _string(node.args[0])))
        elif name == "add_api_route" and len(node.args) >= 2 and _string(node.args[0]):
            handler = node.args[1]
            if isinstance(handler, ast.Name) and handler.id in functions and _calls_check(functions[handler.id]):
                methods = next((k.value for k in node.keywords if k.arg == "methods"), None)
                for method in getattr(methods, "elts", []):
                    out.add((_string(method), _string(node.args[0])))
    return out


def test_signable_lists_exactly_the_signed_routes_server_py_serves():
    signable = signable_pairs(SIGNING.read_text(encoding="utf-8"))
    signed = signed_routes(SERVER.read_text(encoding="utf-8"))
    assert signed - signable == set(), "signed routes the desktop app cannot sign: add them to SIGNABLE in signing.rs"
    # (the other way round is the runtime test below: the source parser can't see routes registered in a loop, C5b)
    assert ("GET", "/api/agents/run") in signable  # B6a: the run detail


def test_every_signable_pair_is_a_route_the_app_really_registers():
    registered = {(method, route.path) for route in make_app().routes if isinstance(route, APIRoute)
                  for method in route.methods}
    assert signable_pairs(SIGNING.read_text(encoding="utf-8")) <= registered


def test_every_route_the_app_registers_with_a_signed_check_is_signable():
    """C5b's loop routes were registered in a `for` loop through a helper, which the source parser above never saw, so
    the desktop app could sign none of them. This reads the real app instead: every registered route whose handler calls
    `check()` is in SIGNABLE (or SIGNABLE_RUN_ID), however server.py registers it, and every signable pair is one."""
    signed_live = {(method, route.path) for route in make_app().routes
                   if isinstance(route, APIRoute) and _calls_check_at_runtime(route.endpoint) for method in route.methods}
    signable = signable_pairs(SIGNING.read_text(encoding="utf-8"))
    assert {("GET", "/api/agents/loops/{run_id}"), ("POST", "/api/agents/loops/card/commit")} <= signed_live
    assert signed_live - signable == set(), "signed routes the desktop app cannot sign: add them to SIGNABLE in signing.rs"
    assert signable - signed_live == set(), "SIGNABLE lists routes the app does not serve signed: remove them"


def _unsigned_refusals(app) -> set[tuple[str, str]]:
    """(method, route) for every agents route that answers an unsigned request with the signed check's 401: behaviour,
    not names, so a handler that reaches check() through a helper or a decorator counts too (C5b fix review L2)."""
    from fastapi.testclient import TestClient

    out = set()
    with TestClient(app) as client:
        for route in app.routes:
            if not isinstance(route, APIRoute) or not route.path.startswith("/api/agents/"):
                continue
            path = re.sub(r"\{[^}]+\}", "x", route.path)
            for method in route.methods:
                response = client.request(method, path)
                if response.status_code == 401 and response.json().get("detail", {}).get("error") == "unauthorized":
                    out.add((method, route.path))
    return out


def test_every_agents_route_that_refuses_an_unsigned_request_is_signable(tmp_path):
    from test_agents_api import agents_app

    refused = _unsigned_refusals(agents_app(tmp_path / "agents.db"))
    # the event stream's 401 is its ticket check: a one-time ticket from the signed POST stream-ticket, never a signature
    # (signing.rs refuses GET /api/agents/stream on purpose); listed by name so nothing else can slip in this way
    assert ("GET", "/api/agents/stream") in refused
    refused -= {("GET", "/api/agents/stream")}
    signable = signable_pairs(SIGNING.read_text(encoding="utf-8"))
    assert {("GET", "/api/agents/loops/{run_id}"), ("POST", "/api/agents/loops/stop")} <= refused
    assert refused - signable == set(), "routes that need a signature the desktop app cannot make: add them to SIGNABLE"
    assert signable - refused == set(), "SIGNABLE pairs that take no signature: remove them"


def test_the_behaviour_reader_sees_a_check_behind_a_helper():
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    app = FastAPI()

    async def check(request):
        return JSONResponse({"detail": {"error": "unauthorized"}}, status_code=401)

    async def guarded(request):
        return await check(request)

    async def helper_route(request: Request):  # names no `check` itself
        return await guarded(request)

    async def open_route(request: Request):
        return {"ok": True}

    app.add_api_route("/api/agents/helper", helper_route, methods=["GET"])
    app.add_api_route("/api/agents/open", open_route, methods=["GET"])
    assert _calls_check_at_runtime(helper_route) is False  # the name reader alone would miss it
    assert _unsigned_refusals(app) == {("GET", "/api/agents/helper")}


def test_the_runtime_reader_sees_a_route_registered_in_a_loop():
    from fastapi import FastAPI

    app = FastAPI()

    async def check(request): ...

    def post(path):
        async def route(request):
            await check(request)
        app.add_api_route(path, route, methods=["POST"])

    for name in ("a", "b/c"):
        post(f"/api/x/{name}")

    async def open_(request):
        return 1
    app.add_api_route("/api/open", open_, methods=["GET"])
    seen = {(m, r.path) for r in app.routes if isinstance(r, APIRoute) and _calls_check_at_runtime(r.endpoint)
            for m in r.methods}
    assert seen == {("POST", "/api/x/a"), ("POST", "/api/x/b/c")}


def test_the_rust_parser_reads_the_run_id_routes():
    rust = ('const SIGNABLE: &[(&str, &str)] = &[\n    ("GET", "/api/a"),\n];\n'
            'const SIGNABLE_RUN_ID: &[(&str, &str)] = &[\n    ("GET", "/api/l/"), // one id\n];')
    assert signable_pairs(rust) == {("GET", "/api/a"), ("GET", "/api/l/{run_id}")}


def test_the_parsers_see_a_missing_or_extra_pair():
    rust = 'const SIGNABLE: &[(&str, &str)] = &[\n    ("GET", "/api/a"), // note ("GET", "/api/ignored")\n    ("POST", "/api/b"),\n];'
    assert signable_pairs(rust) == {("GET", "/api/a"), ("POST", "/api/b")}
    py = '''
def make(app):
    async def check(request): ...
    def read_route(path, build):
        async def route(request):
            await check(request)
        app.add_api_route(path, route, methods=["GET"])
    read_route("/api/a", None)
    @app.post("/api/b")
    async def b(request):
        await check(request)
    @app.get("/api/open")
    async def open_(request):
        return 1
    async def c(request):
        await check(request)
    app.add_api_route("/api/c", c, methods=["GET", "POST"])
    app.add_api_route("/api/d", open_, methods=["GET"])
'''
    assert signed_routes(py) == {("GET", "/api/a"), ("POST", "/api/b"), ("GET", "/api/c"), ("POST", "/api/c")}
