"""Stage 3 A5: POST /ingest/claude: the INGEST principal, browser and foreign-process attacks, the allowlist, the mapping,
claims, pools and limits. Design: docs/v3-collector-channel.md section 11. Synthetic payloads only."""

import dataclasses
import json
import logging
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import agents_a5_fixtures as a5
import agents_fixtures as fx
import pytest

from core.agents import channel, collector, hook_forward, hook_ingest, projections, schema, winsec
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once


@pytest.fixture
def h(tmp_path):
    harness = a5.Harness(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _types(events):
    return sorted(e["type"] for e in events)


# --- route and principal --------------------------------------------------------------------------------------------------------
def test_a_valid_signed_post_is_accepted_and_the_answer_is_minimal_and_signed(h):
    status, hdrs, answer, auth = a5.post_ingest(h.port, a5.payload("Stop"))
    assert status == 200 and json.loads(answer) == {"ok": True}
    assert channel.verify_response(a5.INGEST_KEY, auth, 200, answer, hdrs.get("x-mc-auth-response"))
    assert not channel.verify_response(a5.APP_KEY, auth, 200, answer, hdrs.get("x-mc-auth-response"))
    assert a5.CANARY_WORD.encode() not in answer


@pytest.mark.parametrize("case", ["none", "wrong", "app", "garbage", "expired"])
def test_no_token_a_wrong_token_or_the_app_secret_is_refused(h, case):
    body = json.dumps(a5.payload("Stop")).encode()
    auth = {"none": "", "wrong": channel.sign_request(bytes(32), "POST", hook_ingest.ROUTE, body),
            "app": channel.sign_request(a5.APP_KEY, "POST", hook_ingest.ROUTE, body), "garbage": "Bearer " + "0" * 64,
            "expired": channel.sign_request(a5.INGEST_KEY, "POST", hook_ingest.ROUTE, body,
                                            now_ms=int(time.time() * 1000) - 60_000)}[case]
    status, _h, answer, _a = a5.post_ingest(h.port, None, raw=body, auth=auth or "", key=None)
    assert status == 401 and json.loads(answer) == {"error": "unauthorized"}
    h.pump()
    assert h.hook_events() == [] and h.collector.ingest.accepted["Stop"] == 0


def test_a_replayed_request_is_refused(h):
    body = json.dumps(a5.payload("Stop")).encode()
    auth = channel.sign_request(a5.INGEST_KEY, "POST", hook_ingest.ROUTE, body)
    assert a5.post_ingest(h.port, None, raw=body, auth=auth, key=None)[0] == 200
    assert a5.post_ingest(h.port, None, raw=body, auth=auth, key=None)[0] == 401


def test_a_signature_for_another_path_or_body_is_refused(h):
    body = json.dumps(a5.payload("Stop")).encode()
    other = channel.sign_request(a5.INGEST_KEY, "POST", "/wipe", body)
    assert a5.post_ingest(h.port, None, raw=body, auth=other, key=None)[0] == 401
    tampered = channel.sign_request(a5.INGEST_KEY, "POST", hook_ingest.ROUTE, body)
    assert a5.post_ingest(h.port, None, raw=body.replace(b"Stop", b"Stoq"), auth=tampered, key=None)[0] == 401


@pytest.mark.parametrize("method,path,obj", [("POST", "/wipe", {"include_salt": True}), ("POST", "/rebuild", {}),
                                             ("POST", "/shutdown", {}), ("GET", "/health", None)])
def test_the_ingest_token_can_not_wipe_rebuild_shut_down_or_read_health(h, method, path, obj):
    h.store.append([fx_event()])
    status, _hdrs, answer, _a = a5.signed(h.port, a5.INGEST_KEY, method, path, obj)
    assert status == 401 and json.loads(answer) == {"error": "unauthorized"}
    h.pump()
    assert h.store.count() == 1 and not h.collector.stop.is_set()


def fx_event():
    return schema.build_event("run.status", agent_kind="claude-code", native_key="x:1", ts="2026-11-15T12:00:00.000Z",
                              observed_ts="2026-11-15T12:00:00.000Z", run_id=a5.RUN_DEAD,
                              data={"status": "idle"}, source_kind="claude.registry", adapter_version="1.0.0")


def test_the_route_table_one_principal_per_route_and_ingest_only_on_its_route(h):
    table = channel.routes_table(h.server)
    assert {(m, p) for m, p, _ in table} == {("GET", "/health"), ("POST", "/wipe"), ("POST", "/rebuild"),
                                              ("POST", "/shutdown"), ("POST", "/ingest/claude"), ("POST", "/settings"),
                                              ("POST", "/suggestions"),  # A3c
                                              ("POST", "/ingest/launch-request"),  # B8c
                                              ("POST", "/ingest/report"),  # B8b
                                              ("POST", "/ingest/status"),  # C3
                                              ("POST", "/hello/prepare"), ("POST", "/hello/check")}  # 5.2 AS
    for method, path, principal in table:
        if path in ("/ingest/claude", "/ingest/launch-request", "/ingest/report", "/ingest/status"):
            assert type(principal) is hook_ingest.IngestPrincipal
            assert not isinstance(principal, channel.AppPrincipal)
        elif path == "/health":
            assert type(principal) is channel.OptionalAppPrincipal
        else:
            assert type(principal) is channel.AppPrincipal
    route = h.server.routes_by_path["/ingest/claude"]["POST"]
    assert route.pool == "ingest" and route.max_body == 65536 and "ingest" in channel.POOL_CAPS
    asked = h.server.routes_by_path["/ingest/launch-request"]["POST"]  # B8c: the same principal, its own small pool
    assert asked.principal is route.principal and asked.pool == "launch-request" and asked.max_body == 2048
    scored = h.server.routes_by_path["/ingest/report"]["POST"]  # B8b: the same principal, its own pool of one
    assert scored.principal is route.principal and scored.pool == "report" and scored.max_body == 8192
    assert channel.POOL_CAPS["report"] == 1
    checked = h.server.routes_by_path["/ingest/status"]["POST"]  # C3: the same principal, its own pool of one
    assert checked.principal is route.principal and checked.pool == "status" and channel.POOL_CAPS["status"] == 1
    ingest = ("/ingest/claude", "/ingest/launch-request", "/ingest/report", "/ingest/status")
    assert all(r.pool == "short" for p, ms in h.server.routes_by_path.items() for r in ms.values() if p not in ingest)


def test_the_ingest_nonce_cache_is_not_the_app_one(h):
    app = h.server.routes_by_path["/wipe"]["POST"].principal
    assert h.principal._nonces is not app._nonces
    assert h.principal._nonces is not h.server.routes_by_path["/health"]["GET"].principal._nonces
    h.principal._nonces.cap = 0  # the ingest cache is full: ingest gets 503, the app routes are untouched
    assert a5.post_ingest(h.port, a5.payload("Stop"))[0] == 503
    assert a5.signed(h.port, a5.APP_KEY, "GET", "/health")[0] == 200


# --- browser- and foreign-process-shaped requests (exploration 9.4 item 2) -------------------------------------------------------
@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x",
                                   "application/json; charset=latin-1", None])
