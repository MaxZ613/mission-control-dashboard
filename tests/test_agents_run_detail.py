"""Stage 4 B6a: the run detail (core/agents/api.py run_detail, server.py GET /api/agents/run).

What the Agents page's detail panel may show of one run: validated id, one fixed "not found", bounded lists, masking at
every privacy level exactly as /live masks, content never served (planted rows included), and the permission decisions
counted by source and decision with their times. Synthetic data only (tools/demo_agents.py builders, temp stores).
"""

import copy
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from helpers import make_app

from core.agents import api, schema
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

KEY = bytes(range(32))
NOW = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)
MAIN, SUB, WAITING, CLI = (da.run_id("claude-code", 1), da.run_id("claude-code", 1, "agent01"), da.run_id("claude-code", 2),
                           da.run_id("claude-code", 3))
GEMINI = da.run_id("antigravity", 4)
SECRET = "TOPSECRET-content-never-served"


def at(**delta) -> str:
    return to_ts(NOW - timedelta(**delta))


def store_with(tmp_path, events, name="events.sqlite3"):
    path = tmp_path / name
    with Store(path, Salt.fixed()) as store:
        store.append(events)
    return path


def view_of(path, settings=None):
    settings = settings if settings is not None else da.demo_settings()
    return api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc, load_agents_settings=lambda: settings)


@pytest.fixture
def demo(tmp_path):
    return view_of(store_with(tmp_path, da.all_demo_events(NOW)))


def plant(path, event):
    """Write a row the way a hostile writer could (past the schema): the reader must still serve nothing of it."""
    conn = sqlite3.connect(path)
    try:
        conn.execute("INSERT INTO events(event_id, ts, type, run_id, root_run_id, agent_kind, schema_v, body) "
                     "VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                     (event["event_id"], event["ts"], event["type"], event["run_id"], event["root_run_id"],
                      event["agent"]["kind"], json.dumps(event)))
        conn.commit()
    finally:
        conn.close()


def planted(base: dict, **data) -> dict:
    event = copy.deepcopy(base)
    event["event_id"] = schema.make_event_id("claude-code", event["type"], f"planted-{len(json.dumps(data))}-{event['ts']}")
    event["data"].update(data)
    return event


# --- validation and "not found" ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [None, "", "x", "local_x", "../" + MAIN, MAIN.upper(), MAIN + "\n", MAIN + "0", " " + MAIN,
                                 MAIN.replace("-", ""), "a" * 4000, 42, ["list"], "https://example.com/" + MAIN])
def test_an_id_that_is_not_a_uuid_is_not_found(demo, bad):
    assert api.valid_run_id(bad) is None
    assert api.run_detail(demo, bad, "off") is None


def test_an_unknown_uuid_is_not_found_and_a_known_one_is(demo):
    assert api.run_detail(demo, "00000000-0000-4000-8000-000000000000", "off") is None
    assert api.run_detail(demo, MAIN, "off")["run"]["run_id"] == MAIN


def test_a_run_known_only_from_an_unverified_hook_claim_is_not_found(tmp_path):
    path = store_with(tmp_path, da.demo_events(NOW))
    ghost = "11111111-2222-4333-8444-555555555555"
    base = da.started(MAIN, at(minutes=1))
    claim = copy.deepcopy(base)
    claim.update(event_id=schema.make_event_id("claude-code", "run.started", "ghost"), run_id=ghost, root_run_id=ghost)
    claim["source"]["claim"] = "unknown"
    plant(path, claim)
    assert api.run_detail(view_of(path), ghost, "off") is None