def test_simple_cors_and_form_shaped_posts_are_refused(h, ctype):
    status, _h, answer, _a = a5.post_ingest(h.port, a5.payload("Notification"), ctype=ctype)
    assert status == 415
    h.pump()
    assert h.hook_events() == []


@pytest.mark.parametrize("header", [("Origin", "null"), ("Origin", "https://evil.example"), ("Origin", "http://127.0.0.1"),
                                    ("Sec-Fetch-Site", "cross-site"), ("Sec-Fetch-Mode", "no-cors"),
                                    ("Sec-Fetch-Dest", "empty"), ("Referer", "https://evil.example/")])
def test_any_browser_header_is_refused(h, header):
    status = a5.post_ingest(h.port, a5.payload("Notification"), extra=[header])[0]
    assert status == 403
    h.pump()
    assert h.hook_events() == []


@pytest.mark.parametrize("host", ["evil.example:{p}", "127.0.0.1", "localhost.evil.example:{p}", "127.0.0.2:{p}",
                                  "[::1]:{p}"])
def test_a_rebinding_host_is_refused(h, host):
    assert a5.post_ingest(h.port, a5.payload("Stop"), host=host.format(p=h.port))[0] == 421


def test_oversize_non_json_deep_nesting_and_framing_are_refused(h):
    big = json.dumps(a5.payload("Stop", padding="x" * 70_000)).encode()
    assert a5.post_ingest(h.port, None, raw=big)[0] == 413
    assert a5.post_ingest(h.port, None, raw=b"not json")[0] == 400
    assert a5.post_ingest(h.port, None, raw=b"[1, 2]")[0] == 400
    deep = {"hook_event_name": "Stop", "session_id": a5.SESSION}
    node = deep
    for _ in range(10):
        node["x"] = {}
        node = node["x"]
    assert a5.post_ingest(h.port, deep)[0] == 400
    # b9b B4: nested past the recursion limit (json.loads accepts ~990 levels, ~6 KB) is a 400, never a 500
    for route, n, want in (("/ingest/claude", 990, 400), ("/ingest/claude", 2000, 400), ("/ingest/report", 990, 400)):
        assert a5.post_ingest(h.port, None, raw=b'{"a":' * n + b"1" + b"}" * n, path=route)[0] == want, (route, n)
    assert channel._depth({"a": [[{"b": 1}]]}) == 5 and channel._depth({"a": [], "b": {"c": 1}}) == 3 and channel._depth([]) == 1 and channel._depth(1) == 1
    assert a5.post_ingest(h.port, None, raw=b'{"a": 1, "a": 2}')[0] == 400
    assert a5.post_ingest(h.port, None, raw=b"\xff\xfe{}")[0] == 400
    assert a5.post_ingest(h.port, a5.payload("Stop"), extra=[("Transfer-Encoding", "chunked")])[0] == 400
    assert a5.post_ingest(h.port, a5.payload("Stop"), path="/ingest/claude?x=1")[0] in (400, 401)
    assert a5.send(h.port, "GET", "/ingest/claude")[0] == 405
    assert a5.send(h.port, "OPTIONS", "/ingest/claude")[0] == 405
    h.pump()
    assert h.hook_events() == []


# --- the allowlist: planted canaries never get anywhere -------------------------------------------------------------------------
@pytest.mark.parametrize("event", hook_ingest.HOOK_EVENTS)
def test_canaries_in_every_content_field_reach_nothing(h, event, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    answers = []
    for session in (a5.SESSION, a5.SESSION_UNKNOWN):  # a live and a flagged session
        status, answer = h.hook(a5.payload(event, session))
        assert status == 200
        answers.append(answer)
    h.pump()
    health = json.dumps(h.collector.health())
    stored = a5.raw_store_text(h.tmp) + json.dumps(h.events())
    out = capsys.readouterr()
    for where, text in {"store": stored, "health": health, "logs": caplog.text, "answers": repr(answers),
                        "stdout": out.out + out.err}.items():
        assert a5.CANARY_WORD not in text, f"a canary reached the {where}"
    assert h.collector.ingest.dropped_fields >= 2 * (len(a5.CANARIES) - 1)  # StopFailure keeps its error enum
    assert h.collector.ingest.accepted[event] == 2


def test_the_forwarder_drops_content_before_anything_is_sent():
    for event in hook_ingest.HOOK_EVENTS:
        small = hook_forward.slim(a5.payload(event))
        text = json.dumps(small)
        assert a5.CANARY_WORD not in text and small["mc_dropped"] >= len(a5.CANARIES) - 1  # StopFailure keeps error
        assert set(small) <= {"hook_event_name", "mc_dropped", "effort"} | set(hook_ingest.COMMON) | \
            set(hook_ingest.FIELDS[event])
    assert hook_forward.slim(a5.payload("Stop") | {"hook_event_name": "PreCompact"}) is None
    assert hook_forward.slim(["not", "a", "dict"]) is None
    long_id = hook_forward.slim(a5.payload("PreToolUse", tool_use_id="t" * 500))
    assert "tool_use_id" not in long_id  # over MAX_STR: dropped, not truncated
    text_error = hook_forward.slim(a5.payload("StopFailure", error="Some Error: with text"))
    assert "error" not in text_error  # StopFailure keeps only an enum-shaped word


def test_the_forwarder_and_the_server_share_one_allowlist():
    assert tuple(hook_forward.FIELDS) == hook_ingest.HOOK_EVENTS
    for event in hook_ingest.HOOK_EVENTS:
        assert set(hook_forward.FIELDS[event]) == set(hook_ingest.FIELDS[event])
    assert set(hook_forward.COMMON) | {"effort"} == set(hook_ingest.COMMON)
    assert hook_forward.INT_KEYS == hook_ingest.INT_KEYS and hook_forward.BOOL_KEYS == hook_ingest.BOOL_KEYS
    assert hook_forward.ROUTE == hook_ingest.ROUTE and hook_forward.TOKEN_FILE == hook_ingest.TOKEN_FILE
    assert hook_forward.DEFAULT_PORT == channel.DEFAULT_PORT


def test_the_forwarder_signs_exactly_like_the_channel():
    body = b'{"x":1}'
    ours = hook_forward.sign(a5.INGEST_KEY, "POST", "/ingest/claude", body, now_ms=1_700_000_000_000, nonce="a" * 32)
    theirs = channel.sign_request(a5.INGEST_KEY, "POST", "/ingest/claude", body, now_ms=1_700_000_000_000, nonce="a" * 32)
    assert ours == theirs


def test_extract_keeps_only_allowlisted_scalars():
    obs, dropped = hook_ingest.extract(a5.payload("PostToolUseFailure"))
    assert set(obs) == {"event", "session_id", "permission_mode", "effort", "tool_name", "tool_use_id", "duration_ms",
                        "is_interrupt"}
    assert obs["effort"] == "high" and dropped >= len(a5.CANARIES)
    weird, dropped = hook_ingest.extract({"hook_event_name": "PreToolUse", "session_id": {"nested": "CANARY"},
                                          "tool_name": ["CANARY"], "tool_use_id": "x" * 300, "duration_ms": "5",
                                          "mc_dropped": 3})
    assert weird == {"event": "PreToolUse"} and dropped == 4 + 3
    assert hook_ingest.extract({"hook_event_name": "PreCompact", "prompt": "CANARY"}) is None
    assert hook_ingest.extract({"hook_event_name": 7}) is None and hook_ingest.extract([]) is None


def test_the_handler_never_opens_a_path_from_the_payload(h, tmp_path):
    planted = tmp_path / "PLANTED-transcript.jsonl"
    planted.write_text("{}", encoding="utf-8")
    opened = []

    def audit(event, args):
        if event in ("open", "os.listdir", "os.scandir", "os.stat") and args:
            try:
                opened.append(str(args[0]))
            except Exception:
                pass
    sys.addaudithook(audit)  # cannot be removed: it only records
    marker = len(opened)
    for event in hook_ingest.HOOK_EVENTS:
        h.hook(a5.payload(event, transcript_path=str(planted), cwd=str(tmp_path), agent_transcript_path=str(planted)))
    h.pump()
    seen = [p for p in opened[marker:] if "PLANTED" in p or "canary-evil-host" in p or p == str(tmp_path)]
    assert seen == []


def test_bad_values_are_dropped_or_reduced_never_stored_as_given(h):
    h.hook(a5.payload("PreToolUse", tool_name="mcp__CANARYserver__CANARYtool", tool_use_id="toolu_ok1"))
    h.hook(a5.payload("SessionStart", model="CANARY project name", source="CANARYsource"))
    h.hook(a5.payload("PreToolUse", session_id="NOT-A-UUID"))
    h.hook(a5.payload("PreToolUse", agent_id="bad agent id with spaces"))
    h.pump()
    events = h.hook_events()
    text = json.dumps(events)
    assert "CANARY" not in text
    tools = [e for e in events if e["type"] == "tool.started"]
    assert len(tools) == 1 and tools[0]["data"]["tool"].startswith("h:")
    assert h.collector.ingest.rejected["invalid"] == 2


# --- mapping -----------------------------------------------------------------------------------------------------------------
def test_each_hook_event_maps_to_its_events(h):
    sub = schema.make_run_id("claude-code", a5.SESSION, "a1b2c3d4e5f60718")
    expected = {
        "SessionStart": [("run.started", a5.RUN), ("run.status", a5.RUN, "idle", None)],
        "PreToolUse": [("tool.started", a5.RUN), ("run.status", a5.RUN, "working", None)],
        "Notification": [("run.status", a5.RUN, "waiting_approval", "permission prompt")],
        "PostToolUse": [("tool.ended", a5.RUN), ("run.status", a5.RUN, "working", None)],
        "PermissionRequest": [("run.status", a5.RUN, "waiting_approval", "permission prompt")],
        "PostToolUseFailure": [("tool.ended", a5.RUN), ("run.status", a5.RUN, "working", None)],
        "SubagentStart": [("run.started", sub), ("run.status", sub, "working", None)],
        "SubagentStop": [("run.ended", sub)],
        "StopFailure": [("error", a5.RUN), ("run.status", a5.RUN, "idle", None)],
        "Stop": [],  # already idle after StopFailure: transitions only
        "SessionEnd": [("run.ended", a5.RUN)],
    }
    for event, want in expected.items():
        before = {e["event_id"] for e in h.hook_events()}
        h.hook(a5.payload(event))
        h.pump()
        new = [e for e in h.hook_events() if e["event_id"] not in before]
        got = [(e["type"], e["run_id"]) + ((e["data"]["status"], e["data"].get("waiting_for"))
                                            if e["type"] == "run.status" else ()) for e in new]
        assert sorted(got, key=str) == sorted(want, key=str), event
        for e in new:
            assert e["source"] == {"kind": "claude.hook", "adapter_version": "1.0.0", "cursor": None,
                                   "native_id": e["source"]["native_id"], "auth": "hook-token:claude", "claim": "live"}
            assert e["attribution"] == "path"
            if e["run_id"] == sub:
                assert e["parent_run_id"] == a5.RUN and e["root_run_id"] == a5.RUN and e["link"] == "subagent"
    by_type = {e["type"]: e for e in h.hook_events()}
    assert by_type["error"]["data"] == {"kind": "api", "error_type": "rate_limit"}
    failure = [e for e in h.hook_events() if e["type"] == "tool.ended" and not e["data"]["ok"]][0]["data"]
    assert failure == {"tool_use_id": "toolu_01BBBBBBBBBBBBBBBBBBBBBB", "ok": False, "duration_ms": 7, "interrupted": True,
                       "error_kind": "interrupted"}
    started = [e for e in h.hook_events() if e["type"] == "run.started" and e["run_id"] == a5.RUN][0]["data"]
    assert started == {"session_id": a5.SESSION, "model": "claude-opus-5-5", "permission_mode": "default",
                       "effort": "high", "controllable": []}
    ended = [e for e in h.hook_events() if e["type"] == "run.ended" and e["run_id"] == a5.RUN][0]["data"]
    assert ended == {"outcome": "unknown", "exit_reason": "prompt_input_exit"}
    row = h.collector.tracker.snapshot()[a5.RUN]
    assert row.status == "ended" and [t[1] for t in row.transitions] == ["idle", "working", "waiting_approval",
                                                                         "working", "waiting_approval", "working", "idle",
                                                                         "ended"]


@pytest.mark.parametrize("ntype,status,waiting", [("permission_prompt", "waiting_approval", "permission prompt"),
                                                  ("worker_permission_prompt", "waiting_approval", "worker request"),
                                                  ("idle_prompt", "waiting_input", "input needed"),
                                                  ("agent_needs_input", "waiting_input", "input needed"),
                                                  ("elicitation_dialog", "waiting_input", "dialog open"),
                                                  ("auth_success", None, None), ("CANARY-type", None, None)])
def test_notification_types(h, ntype, status, waiting):
    h.hook(a5.payload("Notification", notification_type=ntype))
    h.pump()
    got = [(e["data"]["status"], e["data"].get("waiting_for")) for e in h.hook_events() if e["type"] == "run.status"]
    assert got == ([(status, waiting)] if status else [])


def test_compact_session_start_does_not_change_status_and_status_is_transitions_only(h):
    h.hook(a5.payload("SessionStart", source="compact"))
    for _ in range(3):
        h.hook(a5.payload("PreToolUse", tool_use_id=f"toolu_{_}"))
    h.pump()
    statuses = [e["data"]["status"] for e in h.hook_events() if e["type"] == "run.status"]
    assert statuses == ["working"]
    # another source moved the run on (the registry says idle): the next tool call is a transition again
    h.collector.tracker.feed([schema.build_event(
        "run.status", agent_kind="claude-code", native_key=f"{a5.RUN}:z", ts="2099-01-01T00:00:00.000Z",
        observed_ts="2099-01-01T00:00:00.000Z", run_id=a5.RUN, data={"status": "idle"}, source_kind="claude.registry",
        adapter_version="1.0.0")])
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_again"))
    h.pump()
    assert [e["data"]["status"] for e in h.hook_events() if e["type"] == "run.status"] == ["working", "working"]


# --- out-of-order hooks and forged live claims (review S3, S4) -----------------------------------------------------------------
def _statuses(h):
    return [e["data"]["status"] for e in h.hook_events() if e["type"] == "run.status"]


def _now_status(h):
    return h.collector.tracker.snapshot()[a5.RUN].status


def _outside_status(h, status, waiting=None, ts=None):
    """A run.status from the registry (not a hook), stored through the collector."""
    from core.agents.store import to_ts
    ts = ts or to_ts(h.collector.ingest.clock())
    h.collector._store_batch(hook_ingest._Batch([schema.build_event(
        "run.status", agent_kind="claude-code", native_key=f"{a5.RUN}:reg:{ts}:{status}", ts=ts, observed_ts=ts,
        run_id=a5.RUN, data={"status": status, "waiting_for": waiting}, source_kind="claude.registry",
        adapter_version="1.0.0")]))


@pytest.mark.parametrize("waiting_hook", ["PermissionRequest", "Notification"])
def test_a_late_pre_tool_use_never_hides_a_waiting_state(h, waiting_hook):
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_first"))
    h.pump()
    extra = {"notification_type": "permission_prompt"} if waiting_hook == "Notification" else {}
    h.hook(a5.payload(waiting_hook, **extra))
    h.pump()
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_late"))  # spawned before the prompt, received after it
    h.pump()
    assert _now_status(h) == "waiting_approval" and _statuses(h) == ["working", "waiting_approval"]
    assert h.collector.ingest.held["pre_tool_after_waiting"] == 1
    assert len([e for e in h.hook_events() if e["type"] == "tool.started"]) == 2  # the tool event itself is kept
    h.hook(a5.payload("PostToolUse", tool_use_id="toolu_first"))  # the tool ran: the approval was given
    h.pump()
    assert _now_status(h) == "working"


def test_a_late_pre_tool_use_never_hides_the_registrys_waiting_state(h):
    _outside_status(h, "waiting_input", "input needed")
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_late"))
    h.pump()
    assert _now_status(h) == "waiting_input" and _statuses(h) == []


def test_a_late_post_tool_use_never_undoes_a_stop(h):
    clock = [1000.0]
    h.collector.ingest.mono = lambda: clock[0]
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_1"))
    h.hook(a5.payload("Stop"))
    h.hook(a5.payload("PostToolUse", tool_use_id="toolu_1"))  # spawned before the Stop, received after it
    h.pump()
    assert _now_status(h) == "idle" and _statuses(h) == ["working", "idle"]
    assert h.collector.ingest.held["post_tool_after_stop"] == 1
    clock[0] += hook_ingest.LATE_POST_WINDOW_S + 0.1  # later: a new turn's PostToolUse is work again
    h.hook(a5.payload("PostToolUse", tool_use_id="toolu_2"))
    h.pump()
    assert _now_status(h) == "working"


@pytest.mark.parametrize("ending", ["Stop", "SessionEnd"])
def test_a_hook_idle_or_end_never_overrides_a_fresh_registry_waiting_state(h, ending):
    # review S4: a forged live claim (any same-user process can read the token) can't clear a waiting state the
    # registry just saw, so the attention item stays
    _outside_status(h, "waiting_approval", "permission prompt")
    h.hook(a5.payload(ending))
    h.pump()
    assert _now_status(h) == "waiting_approval"
    assert h.collector.ingest.held[{"Stop": "idle_over_outside_waiting", "SessionEnd": "ended_over_outside_waiting"}[ending]]
    assert [i["run_id"] for i in projections.needs_attention(h.collector.tracker.snapshot())] == [a5.RUN]
    real = h.collector.ingest.clock
    h.collector.ingest.clock = lambda: real() + timedelta(seconds=hook_ingest.OTHER_WAITING_HOLD_S + 1)
    h.hook(a5.payload(ending))
    h.pump()
    assert _now_status(h) == ("idle" if ending == "Stop" else "ended")


def test_a_hook_idle_still_clears_a_waiting_state_the_hooks_wrote(h):
    h.hook(a5.payload("PermissionRequest"))
    h.pump()
    h.hook(a5.payload("Stop"))  # e.g. the user said no: Claude stops
    h.pump()
    assert _now_status(h) == "idle"


def test_hook_only_events_are_capped_per_session_per_minute(h, monkeypatch):
    monkeypatch.setitem(hook_ingest.SESSION_CAPS, "tool", 5)
    monkeypatch.setitem(hook_ingest.SESSION_CAPS, "subagent", 2)
    clock = [1000.0]
    h.collector.ingest.mono = lambda: clock[0]
    for i in range(8):
        h.hook(a5.payload("PreToolUse", tool_use_id=f"toolu_cap{i}"))
    for i in range(4):
        h.hook(a5.payload("SubagentStart", agent_id=f"a{i:016x}"))
    h.hook(a5.payload("PreToolUse", a5.SESSION_DEAD, tool_use_id="toolu_other"))  # another session: its own window
    h.pump()
    tools = [e for e in h.hook_events() if e["type"] == "tool.started" and e["run_id"] == a5.RUN]
    subs = {e["run_id"] for e in h.hook_events() if e["link"] == "subagent"}
    assert len(tools) == 5 and len(subs) == 2 and h.collector.ingest.rejected["session_cap"] == 3 + 2
    assert any(e["data"].get("tool_use_id") == "toolu_other" for e in h.hook_events() if e["type"] == "tool.started")
    assert len(h.collector.tracker._runs) <= 1 + 2 + 1
    clock[0] += 60.0  # the window moves on
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_cap_next"))
    h.pump()
    assert len([e for e in h.hook_events() if e["type"] == "tool.started" and e["run_id"] == a5.RUN]) == 6


def _transcript_tool(tmp_path):
    claude = tmp_path / "claude"
    fx.build_tree(claude)
    from core.agents.store import Store
    from core.agents.salt import Salt
    store = Store(":memory:", Salt.fixed())
    ingest_once(ClaudeTranscriptAdapter(claude, Salt.fixed()), store, force_flush=True)
    tools = [e for _s, e in store.events(limit=100000) if e["type"] == "tool.started" and e["link"] is None]
    store.close()
    return claude, tools[0]


def test_a_hook_tool_event_and_the_transcript_copy_are_one_event(tmp_path):
    claude, tool = _transcript_tool(tmp_path)
    session = [e for e in [tool]][0]
    run_id, tool_id = tool["run_id"], tool["data"]["tool_use_id"]
    for order in ("hook_first", "transcript_first"):
        h = a5.Harness(tmp_path / order, live=(run_id,))
        try:
            adapter = ClaudeTranscriptAdapter(claude, h.salt)
            if order == "transcript_first":
                ingest_once(adapter, h.store, force_flush=True)
            session_id = _session_of(h, claude, run_id)
            h.hook(a5.payload("PreToolUse", session_id, tool_use_id=tool_id, tool_name="Bash"))
            h.pump()
            if order == "hook_first":
                ingest_once(adapter, h.store, force_flush=True)
            copies = [e for e in h.events() if e["type"] == "tool.started" and e["data"]["tool_use_id"] == tool_id]
            assert len(copies) == 1 and copies[0]["run_id"] == run_id, order
            assert copies[0]["event_id"] == schema.make_event_id("claude-code", "tool.started", tool_id)
        finally:
            h.close()
    assert session["type"] == "tool.started"


NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


def _view(tracker, run_id):
    return tracker.snapshot(NOW).get(run_id)


def _bare(row):
    """A row without its turn facts: the collector's tracker keeps none (b9b budget), every other field is the same."""
    return None if row is None else dataclasses.replace(row, turn=None)


@pytest.mark.parametrize("case", ["unverified", "forged_elsewhere", "live_poorer_data", "forged_live_elsewhere"])
def test_a_transcript_copy_after_a_hook_claim_is_seen_by_every_reader(tmp_path, case):
    # reviews R1, S1, S2: the hook copy usually lands first. A claim that isn't live has its own event_id, so the transcript's
    # copy is an ordinary insert (a new seq: a reader by seq sees it). A live claim shares the event_id and the transcript's
    # copy replaces it in place; that keeps run, ts and type, so no reader has to rebuild, unless the run moved
    # (rewrite_gen goes up). In every order the collector's incremental projection equals a rebuild from the store.
    _claude, tool = _transcript_tool(tmp_path)
    run_id, tool_id = tool["run_id"], tool["data"]["tool_use_id"]
    real = _session_of(None, None, run_id)
    other_run = schema.make_run_id("claude-code", a5.SESSION_UNKNOWN)
    live, session = {"unverified": ((), real), "forged_elsewhere": ((), a5.SESSION_UNKNOWN),
                     "live_poorer_data": ((run_id,), real),
                     "forged_live_elsewhere": ((other_run,), a5.SESSION_UNKNOWN)}[case]
    h = a5.Harness(tmp_path / case, live=live)
    try:
        h.hook(a5.payload("PreToolUse", session, tool_use_id=tool_id, tool_name="Read"))
        h.pump()
        (hooked,) = [e for e in h.hook_events() if e["type"] == "tool.started"]
        flagged = case in ("unverified", "forged_elsewhere")
        assert (hooked["event_id"] != tool["event_id"]) == flagged
        assert hooked["source"]["native_id"].startswith(hook_ingest.CLAIM_KEY_PREFIX) == flagged
        reader = projections.StatusTracker().feed(e for _s, e in h.store.events(limit=10 ** 6))  # an A3-style reader
        cursor, gen = h.store.max_seq(), h.store.rewrite_gen()
        h.collector._store_batch(hook_ingest._Batch([tool]))
        (stored,) = [e for e in h.events() if e["event_id"] == tool["event_id"]]
        if flagged:
            assert stored == tool and h.store.max_seq() > cursor and h.store.rewrite_gen() == gen
            assert len([e for e in h.events() if e["type"] == "tool.started"]) == 2  # the claim stays, flagged and ignored
        else:
            assert stored == {**tool, "ts": hooked["ts"]}  # the record's copy, at the time already stored
            assert h.store.max_seq() == cursor
            assert h.store.rewrite_gen() == gen + (case == "forged_live_elsewhere")
        assert "claim" not in stored["source"] and stored["source"]["auth"] != "hook-token:claude"
        if h.store.rewrite_gen() != gen:  # the reader contract: rebuild when rewrite_gen changes
            reader = projections.StatusTracker().feed(h.store.iter_events())
            h.collector.tracker = projections.StatusTracker(turns=False).feed(h.store.iter_events())  # the collector's own rebuild
        else:
            reader.feed(e for _s, e in h.store.events(after_seq=cursor, limit=10 ** 6))
        rebuilt = projections.StatusTracker().feed(h.store.iter_events())
        assert _view(rebuilt, run_id) is not None
        assert _view(reader, run_id) == _view(rebuilt, run_id)
        assert _bare(_view(h.collector.tracker, run_id)) == _bare(_view(rebuilt, run_id))
        assert h.store.append([tool]).inserted_ids == ()  # from now on an ordinary duplicate
    finally:
        h.close()


def test_a_hook_subagent_end_never_hides_the_transcripts_outcome(h):
    # review S1/S2: the hook's run.ended has its own key, so the transcript's (key: the run id) is a second, later
    # observation that carries the real outcome, in the incremental projection and in a rebuild alike
    agent = "a" + "0" * 15 + "1"
    sub = schema.make_run_id("claude-code", a5.SESSION, agent)
    h.hook(a5.payload("SubagentStart", agent_id=agent))
    h.hook(a5.payload("SubagentStop", agent_id=agent))
    h.pump()
    from core.agents.store import to_ts
    ts = to_ts(h.collector.ingest.clock())
    # the transcript's key since the hand-check fixes (run_id:end:<ts>), at the very time the hook saw its stop
    record = schema.build_event("run.ended", agent_kind="claude-code", native_key=f"{sub}:end:{ts}", ts=ts, observed_ts=ts,
                                run_id=sub,
                                data={"outcome": "success", "exit_reason": "finished"}, source_kind="claude.transcript",
                                adapter_version="1.0.0", parent_run_id=a5.RUN, root_run_id=a5.RUN, link="subagent")
    h.collector._store_batch(hook_ingest._Batch([record]))
    rebuilt = projections.StatusTracker().feed(h.store.iter_events())
    assert _view(h.collector.tracker, sub).outcome == _view(rebuilt, sub).outcome == "success"
    assert _bare(_view(h.collector.tracker, sub)) == _bare(_view(rebuilt, sub))


def test_rewrite_gen_counts_every_rewrite_in_place_and_a_wipe(tmp_path):
    # review S1: A1's fill-in and reassignment also change rows at the same seq
    from core.agents.store import Store, StoreReader
    from core.agents.salt import Salt
    def event(etype, run, attribution, **data):
        return schema.build_event(etype, agent_kind="claude-code", native_key="r", ts="2026-11-15T12:00:00.000Z",
                                  observed_ts="2026-11-15T12:00:00.000Z", run_id=schema.make_run_id("claude-code", run),
                                  data=data, source_kind="claude.transcript", adapter_version="1.0.0",
                                  attribution=attribution)

    store = Store(tmp_path / "s.sqlite3", Salt.fixed())
    try:
        assert store.rewrite_gen() == 0
        store.append([event("run.started", "r", "record")])
        assert store.append([event("run.started", "r", "record", model="claude-opus-5-5")]).filled == 1
        assert store.rewrite_gen() == 1  # an A1 fill-in
        store.append([event("run.started", "r", "record", model="claude-opus-5-5")])
        assert store.rewrite_gen() == 1  # a plain duplicate changes nothing
        store.append([event("turn.started", "z", "path")])
        assert store.append([event("turn.started", "a", "record")]).reassigned == 1
        assert store.rewrite_gen() == 2  # an A1 reassignment
        store.wipe()
        assert store.rewrite_gen() == 3
        reader = StoreReader.open(tmp_path / "s.sqlite3")
        try:
            assert reader.rewrite_gen() == 3
        finally:
            reader.close()
    finally:
        store.close()


def _session_of(h, claude, run_id):
    for session in (fx.SESSION, getattr(fx, "SESSION2", None)):
        if session and schema.make_run_id("claude-code", session) == run_id:
            return session
    raise AssertionError("no fixture session for this run")


# --- claims ---------------------------------------------------------------------------------------------------------------------
def test_claims_live_dead_and_unknown(h):
    h.store.append([fx_event()])  # the registry once saw SESSION_DEAD; it is not live
    h.collector.rebuild()
    for session in (a5.SESSION, a5.SESSION_DEAD, a5.SESSION_UNKNOWN):
        h.hook(a5.payload("Notification", session))
    h.pump()
    claims = {e["run_id"]: e["source"]["claim"] for e in h.hook_events()}
    assert claims == {a5.RUN: "live", a5.RUN_DEAD: "dead", a5.RUN_UNKNOWN: "unknown"}
    assert h.collector.ingest.claims == {"dead": 1, "live": 1, "unknown": 1}


def test_a_flagged_only_run_never_needs_attention_and_a_forged_claim_never_reopens_a_dead_run(h):
    h.store.append([fx_event()])
    h.collector.rebuild()
    for session in (a5.SESSION_DEAD, a5.SESSION_UNKNOWN):
        for event in ("SessionStart", "PreToolUse", "Notification", "PermissionRequest", "SubagentStart"):
            h.hook(a5.payload(event, session, tool_use_id=f"toolu_{session[:8]}"))
    h.pump()
    assert len([e for e in h.hook_events() if e["source"]["claim"] != "live"]) >= 10  # stored, flagged
    rows = h.collector.tracker.snapshot()
    assert a5.RUN_UNKNOWN not in rows and projections.needs_attention(rows) == []
    assert rows[a5.RUN_DEAD].status == "idle"  # the registry's observation, untouched by the forged claims
    rebuilt = projections.StatusTracker().feed(h.store.iter_events()).snapshot()
    assert projections.needs_attention(rebuilt) == [] and a5.RUN_UNKNOWN not in rebuilt
    assert json.loads(json.dumps(h.collector.health()))["attention"] == 0
    # no run.started for a claim that is not live (it would pre-empt the registry's own)
    assert [e for e in h.hook_events() if e["type"] == "run.started"] == []


def test_a_live_claim_does_raise_attention(h):
    h.hook(a5.payload("Notification"))
    h.pump()
    items = projections.needs_attention(h.collector.tracker.snapshot())
    assert [i["run_id"] for i in items] == [a5.RUN] and items[0]["reason"] == "waiting_approval"


def test_a_hook_event_never_moves_a_stored_event_to_another_run(tmp_path):
    claude, tool = _transcript_tool(tmp_path)
    h = a5.Harness(tmp_path / "h", live=(a5.RUN_UNKNOWN,))
    try:
        ingest_once(ClaudeTranscriptAdapter(claude, h.salt), h.store, force_flush=True)
        tool_id = tool["data"]["tool_use_id"]
        h.hook(a5.payload("PreToolUse", a5.SESSION_UNKNOWN, tool_use_id=tool_id))  # same id, another (live) session
        h.pump()
        copies = [e for e in h.events() if e["type"] == "tool.started" and e["data"]["tool_use_id"] == tool_id]
        assert len(copies) == 1 and copies[0]["run_id"] == tool["run_id"]
        assert copies[0]["source"]["auth"] == "file-watch"
        # even against a stored copy whose own claim is weak (a path guess, late): the hook copy would win the
        # attribution rule, so only the A5 guard keeps the event where it is
        weak = schema.build_event("tool.started", agent_kind="claude-code", native_key="toolu_weak",
                                  ts="2099-01-01T00:00:00.000Z", observed_ts="2099-01-01T00:00:00.000Z",
                                  run_id=a5.RUN_DEAD, data={"tool_use_id": "toolu_weak", "tool": "Bash"},
                                  source_kind="claude.transcript", adapter_version="1.0.0", attribution="path")
        h.store.append([weak])
        h.hook(a5.payload("PreToolUse", a5.SESSION_UNKNOWN, tool_use_id="toolu_weak"))
        h.pump()
        moved = [e for e in h.events() if e["event_id"] == weak["event_id"]]
        assert len(moved) == 1 and moved[0]["run_id"] == a5.RUN_DEAD
    finally:
        h.close()


def test_session_start_fills_the_registry_run_started_and_never_replaces_it(h):
    registry_started = schema.build_event("run.started", agent_kind="claude-code", native_key=a5.RUN,
                                          ts="2026-11-15T12:00:00.000Z", observed_ts="2026-11-15T12:00:00.000Z",
                                          run_id=a5.RUN, data={"session_id": a5.SESSION, "pid": 4242},
                                          source_kind="claude.registry", adapter_version="1.0.0")
    h.store.append([registry_started])
    h.hook(a5.payload("SessionStart"))
    h.pump()
    stored = [e for e in h.events() if e["type"] == "run.started"]
    assert len(stored) == 1 and stored[0]["source"]["kind"] == "claude.registry"
    assert stored[0]["data"]["pid"] == 4242 and stored[0]["data"]["model"] == "claude-opus-5-5"


# --- pools and limits -------------------------------------------------------------------------------------------------------
def test_the_rate_limit_answers_429(tmp_path):
    clock = [0.0]
    h = a5.Harness(tmp_path, bucket=hook_ingest.TokenBucket(3, 1.0, clock=lambda: clock[0]))
    try:
        assert [h.hook(a5.payload("Stop"))[0] for _ in range(4)] == [200, 200, 200, 429]
        assert json.loads(h.hook(a5.payload("Stop"))[1]) == {"error": "rate limited"}
        clock[0] += 1.0
        assert h.hook(a5.payload("Stop"))[0] == 200
        assert a5.post_ingest(h.port, a5.payload("Stop"), key=bytes(32))[0] == 401  # unauthenticated: no token taken
        assert h.collector.ingest.rejected["rate_limited"] == 2
    finally:
        h.close()


def test_a_flood_past_the_rate_limit_keeps_no_nonce_so_it_cannot_fill_the_cache(tmp_path):
    """A8 (security review L1): the bucket is taken after the MAC and BEFORE the nonce is kept. A token holder sending
    faster than the bucket got 429s that still filled the nonce cache, and every real hook then got 503 for 65 s."""
    clock = [0.0]
    h = a5.Harness(tmp_path, bucket=hook_ingest.TokenBucket(3, 1.0, clock=lambda: clock[0]))
    try:
        answers = [h.hook(a5.payload("Stop"))[0] for _ in range(40)]
        assert answers[:3] == [200, 200, 200] and set(answers[3:]) == {429}
        assert len(h.principal._nonces._seen) == 3  # only the requests the bucket let through
        clock[0] += 1.0
        assert h.hook(a5.payload("Stop"))[0] == 200  # a real hook is not refused as "busy"
    finally:
        h.close()
    # the numbers: at the full rate, the nonces kept within their 65 s stay well under the cache's cap
    kept_s = (2 * channel.WINDOW_MS + channel.NONCE_MARGIN_MS) / 1000
    assert hook_ingest.RATE_BURST + hook_ingest.RATE_PER_S * kept_s < channel.NONCE_CAP



def test_a_replay_or_a_full_cache_spends_no_token_and_a_limited_request_is_accepted_at_most_once(tmp_path):
    """A8 fix round: the bucket is asked only for a new nonce with room to keep it. A replay is 401 and a full cache 503
    without spending a token; a rate-limited request keeps no nonce, so one copy of it can land after the refill, and only
    one."""
    clock = [0.0]
    bucket = hook_ingest.TokenBucket(2, 1.0, clock=lambda: clock[0])
    h = a5.Harness(tmp_path, bucket=bucket)
    try:
        body = json.dumps(a5.payload("Stop")).encode()
        auth = channel.sign_request(a5.INGEST_KEY, "POST", hook_ingest.ROUTE, body)
        assert a5.post_ingest(h.port, None, raw=body, auth=auth)[0] == 200
        assert bucket._tokens == 1.0
        for _ in range(3):  # replays: refused, and the one token left is untouched
            assert a5.post_ingest(h.port, None, raw=body, auth=auth)[0] == 401
        assert bucket._tokens == 1.0
        h.principal._nonces.cap = 1  # full: 503 and still no token spent
        assert a5.post_ingest(h.port, a5.payload("Stop"))[0] == 503
        assert bucket._tokens == 1.0
        h.principal._nonces.cap = channel.NONCE_CAP
        assert h.hook(a5.payload("Stop"))[0] == 200  # the last token
        body2 = json.dumps(a5.payload("Stop")).encode()
        auth2 = channel.sign_request(a5.INGEST_KEY, "POST", hook_ingest.ROUTE, body2)
        assert a5.post_ingest(h.port, None, raw=body2, auth=auth2)[0] == 429  # limited: its nonce is not kept
        clock[0] += 1.0
        assert a5.post_ingest(h.port, None, raw=body2, auth=auth2)[0] == 200  # one copy lands after the refill ...
        clock[0] += 5.0
        assert a5.post_ingest(h.port, None, raw=body2, auth=auth2)[0] == 401  # ... and only one
        assert h.collector.ingest.rejected["rate_limited"] == 1
    finally:
        h.close()


def test_the_nonce_cache_asks_admit_only_for_a_new_nonce_with_room():
    asked = []

    def admit(answer):
        return lambda: asked.append(answer) or answer

    cache = channel.NonceCache(cap=2, wall=lambda: 0, mono=lambda: 0.0)
    assert cache.add("a" * 32, 0, admit(True)) is True
    assert cache.add("a" * 32, 0, admit(True)) is False  # a replay: not asked
    assert cache.add("b" * 32, 0, admit(False)) is False and "b" * 32 not in cache._seen  # refused: not kept
    assert cache.add("b" * 32, 0, admit(True)) is True
    assert cache.add("c" * 32, 0, admit(True)) is False and cache.full  # full: not asked
    assert asked == [True, False, True]

def test_the_bucket_numbers():
    clock = [100.0]
    bucket = hook_ingest.TokenBucket(clock=lambda: clock[0])
    assert hook_ingest.RATE_BURST == 120 and hook_ingest.RATE_PER_S == 40.0
    assert sum(bucket.take() for _ in range(200)) == 120
    clock[0] += 0.5
    assert sum(bucket.take() for _ in range(200)) == 20


def test_claims_that_are_not_live_are_stored_at_most_at_their_own_rate(tmp_path):
    # review R2: made-up sessions at the full ingest rate would fill the store cap and prune the user's real runs
    h = a5.Harness(tmp_path, live=(a5.RUN,))
    try:
        started = time.monotonic()
        for i in range(hook_ingest.FLAGGED_BURST + 20):
            assert h.hook(a5.payload("PreToolUse", a5.SESSION_UNKNOWN, tool_use_id=f"toolu_fl{i}"))[0] == 200
        h.pump()
        elapsed = time.monotonic() - started
        flagged = [e for e in h.hook_events() if e["source"].get("claim") == "unknown"]
        assert hook_ingest.FLAGGED_BURST <= len(flagged) <= hook_ingest.FLAGGED_BURST + elapsed * hook_ingest.FLAGGED_PER_S + 1
        assert h.collector.ingest.rejected["flagged_rate"] >= 20 - elapsed * hook_ingest.FLAGGED_PER_S - 1
        # live claims have no such limit
        for i in range(30):
            h.hook(a5.payload("PreToolUse", a5.SESSION, tool_use_id=f"toolu_lv{i}"))
        h.pump()
        assert len([e for e in h.hook_events() if e["type"] == "tool.started" and e["source"].get("claim") == "live"]) == 30
    finally:
        h.close()


def test_a_full_queue_answers_503_and_drops_nothing_already_queued(tmp_path):
    h = a5.Harness(tmp_path, queue_cap=2)
    try:
        statuses = [h.hook(a5.payload("PreToolUse", tool_use_id=f"toolu_q{i}"))[0] for i in range(3)]
        assert statuses == [200, 200, 503] and h.collector.ingest.rejected["queue_full"] == 1
        h.pump()
        assert len([e for e in h.hook_events() if e["type"] == "tool.started"]) == 2
    finally:
        h.close()


def test_the_ingest_pool_is_capped_and_the_app_routes_keep_working(h):
    pool = h.server.pools["ingest"]
    cap = channel.POOL_CAPS["ingest"]
    taken = [pool.acquire(blocking=False) for _ in range(cap)]  # all slots busy (requests being handled)
    try:
        assert all(taken)
        assert a5.post_ingest(h.port, a5.payload("Stop"))[0] == 503  # the next ingest request: pool full, at once
        started = time.monotonic()
        assert a5.signed(h.port, a5.APP_KEY, "GET", "/health")[0] == 200
        assert time.monotonic() - started < 1.0
        assert h.server.counters.snapshot()["rejected"].get("pool_full", 0) >= 1
    finally:
        for _ in range(cap):
            pool.release()
    assert a5.post_ingest(h.port, a5.payload("Stop"))[0] == 200


def test_slow_senders_do_not_hold_ingest_slots(h):
    # review R3: the slot is taken after the body is in, so connections that trickle (or never send) a body can't
    # starve the hooks; they only hold the general connection slots, until the read deadline
    import socket
    held = []
    try:
        for _ in range(channel.POOL_CAPS["ingest"] + 2):
            sock = socket.create_connection(("127.0.0.1", h.port), timeout=5)
            sock.sendall(f"POST /ingest/claude HTTP/1.1\r\nHost: 127.0.0.1:{h.port}\r\nContent-Type: application/json\r\n"
                         f"Content-Length: 50\r\n\r\n".encode())
            held.append(sock)
        time.sleep(0.3)
        assert a5.post_ingest(h.port, a5.payload("Stop"))[0] == 200
    finally:
        for sock in held:
            sock.close()


def test_a_flood_of_ingest_posts_does_not_delay_signed_health(h):
    stop = threading.Event()
    sent = [0]

    def flood():
        while not stop.is_set():
            try:
                a5.post_ingest(h.port, a5.payload("PreToolUse", tool_use_id=f"toolu_f{sent[0]}"))
                sent[0] += 1
            except OSError:
                pass
    threads = [threading.Thread(target=flood, daemon=True) for _ in range(8)]
    for thread in threads:
        thread.start()
    worst = 0.0
    try:
        time.sleep(0.3)
        for _ in range(20):
            started = time.monotonic()
            status = a5.signed(h.port, a5.APP_KEY, "GET", "/health")[0]
            worst = max(worst, time.monotonic() - started)
            assert status == 200
            time.sleep(0.05)
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=10)
    assert sent[0] > 50 and worst < 0.5, (sent[0], worst)