def test_a_run_the_tracker_saw_but_the_view_did_not_keep_is_not_found(tmp_path):
    """(fix round) A planted run.status with no status for a new run id reaches the tracker but not the view's meta:
    the answer is the fixed "not found", never a failure."""
    path = store_with(tmp_path, da.demo_events(NOW))
    ghost = "21111111-2222-4333-8444-555555555555"
    event = planted(da.status(MAIN, at(minutes=1), "working"))
    event.update(run_id=ghost, root_run_id=ghost)
    del event["data"]["status"]
    plant(path, event)
    view = view_of(path)
    view.refresh(force=True)
    assert ghost in view.state().tracker._runs and ghost not in view.state().meta
    assert api.run_detail(view, ghost, "off") is None


def test_the_first_event_time_is_read_incrementally_through_the_run_index_and_starts_over_after_a_wipe(tmp_path):
    run = da.run_id("claude-code", 47)
    path = store_with(tmp_path, [da.started(run, at(hours=1)), da.status(run, at(minutes=50), "working")])
    view = view_of(path)
    assert api.run_detail(view, run, "off")["run"]["started"] == at(hours=1)
    assert view._detail_first_ts[run][1] == at(hours=1)
    with Store(path, Salt.fixed()) as store:  # a later row with an earlier time (a backfill): still the minimum
        store.append([da.status(run, at(hours=2), "idle")])
    assert api.run_detail(view, run, "off")["run"]["started"] == at(hours=2)
    with Store(path, Salt.fixed()) as store:  # a newer row with a later time: the minimum stays
        store.append([da.status(run, at(minutes=1), "working")])
    assert api.run_detail(view, run, "off")["run"]["started"] == at(hours=2)
    conn = sqlite3.connect(path)
    try:
        plan = " ".join(str(r) for r in conn.execute("EXPLAIN QUERY PLAN SELECT MIN(ts) FROM events WHERE run_id = ? "
                                                     "AND seq > ?", (run, 1)))
    finally:
        conn.close()
    assert "events_run" in plan and "SCAN events" not in plan.replace("SCAN events USING", "")
    path.unlink()  # wiped and rebuilt: fewer rows, a later first time
    path = store_with(tmp_path, [da.started(run, at(minutes=10))])
    view.refresh(force=True)
    assert api.run_detail(view, run, "off")["run"]["started"] == at(minutes=10)


# --- the route ---------------------------------------------------------------------------------------------------------------
def signed_get(client, path):
    auth = api.sign_api_request(KEY, "GET", path, b"")
    response = client.get(path, headers={"X-MC-Auth": auth})
    response.verified = api.verify_api_response(KEY, auth, response.status_code, response.content,
                                                response.headers.get("X-MC-Auth-Response"))
    return response


@pytest.fixture
def client(tmp_path):
    path = store_with(tmp_path, da.all_demo_events(NOW))
    settings = da.demo_settings()
    config = api.AgentsConfig(KEY, path, None, stream_poll_s=0.05, local_tz=timezone.utc,
                              load_agents_settings=lambda: settings)
    with TestClient(make_app(agents=config, clock=lambda: NOW)) as c:
        yield c


def test_the_route_answers_a_signed_request_with_a_verified_detail_at_the_signed_level(client):
    off = signed_get(client, f"/api/agents/run?id={MAIN}&privacy=off")
    assert off.status_code == 200 and off.verified and off.headers["cache-control"] == "no-store"
    assert off.json()["run"]["project"] == "DemoProject Orion"
    full = signed_get(client, f"/api/agents/run?id={MAIN}&privacy=full")
    assert full.json()["privacy"] == "full" and full.json()["run"]["project"] is None
    default = signed_get(client, f"/api/agents/run?id={MAIN}")  # no level: the most masked answer
    assert default.json()["privacy"] == "full"


@pytest.mark.parametrize("query", ["", "?id=", "?id=local_x", f"?id={MAIN}&id={MAIN}", "?id=00000000-0000-4000-8000-000000000000",
                                   f"?id={MAIN.upper()}", "?id=..%2F..%2Fsecret", f"?id={'a' * 2000}", f"?run={MAIN}"])