# --- the token: rotation, reload, fail closed --------------------------------------------------------------------------------
def test_rotation_is_picked_up_without_a_restart(h):
    assert h.hook(a5.payload("Stop"))[0] == 200
    hook_ingest.rotate_ingest_token(h.secret_dir, token_source=lambda n: b"\x07" * n, harden_file=lambda p: None,
                                    check=a5.ok_check)
    new_key = b"\x07" * 32
    assert (h.secret_dir / "ingest-token").read_text(encoding="ascii") == new_key.hex() + "\n"
    assert a5.post_ingest(h.port, a5.payload("Stop"))[0] == 401  # the old token
    assert a5.post_ingest(h.port, a5.payload("Stop"), key=new_key)[0] == 200
    assert h.principal.reloads == 1
    assert not list(h.secret_dir.glob("*.tmp"))


def test_a_token_file_that_becomes_broad_or_vanishes_refuses_everything(h, monkeypatch):
    def broad(path):
        raise winsec.NotPrivate("readable by another principal")
    h.principal._check = broad
    (h.secret_dir / "ingest-token").write_text("ab" * 32 + "\n", encoding="ascii")  # changed: re-checked
    assert a5.post_ingest(h.port, a5.payload("Stop"), key=bytes.fromhex("ab" * 32))[0] == 401
    assert h.principal.reload_failures >= 1
    h.principal._check = a5.ok_check
    assert a5.post_ingest(h.port, a5.payload("Stop"), key=bytes.fromhex("ab" * 32))[0] == 200  # fixed: works again
    (h.secret_dir / "ingest-token").unlink()
    assert a5.post_ingest(h.port, a5.payload("Stop"), key=bytes.fromhex("ab" * 32))[0] == 401


def test_the_token_is_created_like_the_app_secret(tmp_path):
    hardened = []
    key = hook_ingest.ensure_ingest_token(tmp_path, token_source=lambda n: b"\x05" * n, harden_file=hardened.append,
                                          check=a5.ok_check)
    assert key == b"\x05" * 32 and (tmp_path / "ingest-token").read_text(encoding="ascii") == "05" * 32 + "\n"
    assert [p.name for p in hardened] == ["ingest-token.tmp"] and not (tmp_path / "app-secret").exists()
    again = hook_ingest.ensure_ingest_token(tmp_path, token_source=lambda n: b"\x06" * n, harden_file=hardened.append,
                                            check=a5.ok_check)
    assert again == key  # never rewritten
    with pytest.raises(channel.SecretError):
        hook_ingest.ensure_ingest_token(tmp_path, check=lambda p: (_ for _ in ()).throw(winsec.NotPrivate("x")))


def test_a_broad_ingest_token_refuses_to_start_with_exit_2(tmp_path, monkeypatch):
    calls = []

    def check(path):
        calls.append(type(path).__name__ and __import__("pathlib").Path(path).name)
        if __import__("pathlib").Path(path).name == "ingest-token":
            raise winsec.NotPrivate("readable by another principal")
    monkeypatch.setattr(winsec, "check_private", check)
    monkeypatch.setattr(winsec, "harden_dir", lambda p: None)
    monkeypatch.setattr(winsec, "harden_file", lambda p: None)
    store = tmp_path / "mc" / "agents" / "events.sqlite3"
    code = collector.main(["--once", "--no-channel", "--store", str(store), "--secret-dir", str(tmp_path / "mc"),
                           "--claude-dir", str(tmp_path / "claude"), "--claude-data-dir", str(tmp_path / "cdata")],
                          env={"LOCALAPPDATA": str(tmp_path / "lad")})
    assert code == collector.EXIT_SECURITY and "ingest-token" in calls and not store.exists()


def test_health_reports_ingest_counts_only(h):
    h.hook(a5.payload("PreToolUse"))
    h.hook(a5.payload("Stop", a5.SESSION_UNKNOWN))
    h.hook({"hook_event_name": "PreCompact", "session_id": a5.SESSION, "prompt": "CANARY"})
    h.pump()
    ingest = h.collector.health()["ingest"]
    assert ingest["accepted"]["PreToolUse"] == 1 and ingest["accepted"]["Stop"] == 1
    assert ingest["claims"] == {"dead": 0, "live": 1, "unknown": 1} and ingest["rejected"]["ignored"] == 1
    assert set(ingest["last_age_s"]) == {"PreToolUse", "Stop"} and ingest["events"] >= 3

    def numbers_and_labels(value):
        if isinstance(value, dict):
            assert all(isinstance(k, str) and (k in hook_ingest.HOOK_EVENTS or k.isidentifier()) for k in value)
            for v in value.values():
                numbers_and_labels(v)
        else:
            assert isinstance(value, (int, float))
    numbers_and_labels(ingest)
    unsigned = a5.send(h.port, "GET", "/health")
    assert json.loads(unsigned[2]) == {"ok": True}