def test_every_bad_or_unknown_id_gets_the_same_signed_not_found(client, query):
    response = signed_get(client, "/api/agents/run" + query)
    assert response.status_code == 404 and response.verified
    assert response.json() == {"detail": {"message": "no such run", "error": "not found"}}


def test_the_route_refuses_an_unsigned_request_like_every_agents_route(client):
    response = client.get(f"/api/agents/run?id={MAIN}&privacy=off")
    assert response.status_code == 401 and "X-MC-Auth-Response" not in response.headers


def test_a_failure_inside_is_a_signed_500_that_names_only_the_type(client, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError(SECRET)
    monkeypatch.setattr(api, "run_detail", broken)
    response = signed_get(client, f"/api/agents/run?id={MAIN}&privacy=off")
    assert response.status_code == 500 and response.verified
    assert SECRET not in response.text and response.json()["detail"]["error"] == "RuntimeError"


# --- what the detail says ------------------------------------------------------------------------------------------------------
def test_the_status_history_has_each_transitions_length_and_the_current_one_runs_until_now(demo):
    detail = api.run_detail(demo, MAIN, "off")
    history = detail["transitions"]
    assert [t["status"] for t in history] == ["working", "waiting_approval", "working", "idle", "working"]
    assert history[1] == {"at": at(minutes=70), "status": "waiting_approval", "waiting_for": "permission prompt",
                          "seconds": 120.0}
    assert history[0]["seconds"] == 20 * 60.0
    assert history[-1]["seconds"] == 12 * 60.0  # the current one, until now
    assert detail["transitions_total"] == 5


def test_an_ended_run_has_no_length_for_its_end(tmp_path):
    run = da.run_id("claude-code", 40)
    detail = api.run_detail(view_of(store_with(tmp_path, [da.started(run, at(hours=1)), da.status(run, at(minutes=50), "working"),
                                                           da.ended(run, at(minutes=20), "fail")])), run, "off")
    assert [(t["status"], t["seconds"]) for t in detail["transitions"]] == [("working", 1800.0), ("ended", None)]
    assert detail["run"]["outcome"] == "fail"


def test_tools_are_counted_by_name_with_failures_matched_by_tool_use_id_most_used_first(demo):
    tools = api.run_detail(demo, MAIN, "off")["tools"]
    assert tools == [{"tool": "Read", "calls": 6, "failed": 0, "denied": 0},
                     {"tool": "Bash", "calls": 4, "failed": 1, "denied": 0},
                     {"tool": "Edit", "calls": 3, "failed": 1, "denied": 0},
                     {"tool": da.DEMO_MCP_TOOL, "calls": 2, "failed": 0, "denied": 0}]
    detail = api.run_detail(demo, WAITING, "off")
    assert detail["tools"][0] == {"tool": "Bash", "calls": 3, "failed": 1, "denied": 1}
    assert detail["tool_calls"] == 4 and detail["tools_total"] == 2


def test_a_failure_whose_start_is_not_read_counts_under_other(tmp_path):
    run = da.run_id("claude-code", 41)
    path = store_with(tmp_path, [da.started(run, at(hours=1)), da.tool_ended(run, at(minutes=5), "toolu_lost", False)])
    assert api.run_detail(view_of(path), run, "off")["tools"] == [{"tool": "other", "calls": 0, "failed": 1, "denied": 0}]


def test_the_permission_decisions_are_counted_by_source_and_decision_with_first_and_last_times(demo):
    approvals = api.run_detail(demo, WAITING, "off")["approvals"]
    assert approvals == [
        {"source": "classifier", "decision": "allow", "count": 3, "first": at(minutes=38), "last": at(minutes=31)},
        {"source": "rule", "decision": "allow", "count": 1, "first": at(minutes=34), "last": at(minutes=34)},
        {"source": "user", "decision": "deny", "count": 1, "first": at(minutes=33), "last": at(minutes=33)},
    ]
    assert api.run_detail(demo, MAIN, "off")["approvals"] == []


def test_transcript_decision_words_are_grouped_like_the_docs_and_an_unknown_source_is_other(tmp_path):
    run = da.run_id("claude-code", 42)
    path = store_with(tmp_path, [da.started(run, at(hours=1)), da.decided(run, at(minutes=9), "accept", "user"),
                                 da.decided(run, at(minutes=8), "reject", "user"), da.decided(run, at(minutes=7), "ask", "hook")])
    base = da.decided(run, at(minutes=6), "allow", "user")
    plant(path, planted(base, source="a planted source", decision="maybe"))
    rows = {(a["source"], a["decision"]): a["count"] for a in api.run_detail(view_of(path), run, "off")["approvals"]}
    assert rows == {("user", "allow"): 1, ("user", "deny"): 1, ("hook", "ask"): 1, ("other", "other"): 1}


def test_an_unverified_claim_never_counts_as_a_tool_or_a_decision(tmp_path):
    path = store_with(tmp_path, da.demo_events(NOW))
    for base in (da.tool_started(MAIN, at(minutes=5), "Bash", "toolu_claim1"), da.decided(MAIN, at(minutes=5), "deny", "user")):
        claim = planted(base)
        claim["source"]["claim"] = "dead"
        plant(path, claim)
    detail = api.run_detail(view_of(path), MAIN, "off")
    assert detail["tools"] == [] and detail["approvals"] == []


def test_children_are_one_level_and_named_like_live(demo, tmp_path):
    detail = api.run_detail(demo, MAIN, "off")
    assert [(c["run_id"], c["link"], c["status"]) for c in detail["children"]] == [(SUB, "subagent", "working")]
    assert detail["children_total"] == 1 and detail["children"][0]["model"] == "claude-haiku-5-5"
    grand = da.run_id("claude-code", 1, "agent02")
    path = store_with(tmp_path, da.demo_events(NOW) + [da.started(grand, at(minutes=2), parent=SUB, link="subagent")], "g.sqlite3")
    assert [c["run_id"] for c in api.run_detail(view_of(path), MAIN, "off")["children"]] == [SUB]
    assert api.run_detail(view_of(path), SUB, "off")["run"]["parent_run_id"] == MAIN


def test_tokens_and_cost_are_the_runs_own_with_the_stage_3_label(tmp_path):
    path = store_with(tmp_path, da.all_demo_events(NOW))
    settings = da.demo_settings()
    view = api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc, load_agents_settings=lambda: settings,
                          **api.a6_pricing(billing_path=tmp_path / "billing.json"))
    usage = api.run_detail(view, MAIN, "off")["usage"]
    assert usage["requests"] == 16 and usage["total"] == 6 * 1350 + 10 * 6500
    assert usage["cost"]["label"] == "estimate (subscription)" and usage["cost"]["usd"] is not None
    assert api.run_detail(view, MAIN, "full")["usage"]["cost"]["usd"] is None  # amounts masked at full, as /usage
    assert api.run_detail(view, CLI, "off")["usage"]["requests"] == 0


def test_started_is_the_first_event_or_an_earlier_pruned_summary(tmp_path, demo):
    assert api.run_detail(demo, MAIN, "off")["run"]["started"] == at(days=5, hours=1)
    run = da.run_id("claude-code", 43)
    path = store_with(tmp_path, [da.started(run, at(hours=1))])
    summary = planted(da.started(run, at(minutes=30)))
    summary.update(type="run.summary")
    summary["data"] = {"first_ts": at(days=3), "tool_calls": 12, "events": 20, "input": 0, "output": 0, "cache_read": 0,
                       "cache_write": 0, "replaces_through_seq": 1, "errors": 0, "outcome": "unknown", "days": []}
    plant(path, summary)
    detail = api.run_detail(view_of(path), run, "off")
    assert detail["run"]["started"] == at(days=3) and detail["tool_calls_pruned"] == 12


# --- bounds ----------------------------------------------------------------------------------------------------------------------
def test_every_list_is_bounded_and_says_how_many_there_were(tmp_path):
    run = da.run_id("claude-code", 44)
    events = [da.started(run, at(hours=5))]
    for i in range(64):  # the tracker keeps 64 observations: alternate so each is a transition
        events.append(da.status(run, at(minutes=200 - i), "working" if i % 2 else "idle"))
    for i in range(70):  # 70 distinct (hashed) tools
        events.append(da.tool_started(run, at(minutes=100 - i * 0.5), f"h:{i:016x}", f"toolu_b{i:04d}"))
    for i in range(60):
        child = da.run_id("claude-code", 44, f"agent{i:02d}")
        events.append(da.started(child, at(minutes=60 - i * 0.5), parent=run, link="subagent"))
    detail = api.run_detail(view_of(store_with(tmp_path, events)), run, "off")
    assert len(detail["transitions"]) == api.MAX_DETAIL_TRANSITIONS == 50 and detail["transitions_total"] == 64
    assert detail["transitions"][-1]["at"] == at(minutes=137)  # the newest are kept
    assert len(detail["tools"]) == api.MAX_DETAIL_TOOLS == 50 and detail["tools_total"] == 70
    assert detail["tool_calls"] == 70
    assert len(detail["children"]) == api.MAX_DETAIL_CHILDREN == 50 and detail["children_total"] == 60
    assert detail["partial"] is False


def test_a_run_with_more_events_than_one_request_reads_is_capped_and_keeps_the_newest(tmp_path, monkeypatch):
    run = da.run_id("claude-code", 45)
    events = [da.started(run, at(hours=1))] + [da.tool_started(run, at(minutes=50 - i), "Read" if i < 5 else "Grep",
                                                               f"toolu_p{i:03d}") for i in range(10)]
    path = store_with(tmp_path, events)
    monkeypatch.setattr(api, "MAX_DETAIL_EVENTS", 4)
    detail = api.run_detail(view_of(path), run, "off")
    # (review R2) a cap is not "still reading": it is its own flag, and `partial` stays about the store
    assert detail["events_capped"] is True and detail["partial"] is False
    assert detail["tools"] == [{"tool": "Grep", "calls": 4, "failed": 0, "denied": 0}]
    monkeypatch.setattr(api, "MAX_DETAIL_EVENTS", 10)
    whole = api.run_detail(view_of(path), run, "off")
    assert whole["events_capped"] is False and whole["partial"] is False


def test_the_approval_rows_are_bounded(tmp_path, monkeypatch):
    run = da.run_id("claude-code", 46)
    events = [da.started(run, at(hours=1))]
    for i, source in enumerate(sorted(schema.PERMISSION_SOURCE)):
        for j, decision in enumerate(("allow", "deny", "ask")):
            events.append(da.decided(run, at(minutes=50 - i - j * 0.1), decision, source))
    monkeypatch.setattr(api, "MAX_DETAIL_APPROVALS", 5)
    assert len(api.run_detail(view_of(store_with(tmp_path, events)), run, "off")["approvals"]) == 5


# --- masking and content -----------------------------------------------------------------------------------------------------------
def strings_of(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from strings_of(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings_of(v)
    elif isinstance(value, str):
        yield value


@pytest.mark.parametrize("level", ["semi", "full"])
def test_from_semi_up_no_project_name_title_or_hash_is_served_for_any_demo_run(demo, level):
    for run in (MAIN, SUB, WAITING, CLI, GEMINI):
        text = json.dumps(api.run_detail(demo, run, level))
        for private in (*da.DEMO_PRIVATE, *da.DEMO_HASHES, da.DEMO_MCP_TOOL):
            assert private not in text, (run, level)


def test_masking_matches_live_field_by_field_at_every_level(demo):
    for level in ("off", "semi", "full"):
        live = api.live(demo, level)
        nodes = {n["run_id"]: n for g in live["groups"] for top in g["runs"] for n in [top, *top["children"]]}
        for run in (MAIN, SUB, WAITING, GEMINI):
            detail = api.run_detail(demo, run, level)["run"]
            for field in ("kind", "model", "project", "project_masked", "project_hash", "title", "run_class", "assumed_model",
                          "assumed_basis", "status", "pill", "waiting_for", "since", "link", "desktop_id", "stale"):
                assert detail[field] == nodes[run][field], (level, run, field)


@pytest.mark.parametrize("level", [None, "", "OFF", "none", 3])
def test_an_unknown_privacy_level_is_served_as_full(demo, level):
    detail = api.run_detail(demo, MAIN, level)
    assert detail["privacy"] == "full"
    assert detail == {**api.run_detail(demo, MAIN, "full"), "generated_at": detail["generated_at"]}


def test_desktop_ids_are_served_like_live_null_at_full_and_for_cli_and_antigravity_runs(demo):
    assert api.run_detail(demo, MAIN, "off")["run"]["desktop_id"] == da.demo_desktop_id(1)
    assert api.run_detail(demo, MAIN, "semi")["run"]["desktop_id"] == da.demo_desktop_id(1)
    assert api.run_detail(demo, MAIN, "full")["run"]["desktop_id"] is None
    assert api.run_detail(demo, CLI, "off")["run"]["desktop_id"] is None
    assert api.run_detail(demo, GEMINI, "off")["run"]["desktop_id"] is None


def test_a_childs_desktop_id_and_model_are_masked_like_the_runs_own(tmp_path):
    path = store_with(tmp_path, da.demo_events(NOW) + [da.info(SUB, at(minutes=1), da.demo_desktop_id(9))])
    off = api.run_detail(view_of(path), MAIN, "off")["children"][0]
    assert off["desktop_id"] == da.demo_desktop_id(9) and off["model"] == "claude-haiku-5-5"
    full = api.run_detail(view_of(path), MAIN, "full")["children"][0]
    assert full["desktop_id"] is None and full["model"] is None


def test_a_jump_id_is_served_only_for_a_kind_the_desktop_app_opens_and_only_of_the_right_shape(tmp_path):
    events = da.demo_events(NOW) + [da.info(GEMINI, at(minutes=1), da.demo_desktop_id(8), kind="antigravity")]
    path = store_with(tmp_path, events)
    assert api.run_detail(view_of(path), GEMINI, "off")["run"]["desktop_id"] is None
    plant(path, planted(da.info(MAIN, at(seconds=30), da.demo_desktop_id(1)), desktop_id="local_x/../" + SECRET))
    detail = api.run_detail(view_of(path), MAIN, "off")
    assert detail["run"]["desktop_id"] is None and SECRET not in json.dumps(detail)


def test_a_run_lists_only_its_own_children_never_its_parent(demo):
    assert api.run_detail(demo, SUB, "off")["children"] == []
    assert api.run_detail(demo, SUB, "off")["children_total"] == 0


def summary_of(run, ts, **data) -> dict:
    event = planted(da.started(run, ts))
    event.update(type="run.summary")
    event["event_id"] = schema.make_event_id("claude-code", "run.summary", f"summary-{run}-{ts}")
    event["data"] = {"first_ts": at(days=3), "tool_calls": 0, "events": 1, "input": 0, "output": 0, "cache_read": 0,
                     "cache_write": 0, "replaces_through_seq": 1, "errors": 0, "outcome": "unknown", "days": [], **data}
    return event


def test_summaries_give_the_earliest_start_bounded_call_counts_and_their_tokens(tmp_path):
    run = da.run_id("claude-code", 46)
    path = store_with(tmp_path, [da.started(run, at(hours=1))])
    plant(path, summary_of(run, at(minutes=40), first_ts=at(days=3), tool_calls=schema.MAX_COUNT + 1,
                           days=[[at(days=3)[:10], 100, 20, 0, 0]]))
    plant(path, summary_of(run, at(minutes=30), first_ts=at(days=2), tool_calls=5, days=[[at(days=2)[:10], 7, 3, 0, 0]]))
    detail = api.run_detail(view_of(path), run, "off")
    assert detail["run"]["started"] == at(days=3)  # the earliest, not the last summary read
    assert detail["tool_calls_pruned"] == 5  # a count past the bound is not added
    assert detail["usage"]["total"] == 130 and detail["usage"]["cost"]["usd"] is None  # pruned tokens: counted, unpriced


def test_tools_are_named_at_off_hashes_fold_at_semi_and_everything_folds_at_full(demo):
    names = {level: [t["tool"] for t in api.run_detail(demo, MAIN, level)["tools"]] for level in ("off", "semi", "full")}
    assert names == {"off": ["Read", "Bash", "Edit", da.DEMO_MCP_TOOL], "semi": ["Read", "Bash", "Edit", "other"],
                     "full": ["other"]}
    assert api.run_detail(demo, MAIN, "full")["tools"][0] == {"tool": "other", "calls": 15, "failed": 2, "denied": 0}


DETAIL_KEYS = {"store", "partial", "events_capped", "privacy", "generated_at", "run", "transitions", "transitions_total", "tools", "tools_total",
               "tool_calls", "tool_calls_pruned", "usage", "usage_since", "children", "children_total", "approvals",
               "launch",  # B7: the launch facts (null for a run Mission Control did not launch)
               "scores", "scores_total", "holdout_counts"}  # B8b: numbers and names only
RUN_KEYS = {"run_id", "kind", "model", "project", "project_masked", "project_hash", "title", "agent_type", "run_class", "assumed_model",
            "assumed_basis", "status", "pill", "waiting_for", "since", "seconds_in_status", "outcome", "link",
            "parent_run_id", "desktop_id", "stale", "last_active", "started",
            "background", "eta"}  # 5.2 BG: an idle run's open background work (tests | other | None); 5.2 ETA


def test_planted_content_in_tool_and_approval_rows_never_reaches_the_answer_and_only_known_fields_are_served(tmp_path):
    path = store_with(tmp_path, da.all_demo_events(NOW))
    plant(path, planted(da.tool_started(MAIN, at(minutes=5), "Bash", "toolu_x1"), tool_input={"command": SECRET},
                        file_path=SECRET, tool=SECRET))
    plant(path, planted(da.tool_ended(MAIN, at(minutes=5), "toolu_x1", False), tool_output=SECRET, error_kind=SECRET))
    plant(path, planted(da.decided(MAIN, at(minutes=4), "deny", "user"), reason=SECRET, source=SECRET, decision=SECRET))
    plant(path, planted(da.status(MAIN, at(minutes=3), "working"), status=SECRET, waiting_for=SECRET))
    for level in ("off", "semi", "full"):
        detail = api.run_detail(view_of(path), MAIN, level)
        assert SECRET not in json.dumps(detail)
        assert set(detail) == DETAIL_KEYS and set(detail["run"]) == RUN_KEYS
        assert all(set(t) == {"tool", "calls", "failed", "denied"} for t in detail["tools"])
        assert all(set(a) == {"source", "decision", "count", "first", "last"} for a in detail["approvals"])
        assert all(set(t) == {"at", "status", "waiting_for", "seconds"} for t in detail["transitions"])
        for text in strings_of(detail):
            assert len(text) <= 100, text


def test_a_missing_store_file_after_the_view_read_it_serves_the_detail_without_the_audit_part(tmp_path):
    path = store_with(tmp_path, da.demo_events(NOW))
    view = view_of(path)
    view.refresh(force=True)
    view.refresh = lambda **_k: {"present": True, "partial": False}
    view.opener = lambda _p: None
    detail = api.run_detail(view, MAIN, "off")
    assert detail["partial"] is True and detail["tools"] == [] and detail["run"]["started"] is None
    assert detail["events_capped"] is False
