"""wi-l: the opt-in agent list on POST /ingest/status and agents_status --list (docs/briefs/wi-l-status-list.md).

Under test: the body rule (`list` exactly true; unknown keys still refused), the answer without `list` pinned byte for byte
(with and without request ids), the row shape (exact keys, every value in its enum or range), no leak (a planted title,
auto title, path, session, run and desktop id never appear in the answer bytes, even with titles on), the label (the
user's project label, "#" + 6 hex, a subagent's type word, the launch repo's project first), each status and reason (the
stuck rule; a launch request), the order and its tie-break, the cap (30 of 40), the exclusions (the enterprise install and
its children, a claude-code-3p run, runs HR hid, a loop's family folded into one loop row, the launcher's script runs
never stuck), the per-refresh cache (pruned, reset on a rebuild, bounded reads), the answer bound with worst-case rows,
the collector's writer wiring end to end; and the tool: --list with and without --json, row cleaning, a tampered row
failing the proof, --list with --request, --app --list refused. Temp stores and temp tokens only: never the real app,
collector, token or secret.
"""

import dataclasses
import http.server
import json
import threading
import uuid
from datetime import datetime, timedelta, timezone

import agents_a5_fixtures as a5
import pytest

from core.agents import agents_settings, api, channel, desk, schema
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import agents_status as tool
from tools import demo_agents as da

NOW = datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc)
CANARY = "CANARYwil"
RID = "0a1b2c3d-0000-4000-8000-0000000000aa"
RID2 = "0a1b2c3d-0000-4000-8000-0000000000bb"
L1 = "ab12cd34-0000-4000-8000-000000000001"
SESSION = "1b6f8c1e-2f3a-4b5c-8d9e-0a1b2c3d4e5f"
ATLAS, BETA_HASH, GAMMA = "h:aaaaaaaaaaaaaaaa", "h:bbbbbbbbbbbbbbbb", "h:cccccccccccccccc"
SETTINGS = agents_settings.AgentsSettings(labels={ATLAS: "Atlas"}, titles=True, status="file")


def at(seconds: float) -> str:
    return to_ts(NOW - timedelta(seconds=seconds))


def run(n: int, kind: str = "claude-code") -> str:
    return da.run_id(kind, 700 + n)


class Coll:
    """What collector_counts reads from the collector: its settings, its turns=False tracker and its store."""

    def __init__(self, store, events, settings=SETTINGS):
        self.store, self.settings = store, settings
        self.tracker = pj.StatusTracker(turns=False).feed(events)


def parts_of(coll, now=NOW):
    return sr.collector_counts(coll, coll.tracker.snapshot(now, relevant_only=True), now)


class FakeLauncher:
    def __init__(self, launches=(), requests=()):
        self.launches, self.requests = list(launches), list(requests)

    def snapshot(self):
        return {"ok": True, "launches": [dict(x) for x in self.launches], "requests": [dict(r) for r in self.requests]}


def open_ask(request_id, age=60.0, template="implementer"):
    return {"request_id": request_id, "template_id": template, "repo": "h:" + "c" * 16,
            "brief": f"docs/briefs/{CANARY}.md", "slot": 4, "model": "opus", "parent_launch": None,
            "claimed_session": SESSION, "created_at": at(age), "age_s": age, "expires_in_s": 86000.0}


def script_launch(run_id):
    return {"launch_id": L1, "run_id": run_id, "template_id": "stage-end-checks", "status": "running", "kind": "script",
            "started_at": at(3600), "repo": f"C:\\{CANARY}\\repo", "report_path": f"docs/{CANARY}.md"}


def service(path, parts, launcher_obj=None):
    return sr.StatusService(store_path=path, launcher=lambda: launcher_obj, counts=lambda: parts,
                            wall=lambda: NOW.timestamp())


def listed(store, events, settings=SETTINGS, launcher_obj=None, ids=()):
    store.append(events)
    parts = parts_of(Coll(store, events, settings))
    return service(store.path, parts, launcher_obj).answer(list(ids), listing=True)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def info(run_id, ts, *, title=None, instance=None, desktop=1):
    data = {"desktop_id": da.demo_desktop_id(desktop)}
    if title:
        data["title"] = title
    if instance:
        data["instance"] = instance
    return da._event("run.info", kind="claude-code", key=f"{run_id}:{ts}", ts=ts, run=run_id, data=data,
                     source="claude.desktop-index")


def script(run_id, etype, ts, data, *, source="launcher", auth="internal", native=None):
    return da._script_event(etype, run_id, ts, native or f"{run_id}:{etype}:{ts}", data, source=source, auth=auth)


def board():
    """Approval (Atlas, 5 min), input ("l:Beta", 2 min), a failure (#cccccc, 10 min), a stuck run (25 min quiet), two
    working runs (6 min and 30 s), an Explore subagent of the 30 s one (50 s), an idle run (100 s). A title, an auto title
    and a desktop title are planted on the approval run."""
    a, b, c, d, e, f, g = (run(n) for n in range(1, 8))
    s = da.run_id("claude-code", 701, "agent-explore")
    events = [da.started(a, at(3600), project=ATLAS), da.status(a, at(300), "waiting_approval", "permission prompt"),
              da.title_event(a, at(3000), f"{CANARY} custom", kind="claude-code", source="custom-title"),
              info(a, at(2900), title=f"{CANARY} desktop"),
              da.started(b, at(3600), project="l:Beta"), da.status(b, at(120), "waiting_input", "input needed"),
              da.started(c, at(3600), project=GAMMA), da.status(c, at(900), "working"), da.ended(c, at(600), "fail"),
              da.started(d, at(3600), project=BETA_HASH), da.status(d, at(1500), "working"),
              da.started(e, at(3600), project=ATLAS), da.status(e, at(30), "working"),
              da.started(s, at(3600), parent=e, link="subagent", extra={"agent_type": "Explore"}),
              da.status(s, at(50), "working"),
              da.started(f, at(3600), project=ATLAS), da.status(f, at(400), "working"),
              da.started(g, at(3600), project=ATLAS), da.status(g, at(100), "idle")]
    return events, {"a": a, "b": b, "c": c, "d": d, "e": e, "f": f, "g": g, "s": s}


def plain(row):
    """A served row without wi-n's ref and parent (and 5.2 BG's background, 5.2 ETA's eta, 5.2 BW's work_*, 5.2 CM's
    token)."""
    return {k: v for k, v in row.items() if k not in ("ref", "parent", "background", "eta", "work_ended_at",
                                                      "work_label", "family", "token")}


def untoken(rows):
    """5.2 CM: the served rows without their desk token (each one checked against the token pattern first)."""
    assert all(desk.TOKEN_RX.fullmatch(r["token"]) for r in rows)
    return [{k: v for k, v in r.items() if k != "token"} for r in rows]


def strings_in(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from strings_in(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings_in(v)
    elif isinstance(value, str):
        yield value


# --- the body ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("body", [{"list": False}, {"list": 1}, {"list": "true"}, {"list": None}, {"list": [True]},
                                  {"list": True, "session": SESSION}, {"privacy": "off", "list": True},
                                  {"list": True, "request_ids": "x"}, None, []])
def test_list_other_than_true_or_an_unknown_key_is_a_bad_request(body):
    assert sr.parse_body(body) is None


def test_list_true_is_understood_with_and_without_ids():
    assert sr.parse_body({"list": True}) == ([], True)
    assert sr.parse_body({"list": True, "request_ids": [RID, RID]}) == ([RID], True)
    assert sr.parse_body({}) == ([], False) and sr.parse_body({"request_ids": [RID]}) == ([RID], False)
    assert sr.parse_ids({"list": True}) is None  # parse_ids itself still knows only request_ids


# --- without list: byte for byte -------------------------------------------------------------------------------------------
# wi-n: the counts gain waiting, idle, your_turn and needs_you.decision (additive keys; nothing else moves)
PINNED_NO_IDS = ('{"counts":{"done":0,"idle":0,"needs_you":{"approval":1,"decision":0,"failed":0,"input":0,"launch_request":1,'
                 '"stuck":1,"total":3},"stuck":1,"waiting":0,"working":2,"your_turn":0},"launcher":true,"ok":true,'
                 '"partial":false,"requests":[],"store":"absent"}')
PINNED_IDS = ('{"counts":{"done":0,"idle":0,"needs_you":{"approval":1,"decision":0,"failed":0,"input":0,"launch_request":1,'
              '"stuck":1,"total":3},"stuck":1,"waiting":0,"working":2,"your_turn":0},"launcher":true,"ok":true,"partial":false,"requests":[{"launch_status":null,'
              '"launches":[],"request_id":"0a1b2c3d-0000-4000-8000-0000000000aa","state":"open"},{"launch_status":null,'
              '"launches":[],"request_id":"0a1b2c3d-0000-4000-8000-0000000000bb","state":"unknown"}],"store":"absent"}')


def pinned_parts():
    """Counts' parts with candidates present (as the writer leaves them): without `list` none of them is served."""
    cand = sr.Candidate("r1", "Atlas", "claude", "needs_you", "approval", 60.0)
    return {"approval": 1, "input": 0, "failed": 0, "working": 2, "stuck_ids": frozenset({"r2"}),
            "agents": (cand, sr.Candidate("r2", "#cccccc", "claude", "stuck", None, 900.0))}


@pytest.mark.parametrize("ids, pinned", [([], PINNED_NO_IDS), ([RID, RID2], PINNED_IDS)])
def test_without_list_the_answer_is_byte_for_byte_what_it_was(ids, pinned):
    svc = service(None, pinned_parts(), FakeLauncher(requests=[open_ask(RID)]))
    raw = json.dumps(svc.answer(ids), separators=(",", ":"), sort_keys=True)  # the channel's own serialisation
    assert raw == pinned
    listed_raw = json.loads(json.dumps(svc.answer(ids, listing=True)))
    # list adds its keys only: the rows, and (5.2 CM) the desk's `oldest` and `capabilities`
    assert {k: v for k, v in listed_raw.items() if k not in ("agents", "oldest", "capabilities")} == json.loads(pinned)
    # no your-turn row here: `oldest` is null (the user's rule: the desk acts on your-turn rows only, 2026-12-01)
    assert listed_raw["oldest"] is None
    assert listed_raw["capabilities"] == ["seen", "snooze", "focus", "open", "undo", "reply"]  # (5.2 RP: reply)


# --- row shape, labels, no leak --------------------------------------------------------------------------------------------
def test_each_row_has_exactly_the_fixed_fields_within_their_enums_and_ranges(store):
    events, _r = board()
    rows = listed(store, events)["agents"]
    assert rows
    for row in rows:
        assert set(row) == {"label", "kind", "status", "minutes", "reason", "ref", "parent", "background", "eta",
                            "work_ended_at", "work_label", "family", "token"}  # (5.2 BW: + work_*; 5.2 CM: + token)
        assert desk.TOKEN_RX.fullmatch(row["token"]) and len(row["token"]) == desk.TOKEN_HEX
        assert row["kind"] in sr.ROW_KINDS and row["status"] in sr.ROW_STATUSES
        assert type(row["minutes"]) is int and 0 <= row["minutes"] <= sr.MAX_MINUTES
        assert (row["reason"] in sr.ROW_REASONS) if row["status"] == "needs_you" else row["reason"] is None
        assert tool.clean_agent(row) == row  # what the route serves passes the tool's cleaning


def test_the_rows_their_order_statuses_reasons_and_labels(store):
    """needs_you (waits, then failures; longest first), then stuck, then working (longest first), then idle; labels from the project label,
    "#" + 6 hex, a user label as written and a subagent's type word; the planted titles never."""
    events, _r = board()
    got = [(r["label"], r["kind"], r["status"], r["minutes"], r["reason"]) for r in listed(store, events)["agents"]]
    assert got == [("Atlas", "claude", "needs_you", 5, "approval"), ("Beta", "claude", "needs_you", 2, "input"),
                   ("#cccccc", "claude", "needs_you", 10, "failure"), ("#bbbbbb", "claude", "stuck", 25, None),
                   ("Atlas", "claude", "working", 6, None), ("Atlas (Explore)", "claude", "working", 0, None),
                   ("Atlas", "claude", "working", 0, None), ("Atlas", "claude", "idle", 1, None)]


def test_no_title_path_or_id_ever_leaves_even_with_titles_on(store):
    events, r = board()
    asks = [open_ask(RID2)]
    body = listed(store, events, launcher_obj=FakeLauncher(launches=[script_launch(r["d"])], requests=asks),
                  ids=[RID2])
    raw = json.dumps(body)
    assert SETTINGS.titles is True and CANARY.lower() not in raw.lower()  # titles, auto titles, paths, briefs
    for planted in [*r.values(), SESSION, da.demo_desktop_id(1), "h:", "\\", "docs/", L1]:
        assert planted not in raw, planted
    labels = {row["label"] for row in body["agents"]}
    assert labels <= {"Atlas", "Beta", "#bbbbbb", "#cccccc", "Atlas (Explore)", "implementer"}
    allowed = set(sr.ROW_KINDS) | set(sr.ROW_STATUSES) | set(sr.ROW_REASONS) | labels | {RID2}
    assert all(s in allowed or s.isidentifier() or s in ("ok", "absent", "open")
               for s in strings_in(untoken(body["agents"])))  # 5.2 CM: the tokens are checked by their pattern


def test_a_label_the_settings_name_and_one_redaction_would_touch(store):
    key = "sk-ant-" + "a" * 30
    events = [da.started(run(1), at(3600), project=ATLAS), da.status(run(1), at(30), "working"),
              da.started(run(2), at(3600), project="l:AKIA" + "B" * 16), da.status(run(2), at(20), "working"),
              da.started(run(3), at(3600), project=ATLAS, extra={"agent_type": "Plan"}),
              da.status(run(3), at(10), "working")]
    settings = agents_settings.AgentsSettings(labels={ATLAS: "Renamed ok"}, status="file")
    rows = listed(store, events, settings)["agents"]
    # a key-shaped label is no project here; a top-level run's agent type is no part of its name (the page's rule)
    assert [r["label"] for r in rows] == ["Renamed ok", sr.NO_PROJECT, "Renamed ok"]
    assert key not in json.dumps(rows)


def test_the_launch_repo_s_project_comes_first_and_a_child_inherits(store):
    launched = run(1)
    child = da.run_id("claude-code", 701, "agent-x")
    events = [da._event("run.launched", kind="claude-code", key=f"launch:{L1}", ts=at(3600), run=launched,
                        data=launched_data(), source="launcher"),
              da.started(launched, at(3500), project=GAMMA), da.status(launched, at(30), "working"),
              da.started(child, at(3500), parent=launched, link="subagent"), da.status(child, at(20), "working")]
    rows = listed(store, events)["agents"]
    assert [r["label"] for r in rows] == ["Atlas", "Atlas"]  # the launch's project (Atlas), not the worktree's


def launched_data():
    return {"launch_id": L1, "template_id": "implementer", "template_version": "a" * 64, "pipeline_id": None,
            "step": "implementer", "params": {}, "base_commit": "b" * 40, "branch": "h:" + "d" * 16,
            "repo": "h:" + "e" * 16, "cli_version": "2.0.0", "model": "claude-opus-5-5", "permission_mode": "default",
            "max_turns": 50, "limits": {"wall_s": 3600, "max_runs": 3}, "fix_round": 0, "controllable": ["stop"],
            "session_id": SESSION, "may_run_commands": False, "project": ATLAS}


def test_the_restated_helpers_agree_with_the_api():
    settings = agents_settings.AgentsSettings(labels={ATLAS: "Atlas"}, status="file")
    for label in (ATLAS, GAMMA, "l:Beta", "x", None, 7, "h:short"):
        assert sr.project_text(label, settings) == api._project_text(label, settings)
    for data in ({"agent_type": "Explore"}, {"agent_type": "my-own"}, {"subagent_type": "coder"},
                 {"subagent_type": "other", "agent_type": "Plan"}, {}, {"agent_type": ""}):
        assert sr.agent_type_word(data) == api.agent_type_word(data)
    assert (sr.MAX_INHERIT, sr.CUSTOM_AGENT_TYPE, sr.CLIENT_SCRIPT_SOURCE) == (api.MAX_INHERIT, api.CUSTOM_AGENT_TYPE,
                                                                               api.CLIENT_SCRIPT_SOURCE)
    assert (tool.ROW_KINDS, tool.ROW_STATUSES, tool.ROW_REASONS) == (sr.ROW_KINDS, sr.ROW_STATUSES, sr.ROW_REASONS)
    assert (tool.MAX_ROWS, tool.MAX_MINUTES) == (sr.MAX_AGENT_ROWS, sr.MAX_MINUTES)


# --- statuses and reasons --------------------------------------------------------------------------------------------------
def test_a_launch_request_is_a_needs_you_row_and_a_stuck_run_is_stuck_not_needs_you(store):
    events, _r = board()
    asks = [open_ask(RID, age=7200.0), open_ask(RID2, age=30.0, template="Bad Name")]
    body = listed(store, events, launcher_obj=FakeLauncher(requests=asks))
    rows = body["agents"]
    assert untoken(rows)[2] == {"label": "implementer", "kind": "launch", "status": "needs_you", "minutes": 120,
                       "reason": "request", "ref": 2, "parent": None, "background": None, "eta": None,
                       "work_ended_at": None, "work_label": None, "family": None}  # (5.2 BW: + work_ended_at, work_label)
    assert {"label": "other", "kind": "launch", "status": "needs_you", "minutes": 0, "reason": "request"} \
        in [plain(r) for r in rows]
    stuck_rows = [r for r in rows if r["status"] == "stuck"]
    assert [plain(r) for r in stuck_rows] == [{"label": "#bbbbbb", "kind": "claude", "status": "stuck", "minutes": 25,
                                               "reason": None}]
    assert body["counts"]["needs_you"]["stuck"] == 1  # the badge counts it under needs you; the row says stuck
    assert not {r["reason"] for r in rows} & {"stuck", "decision"}  # in the enum, unused (module docstring)


def test_minutes_are_capped():
    cands = (sr.Candidate("r", "x", "claude", "idle", None, 10.0 ** 9),)
    assert sr.agent_rows({"agents": cands}, [])[0]["minutes"] == sr.MAX_MINUTES
    assert sr.agent_rows({"agents": cands}, [{"request_id": RID, "template_id": "a", "age_s": "9"}])[0]["minutes"] == 0


def test_within_needs_you_the_waits_come_before_requests_and_failures():
    cands = (sr.Candidate("f", "fail", "claude", "needs_you", "failure", 9000.0),
             sr.Candidate("i", "in", "claude", "needs_you", "input", 60.0),
             sr.Candidate("a", "app", "claude", "needs_you", "approval", 120.0))
    rows = sr.agent_rows({"agents": cands}, [open_ask(RID, age=600.0)])
    assert [r["label"] for r in rows] == ["app", "in", "implementer", "fail"]


def test_no_candidates_is_null_not_an_empty_list():
    """Review R4: before the writer's first list (or after it failed) the answer says "not known", never "nothing"."""
    assert sr.agent_rows(None, [open_ask(RID)]) is None and sr.agent_rows({"agents": None}, []) is None
    assert sr.agent_rows({"agents": ["junk"]}, []) is None and sr.agent_rows({"agents": ()}, []) == []


def test_an_antigravity_run_is_listed_as_antigravity(store):
    ag = da.run_id("antigravity", 701)
    events = [da.started(ag, at(3600), kind="antigravity", project=ATLAS),
              da.status(ag, at(30), "working", kind="antigravity")]
    assert [(r["label"], r["kind"]) for r in listed(store, events)["agents"]] == [("Atlas", "antigravity")]


# --- the cap and the tie-break ----------------------------------------------------------------------------------------------
def test_thirty_rows_of_forty_runs_the_longest_kept(store):
    events = []
    for n in range(40):
        events += [da.started(run(n), at(3600), project=ATLAS), da.status(run(n), at(60 * n + 30), "working")]
    events = [e for e in events]
    rows = listed(store, events)["agents"]
    assert len(rows) == sr.MAX_AGENT_ROWS == 30
    minutes = [r["minutes"] for r in rows]
    assert minutes == sorted(minutes, reverse=True) and minutes[-1] == 10 and minutes[0] == 39


def test_equal_time_falls_back_to_a_stable_never_served_key():
    a = sr.Candidate("b-run", "One", "claude", "working", None, 60.0)
    b = sr.Candidate("a-run", "Two", "claude", "working", None, 60.0)
    assert [r["label"] for r in sr.agent_rows({"agents": (a, b)}, [])] == ["Two", "One"]
    assert [r["label"] for r in sr.agent_rows({"agents": (b, a)}, [])] == ["Two", "One"]


# --- the exclusions --------------------------------------------------------------------------------------------------------
def test_the_enterprise_install_and_its_children_are_never_listed_though_counted(store):
    ent, child, grand, p3 = run(1), da.run_id("claude-code", 701, "agent-a"), da.run_id("claude-code", 701, "agent-b"), \
        da.run_id("claude-code-3p", 9)
    events = [da.started(ent, at(3600), project=ATLAS), da.status(ent, at(30), "working"),
              info(ent, at(3000), instance="enterprise"),
              da.started(child, at(3600), parent=ent, link="subagent"), da.status(child, at(20), "working"),
              da.started(grand, at(3600), parent=child, link="subagent"), da.status(grand, at(10), "working"),
              da.started(p3, at(3600), kind="claude-code-3p", project=ATLAS),
              da.status(p3, at(30), "waiting_approval", "permission prompt", kind="claude-code-3p"),
              da.started(run(2), at(3600), project="l:Mine"), da.status(run(2), at(40), "working")]
    body = listed(store, events)
    assert [r["label"] for r in body["agents"]] == ["Mine"]
    assert body["counts"]["working"] == 4 and body["counts"]["needs_you"]["approval"] == 1  # the counts include them


def test_a_later_index_entry_without_the_mark_never_unmarks_a_run(store):
    ent = run(1)
    events = [da.started(ent, at(3600)), da.status(ent, at(30), "working"), info(ent, at(3000), instance="enterprise"),
              info(ent, at(100), desktop=2)]  # the newest run.info has no instance: the first page still has the mark
    assert listed(store, events)["agents"] == []


def test_the_tracker_s_mark_counts_and_stays_after_a_rescan_past_the_first_page(store, monkeypatch):
    """A mark beyond the first page reaches the list through the tracker's latest run.info; a newer entry without it,
    and the rescan that follows, never unmark the run (api's rule: sticky)."""
    ent = run(1)
    monkeypatch.setattr(sr, "META_PAGE", 2)
    monkeypatch.setattr(sr, "META_INFO_PAGES", 1)  # the search (events 3-4) stops short of the mark (event 6)
    clock = [1000.0]
    monkeypatch.setattr(sr.time, "monotonic", lambda: clock[0])
    first = [da.started(ent, at(3600)), da.status(ent, at(30), "working")] \
        + [da.usage(ent, at(3500 - i), 900 + i) for i in range(3)] + [info(ent, at(3000), instance="enterprise")]
    store.append(first)
    coll = Coll(store, first)
    calls = []
    real = store.events
    monkeypatch.setattr(store, "events", lambda *a, **k: meta_read(a, k) and calls.append(1) or real(*a, **k))
    assert parts_of(coll)["agents"] == ()  # only the tracker's latest run.info has the mark
    assert len(calls) == 1  # the first page only: the tracker's mark makes the search needless
    newer = info(ent, at(20), desktop=2)
    store.append([newer])
    coll.tracker.feed([newer])
    clock[0] += sr.META_RESCAN_S  # (no project: the run is read again)
    assert parts_of(coll)["agents"] == ()
    assert coll.status_meta.items[ent].read_at == clock[0]  # it was read again, and kept its mark
    assert len(calls) == 2  # the rescan read its first page only


def meta_read(a, k) -> bool:
    """A store read of the meta cache (not wi-n's turn catch-up, which reads TURN_PAGE events at a time)."""
    return (a[1] if len(a) > 1 else k.get("limit")) != sr.TURN_PAGE


def test_a_run_whose_parent_is_not_read_yet_is_not_listed(store, monkeypatch):
    parent, child = run(1), da.run_id("claude-code", 701, "agent-c")
    events = [da.started(parent, at(3600), project=ATLAS), da.status(parent, at(30), "working"),
              da.started(child, at(3600), parent=parent, link="subagent"), da.status(child, at(20), "working")]
    store.append(events)
    coll = Coll(store, events)
    rows = coll.tracker.snapshot(NOW, relevant_only=True)
    ordered = {child: rows[child], parent: rows[parent]}  # the child is met (and read) first
    monkeypatch.setattr(sr, "META_READS", 1)
    assert sr.collector_counts(coll, ordered, NOW)["agents"] == ()
    monkeypatch.setattr(sr, "META_READS", 256)
    assert [c.label for c in sr.collector_counts(coll, ordered, NOW)["agents"]] == ["Atlas", "Atlas"]


def test_a_run_hr_hid_is_left_out_as_the_counts_leave_it_out(store):
    events, r = board()
    settings = dataclasses.replace(SETTINGS, hidden_runs=((r["a"], at(10)), (r["e"], at(10))))
    body = listed(store, events, settings)
    labels = [(x["label"], x["status"]) for x in body["agents"]]
    assert ("Atlas", "needs_you") not in labels and ("Atlas (Explore)", "working") not in labels  # e's child too
    assert len(body["agents"]) == 5 and body["counts"]["needs_you"]["approval"] == 0


def loop_events():
    loop, child = da.run_id("script", 1), da.run_id("claude-code", 702)
    return [script(loop, "run.started", at(3600), {"session_id": RID}),
            script(loop, "loop.started", at(3600), {"version": 1, "iterations": 3, "best_of": 1, "cost_cap_usd": 5.0},
                   native=f"loop:{loop}:started"),
            script(loop, "run.status", at(90), {"status": "working"}),
            da.started(child, at(3600), parent=loop, link="loop"),
            da.status(child, at(60), "waiting_approval", "permission prompt")], loop, child


def test_a_loop_s_family_is_listed_under_its_loop_row(store):
    """wi-n (was wi-l's fold): the page's board shows a loop's own sessions under the loop, so the list does too, by
    parent ref. A session waiting for approval inside the loop is the loop's work ("working"), never needs you: the
    page leaves it off the attention list, and the counts fold it the same way."""
    events, _loop, _child = loop_events()
    body = listed(store, events)
    assert untoken(body["agents"]) == [
        {"label": sr.NO_PROJECT, "kind": "loop", "status": "working", "minutes": 1, "reason": None, "ref": 0,
         "parent": None, "background": None, "eta": None, "work_ended_at": None, "work_label": None, "family": None},
        {"label": sr.NO_PROJECT, "kind": "claude", "status": "working", "minutes": 1, "reason": None, "ref": 1,
         "parent": 0, "background": None, "eta": None, "work_ended_at": None, "work_label": None, "family": None}]
    assert body["counts"]["needs_you"]["approval"] == 0 and body["counts"]["waiting"] == 1  # (Running now's pill)


def test_a_flood_of_failing_client_scripts_never_pushes_an_approval_out(store):
    """Review R1: any ingest-token holder can make script runs (/ingest/report). Like the badge (api._attention_rows),
    a client's script run never needs the user, so 40 of them failing leave the approval on the list."""
    events = [da.started(run(1), at(3600), project=ATLAS), da.status(run(1), at(300), "waiting_approval",
                                                                      "permission prompt")]
    for n in range(40):
        rid = da.run_id("script", 50 + n)
        events += [script(rid, "run.started", at(3600), {"session_id": str(uuid.UUID(int=n + 1))},
                          source="script.client", auth="ingest-token"),
                   script(rid, "run.ended", at(3000 + n), {"outcome": "fail"}, source="script.client",
                          auth="ingest-token")]
    body = listed(store, events)
    assert [plain(r) for r in body["agents"]] == [{"label": "Atlas", "kind": "claude", "status": "needs_you",
                                                   "minutes": 5, "reason": "approval"}]
    assert body["counts"]["needs_you"]["failed"] == 0  # wi-n: the counts follow the badge too


def test_a_flood_of_real_failures_still_lists_the_approval_first(store):
    events = [da.started(run(1), at(3600), project=ATLAS), da.status(run(1), at(60), "waiting_approval",
                                                                     "permission prompt")]
    for n in range(2, 42):
        events += [da.started(run(n), at(7200), project=GAMMA), da.status(run(n), at(7000), "working"),
                   da.ended(run(n), at(3000 + n), "fail")]
    rows = listed(store, events)["agents"]
    assert len(rows) == 30 and rows[0]["reason"] == "approval" and {r["reason"] for r in rows[1:]} == {"failure"}


def test_no_script_run_is_ever_stuck_and_the_counts_keep_their_rule(store):
    mine, client = da.run_id("script", 2), da.run_id("script", 3)
    events = [script(mine, "run.started", at(3600), {"session_id": RID}),
              script(mine, "run.status", at(1500), {"status": "working"}),
              script(client, "run.started", at(3600), {"session_id": RID2, "script_name": "probe"},
                     source="script.client", auth="ingest-token"),
              script(client, "run.status", at(1200), {"status": "working"}, source="script.client",
                     auth="ingest-token")]
    body = listed(store, events, launcher_obj=FakeLauncher(launches=[script_launch(mine)]))
    # the badge's rule (api.b4_attention): no script run is ever stuck; each shows its plain status
    assert [(r["kind"], r["status"], r["minutes"]) for r in body["agents"]] == [("launch", "working", 25),
                                                                                ("launch", "working", 20)]
    assert body["counts"]["stuck"] == 0  # wi-n: the counts follow the badge too (no script run is stuck)
    assert "probe" not in json.dumps(body)  # a script's own name is a title: never served


def test_other_agent_kinds_have_the_word_other():
    meta = sr.RunMeta(0.0)
    for kind, word in (("claude-code", "claude"), ("antigravity", "antigravity"), ("codex", "other"),
                       ("other", "other"), ("claude-code-3p", None), (None, None), (7, None)):  # wi-n: "other"
        meta.kind = kind
        assert sr.row_kind(meta) == word
    meta.kind = "script"
    assert sr.row_kind(meta) == "launch"
    meta.loop = True
    assert sr.row_kind(meta) == "loop" and sr.row_kind(None) is None


def test_a_hook_claim_never_shapes_a_row_s_facts(store):
    claimed = da._event("run.started", kind="claude-code", key=run(1) + ":claim", ts=at(3600), run=run(1),
                        data={"project_label": "l:Forged", "agent_type": "Plan"}, source="claude.hook")
    claimed["source"]["claim"] = "unknown"  # a hook claim the collector could not cross-check
    events = [claimed, da.started(run(1), at(3500), project=ATLAS), da.status(run(1), at(30), "working")]
    store.append(events)
    meta = sr.read_meta(store, run(1), 0.0)
    assert meta.project == ATLAS and meta.kind == "claude-code" and meta.agent_type is None


# --- the per-refresh cache -------------------------------------------------------------------------------------------------
def test_the_cache_keeps_only_runs_on_the_rows_and_a_rebuild_empties_it(store):
    events, r = board()
    store.append(events)
    coll = Coll(store, events)
    parts_of(coll)
    assert set(coll.status_meta.items) <= set(coll.tracker.snapshot(NOW, relevant_only=True))
    assert r["a"] in coll.status_meta.items
    old = coll.status_meta
    coll.tracker = pj.StatusTracker(turns=False).feed(events)  # Collector.rebuild: a new tracker
    parts_of(coll)
    assert coll.status_meta is not old
    assert r["g"] in coll.status_meta.items and r["c"] in coll.status_meta.items
    later = NOW + timedelta(days=3)  # the idle run is stale, the failure out of its window: no row, not kept
    parts_of(coll, later)
    assert r["g"] not in coll.status_meta.items and r["c"] not in coll.status_meta.items
    assert r["a"] in coll.status_meta.items  # (still waiting for approval: waits never go stale)


def test_reads_are_bounded_per_refresh_and_an_unread_run_is_not_listed(store, monkeypatch):
    events, _r = board()
    store.append(events)
    coll = Coll(store, events)
    calls = []
    real = store.events
    monkeypatch.setattr(store, "events", lambda *a, **k: meta_read(a, k) and calls.append(1) or real(*a, **k))
    monkeypatch.setattr(sr, "META_READS", 2)
    first = parts_of(coll)
    assert len(calls) == 2 and len(first["agents"]) <= 2
    for _ in range(5):
        parts_of(coll)
    assert len(parts_of(coll)["agents"]) == 8  # read over a few refreshes; nothing read again while it has its facts
    settled = len(calls)
    parts_of(coll)
    assert len(calls) == settled


def test_a_run_without_a_project_is_read_again_after_the_rescan_time(store, monkeypatch):
    events = [da.started(run(1), at(3600)), da.status(run(1), at(30), "working")]
    store.append(events)
    coll = Coll(store, events)
    clock = [1000.0]
    monkeypatch.setattr(sr.time, "monotonic", lambda: clock[0])
    assert parts_of(coll)["agents"][0].label == sr.NO_PROJECT
    store.append([da.started(da.run_id("claude-code", 999), at(10))])  # (unrelated: the store moves on)
    later = da._event("run.started", kind="claude-code", key=run(1) + ":again", ts=at(20), run=run(1),
                      data={"project_label": ATLAS}, source="claude.transcript")
    store.append([later])
    clock[0] += sr.META_RESCAN_S - 1
    assert parts_of(coll)["agents"][0].label == sr.NO_PROJECT
    clock[0] += 1
    assert parts_of(coll)["agents"][0].label == "Atlas"


def test_a_list_failure_leaves_the_counts_and_no_list(store, monkeypatch):
    events, _r = board()
    store.append(events)

    def broken(*a, **k):
        raise RuntimeError(CANARY)

    monkeypatch.setattr(sr, "collector_agents", broken)
    parts = parts_of(Coll(store, events))
    assert parts["agents"] is None and parts["approval"] == 1
    assert service(store.path, parts).answer([], listing=True)["agents"] is None
    assert service(store.path, None, FakeLauncher(requests=[open_ask(RID)])).answer([], listing=True)["agents"] is None


def test_without_a_store_the_rows_are_empty_and_the_counts_served(store):
    events, _r = board()
    coll = Coll(None, events)
    parts = parts_of(coll)
    assert parts["agents"] == () and parts["approval"] == 1


# --- the answer bound -------------------------------------------------------------------------------------------------------
def test_the_worst_case_answer_with_thirty_rows_stays_under_the_bound():
    from tests.test_agents_c3_status import launch as c3_launch
    ids = [str(uuid.UUID(int=i + 1)) for i in range(sr.MAX_IDS)]
    items = []
    for n, _rid in enumerate(ids):
        root = str(uuid.UUID(int=1000 + n * 100))
        items.append(c3_launch(root, "x" * 40, kind="script", findings={"high": 999, "medium": 999, "low": 999},
                               fixed=999, skipped=999, elapsed_s=9999999.9, checks_passed=True, fix_status="reported",
                               verdict="changes", step="y" * 40, outcome="interrupted",
                               commands=[{"check": True, "exit_code": 0}] * 16))
        for k in range(sr.MAX_LAUNCHES + 3):
            items.append(c3_launch(str(uuid.UUID(int=1000 + n * 100 + k + 1)), "z" * 40, parent_launch=root))
    lines = {rid: sr.line_of(items, str(uuid.UUID(int=1000 + n * 100))) for n, rid in enumerate(ids)}
    longest = "W" * 40 + " (" + max(schema.SUBAGENT_TYPES | schema.BUILTIN_AGENT_TYPES, key=len) + ")"
    # wi-n review R-N-6: every count key at its max (the new ones too), and the rows with two-digit parent refs
    cands = tuple(sr.Candidate(f"r{i:03d}", longest, "antigravity", "needs_you", "decision", 10.0 ** 9,
                               parent_id=f"r{(i + 1) % sr.MAX_CANDIDATES:03d}")
                  for i in range(sr.MAX_CANDIDATES))
    parts = {k: 10 ** 9 for k in ("approval", "input", "failed", "working", "decision", "your_turn", "waiting", "idle",
                                  "done")} \
        | {"stuck_ids": frozenset(str(uuid.UUID(int=i)) for i in range(500)), "agents": cands}
    rows = sr.agent_rows(parts, [open_ask(str(uuid.uuid4())) for _ in range(5)])
    assert len(rows) == sr.MAX_AGENT_ROWS and tool.clean_agent(rows[0]) == rows[0]
    assert sum(r["parent"] is not None for r in rows) >= 20 and max(r["parent"] or 0 for r in rows) >= 10
    assert all(v == sr.MAX_COUNT for k, v in sr.board_counts(parts, 10 ** 9).items() if k not in ("needs_you", "stuck"))
    body = {"ok": True, "store": "absent", "partial": True, "launcher": True,
            "counts": sr.board_counts(parts, 10 ** 9),
            "requests": [{"request_id": rid, "state": "launched", "launch_status": "unlisted", "launches": lines[rid]}
                         for rid in ids], "agents": rows}
    size = len(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())
    assert size <= sr.MAX_ANSWER_BYTES < tool.MAX_ANSWER


# --- the collector's writer, end to end on the channel ---------------------------------------------------------------------
@pytest.fixture
def ch(tmp_path):
    made = a5.Harness(tmp_path)
    yield made
    made.close()


def post(port, obj, key=a5.INGEST_KEY):
    status, hdrs, answer, auth = a5.signed(port, key, "POST", sr.ROUTE, obj)
    return status, (json.loads(answer) if answer else None), answer


def test_the_writer_leaves_the_list_and_the_route_serves_it_only_when_asked(ch):
    now = datetime.now(timezone.utc)
    events, _r = board()
    shift = now - NOW
    for e in events:  # the same board, judged at the real now
        e["ts"] = to_ts(datetime.fromisoformat(e["ts"].replace("Z", "+00:00")) + shift)
        e["observed_ts"] = e["ts"]
    ch.store.append(events)
    ch.collector.rebuild()
    ch.collector.settings = SETTINGS
    ch.pump()
    status, body, raw = post(ch.port, {"list": True})
    assert status == 200 and [r["label"] for r in body["agents"]][:3] == ["Atlas", "Beta", "#cccccc"]
    assert CANARY.encode() not in raw
    status, plain, raw_plain = post(ch.port, {})
    assert status == 200 and "agents" not in plain and b"agents" not in raw_plain
    assert post(ch.port, {"list": False})[:2] == (400, {"error": "bad request"})
    assert post(ch.port, {"list": True, "x": 1})[:2] == (400, {"error": "bad request"})


# --- the tool ---------------------------------------------------------------------------------------------------------------
ROWS = [{"label": "Atlas", "kind": "claude", "status": "needs_you", "minutes": 5, "reason": "approval", "ref": 0,
         "parent": None, "background": None, "eta": None, "work_ended_at": None, "work_label": None, "family": None},
        {"label": "Atlas (Explore)", "kind": "claude", "status": "working", "minutes": 12, "reason": None, "ref": 1,
         "parent": 0, "background": None, "eta": None, "work_ended_at": None, "work_label": None, "family": None},
        {"label": "implementer", "kind": "launch", "status": "needs_you", "minutes": 120, "reason": "request",
         "ref": 2, "parent": None, "background": None, "eta": None, "work_ended_at": None, "work_label": None, "family": None}]
COUNTS = {"needs_you": {"total": 2, "approval": 1, "input": 0, "failed": 0, "launch_request": 1, "stuck": 0,
                        "decision": 0}, "working": 1, "stuck": 0, "waiting": 1, "idle": 0, "your_turn": 0}
LINE = "needs you: 2 (1 approval, 1 launch request) | working: 1 | waiting: 1 | idle: 0 | your turn: 0 | stuck: 0"


def token_env(ch_or_dir, key=a5.INGEST_KEY):
    from pathlib import Path
    folder = ch_or_dir.secret_dir if hasattr(ch_or_dir, "secret_dir") else Path(ch_or_dir)
    path = folder / "tool-token"
    path.write_text(key.hex() + "\n", encoding="ascii")
    return {"MC_INGEST_TOKEN_FILE": str(path), "CLAUDE_CODE_SESSION_ID": SESSION}


def run_tool(argv, env, **kw):
    lines = []
    code = tool.main(argv, env, out=lines.append, **kw)
    return code, "\n".join(lines)


def stub(rows=ROWS):
    seen = []

    def answer(ids, listing=False):
        seen.append((ids, listing))
        out = {"ok": True, "store": "ok", "partial": False, "launcher": True, "counts": COUNTS,
               "requests": [{"request_id": i, "state": "open", "launch_status": None, "launches": []} for i in ids]}
        if listing:
            out["agents"] = rows
        return out

    answer.seen = seen
    return answer


def test_list_prints_a_short_table_after_the_counts_line(ch):
    ch.collector.status_service.answer = stub()
    code, out = run_tool(["--port", str(ch.port), "--list"], token_env(ch))
    mark = tool.child_mark()
    assert code == 0 and out.split("\n") == [LINE] + [line.replace(">", mark) for line in [
        "#  label                 kind    status     min  reason",
        "0  Atlas                 claude  needs_you    5  approval",
        "1    >0 Atlas (Explore)  claude  working     12  -",
        "2  implementer           launch  needs_you  120  request"]]
    assert ch.collector.status_service.answer.seen == [([], True)]
    code, out = run_tool(["--port", str(ch.port)], token_env(ch))  # without --list: unchanged, nothing asked
    assert out == LINE
    assert ch.collector.status_service.answer.seen[-1] == ([], False)


def test_list_with_json_carries_the_cleaned_rows_and_with_request_both(ch):
    ch.collector.status_service.answer = stub(ROWS + [{**ROWS[0], "label": f"C:\\{CANARY}"}])
    code, out = run_tool(["--port", str(ch.port), "--list", "--json", "--request", RID], token_env(ch))
    doc = json.loads(out)
    assert code == 0 and "\n" not in out and doc["agents"] == ROWS and CANARY not in out  # (the bad row: ref 0
    # again, and a bad label: dropped)
    assert doc["requests"][0]["request_id"] == RID
    assert ch.collector.status_service.answer.seen == [([RID], True)]
    code, out = run_tool(["--port", str(ch.port), "--list", "--request", RID], token_env(ch))
    lines = out.split("\n")
    assert lines[0].startswith("needs you:") and lines[1].startswith("#  label") and lines[-1] == \
        "your launches: request 0a1b2c3d: open"
    code, out = run_tool(["--port", str(ch.port), "--json"], token_env(ch))
    assert "agents" not in json.loads(out)


def test_an_empty_or_missing_list_says_so(ch):
    ch.collector.status_service.answer = stub([])
    assert run_tool(["--port", str(ch.port), "--list"], token_env(ch))[1].endswith("\nagents: none")
    ch.collector.status_service.answer = lambda ids, listing=False: {**stub()(ids), "agents": "x"}
    assert run_tool(["--port", str(ch.port), "--list"], token_env(ch))[1].endswith(
        "\nagents: not listed (the collector did not send a list)")


GOOD = {"label": "Atlas", "kind": "claude", "status": "working", "minutes": 3, "reason": None, "ref": 0,
        "parent": None, "background": None, "eta": None, "work_ended_at": None, "work_label": None, "family": None}


@pytest.mark.parametrize("bad", [
    {"label": "C:\\x"}, {"label": "a" * 41}, {"label": " Atlas"}, {"label": "Atlas (Ex plore)"}, {"label": 7},
    {"label": "#abcdeg"}, {"label": "Atlas\n"}, {"kind": "codex"}, {"status": "ended"}, {"minutes": -1},
    {"minutes": sr.MAX_MINUTES + 1}, {"minutes": True}, {"minutes": 1.0}, {"reason": "approval"},
    {"status": "needs_you", "reason": None}, {"status": "needs_you", "reason": "why"}, {"extra": 1},
    {"ref": -1}, {"ref": sr.MAX_AGENT_ROWS}, {"ref": True}, {"ref": "0"}, {"ref": None}, {"ref": 1.0},
])
def test_a_row_with_any_bad_field_is_dropped(bad):
    assert tool.clean_agent({**GOOD, **bad}) is None
    two = {**GOOD, "ref": 2}
    assert tool.clean_agents([GOOD, {**GOOD, "ref": 1, **bad}, two]) == [GOOD, two]  # (the kept rows keep their refs)


def test_cleaning_keeps_the_good_shapes_and_caps_the_rows():
    for good in ({**GOOD, "label": "#abc123"}, {**GOOD, "label": "no project (general-purpose)"},
                 {**GOOD, "status": "needs_you", "reason": "decision"}, {**GOOD, "minutes": sr.MAX_MINUTES},
                 {**GOOD, "kind": "gemini"}, {**GOOD, "kind": "other"}, {**GOOD, "status": "your_turn"},
                 {**GOOD, "ref": 29, "parent": 3}):
        assert tool.clean_agent(good) == good
    assert len(tool.clean_agents([{**GOOD, "ref": i} for i in range(40) if i < 30] * 2)) == tool.MAX_ROWS
    assert tool.clean_agents([GOOD] * 3) == [GOOD]  # wi-n: a ref that is not the row's position: dropped
    missing = dict(GOOD)
    del missing["reason"]
    assert tool.clean_agent(missing) is None and tool.clean_agents(None) is None


def test_the_request_body_asks_for_the_list_only_with_list():
    assert tool.request_body([], True) == b'{"list":true}'
    assert tool.request_body([RID], True) == ('{"request_ids":["%s"],"list":true}' % RID).encode()
    assert tool.request_body([]) == b"{}" and tool.request_body([RID]) == ('{"request_ids":["%s"]}' % RID).encode()


class Tamper(http.server.BaseHTTPRequestHandler):
    """Signs the collector-shaped answer with the right key, then adds a row on the wire: the proof covers the body."""
    tamper = True

    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = {"ok": True, "store": "ok", "partial": False, "launcher": True, "counts": COUNTS, "requests": [],
                "agents": ROWS[:1]}
        signed = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        proof = channel.sign_response(a5.INGEST_KEY, self.headers["X-MC-Auth"], 200, signed)
        sent = json.dumps({**body, "agents": ROWS[:1] + [{**GOOD, "label": "Injected"}]}, separators=(",", ":"),
                          sort_keys=True).encode() if self.tamper else signed
        self.send_response(200)
        self.send_header("X-MC-Auth-Response", proof)
        self.end_headers()
        self.wfile.write(sent)

    def log_message(self, *a):
        pass


@pytest.mark.parametrize("tamper", [True, False])
def test_a_tampered_row_fails_the_proof(tmp_path, tamper):
    Tamper.tamper = tamper
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Tamper)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        code, out = run_tool(["--port", str(server.server_address[1]), "--list", "--json"], token_env(tmp_path))
    finally:
        server.shutdown()
        server.server_close()
        Tamper.tamper = True
    if tamper:
        assert code == 3 and "not verified" in out and "Injected" not in out
    else:  # the control: the same answer, untouched, is verified and printed
        assert code == 0 and json.loads(out)["agents"] == ROWS[:1]


def test_app_with_list_is_refused_plainly(tmp_path):
    def no_secret():
        raise AssertionError("the app secret is never read here")  # (a mutant that lets it through stops here too)

    code, out = run_tool(["--app", "--list"], token_env(tmp_path), app_key=no_secret)
    assert (code, out) == (2, "refused: --list reads the collector's own list: not with --app")


def test_wait_for_passes_list_on_each_poll():
    calls = []

    def send(key, port, ids, listing=False):
        calls.append(listing)
        return "ok", 200, {"ok": True, "counts": COUNTS, "launcher": True, "agents": ROWS,
                           "requests": [{"request_id": RID, "state": "dismissed", "launch_status": None,
                                         "launches": []}]}

    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        code, out = run_tool(["--wait-for", RID, "--timeout", "30", "--list"], token_env(Path(d)), send=send,
                             sleep=lambda s: None)
    assert code == 0 and calls == [True] and "implementer" in out


# --- the second review's fix round (R-L-1 .. R-L-5) ---------------------------------------------------------------------------
def test_a_cut_keeps_the_newest_waits_and_shows_them_longest_first(store):
    """R-L-1: 35 approvals, the newest 10 s old: the 30 kept are the newest (as api._cap_attention keeps them), shown
    longest first. The same rule holds at the writer's cut to MAX_CANDIDATES."""
    events = []
    for n in range(35):
        events += [da.started(run(n), at(7200), project=ATLAS),
                   da.status(run(n), at(10 + 120 * n), "waiting_approval", "permission prompt")]
    rows = listed(store, events)["agents"]
    minutes = [r["minutes"] for r in rows]
    assert len(rows) == 30 and minutes[-1] == 0 and max(minutes) == (10 + 120 * 29) // 60  # the 5 oldest are cut
    assert minutes == sorted(minutes, reverse=True)
    cands = tuple(sr.Candidate(f"r{i}", "x", "claude", "needs_you", "input", float(60 * i)) for i in range(200))
    kept = sr._cut(cands, sr.MAX_CANDIDATES, lambda c: (c.status, c.reason, c.seconds, c.run_id))
    assert {c.seconds for c in kept} == {float(60 * i) for i in range(sr.MAX_CANDIDATES)}
    working = tuple(sr.Candidate(f"w{i}", "x", "claude", "working", None, float(i)) for i in range(40))
    assert sr._cut(working, 3, lambda c: (c.status, c.reason, c.seconds, c.run_id))[0].seconds == 39.0  # longest kept


def long_run(n, *, marked_at=None):
    """A Claude Code run with about 100 events; an enterprise run.info at position `marked_at` (past the first page),
    and a newer index entry without the mark."""
    rid = run(n)
    events = [da.started(rid, at(7200))]
    for i in range(99):
        if i == marked_at:
            events.append(info(rid, at(7000 - i), instance="enterprise"))
        else:
            events.append(da.usage(rid, at(7000 - i), 1000 * n + i))
    return rid, events + [info(rid, at(20), desktop=3), da.status(rid, at(30), "working")]


def test_a_mark_past_the_first_page_is_found_with_a_bounded_search(store, monkeypatch):
    """R-L-2: the marking entry is past the first page, a newer entry lacks it, no cache holds it: one bounded search
    finds it. A long unmarked run is listed once searched, and never searched twice, rescans included."""
    clock = [1000.0]
    monkeypatch.setattr(sr.time, "monotonic", lambda: clock[0])
    ent, events = long_run(1, marked_at=80)
    mine, more = long_run(2)
    store.append(events + more)
    coll = Coll(store, events + more)
    calls = []
    real = store.events
    store.events = lambda *a, **k: meta_read(a, k) and calls.append(k.get("run_id")) or real(*a, **k)
    try:
        rows = parts_of(coll)["agents"]
        assert [c.run_id for c in rows] == [mine]
        assert coll.status_meta.items[ent].enterprise and coll.status_meta.items[mine].searched
        assert calls.count(mine) == 2  # its first page, then one more page (the search reaches the run's end)
        settled = len(calls)
        parts_of(coll)
        assert len(calls) == settled  # searched once
        clock[0] += sr.META_RESCAN_S  # (no project: both runs are read again, their first page only)
        assert [c.run_id for c in parts_of(coll)["agents"]] == [mine]
        assert calls[settled:].count(mine) == 1 and coll.status_meta.items[ent].enterprise
    finally:
        store.events = real


def test_an_unsearched_long_run_is_left_out_until_the_budget_allows(store, monkeypatch):
    mine, events = long_run(2)
    store.append(events)
    coll = Coll(store, events)
    monkeypatch.setattr(sr, "META_READS", sr.META_INFO_PAGES)  # the first page leaves too little for the search
    assert parts_of(coll)["agents"] == ()
    assert [c.run_id for c in parts_of(coll)["agents"]] == [mine]  # next refresh: the page is cached, the search fits


def test_a_client_source_marks_only_a_script_run():
    """R-L-4: api's client_script rule needs the script kind too."""
    class OneRun:
        def __init__(self, events):
            self.page = [(i + 1, e) for i, e in enumerate(events)]

        def events(self, after, limit, run_id=None):
            return [p for p in self.page if p[0] > after][:limit]

    forged = da.started(run(1), at(60))
    forged["source"]["kind"] = "script.client"
    assert sr.read_meta(OneRun([forged]), run(1), 0.0).client is False
    real = script(da.run_id("script", 9), "run.started", at(60), {"session_id": RID}, source="script.client",
                  auth="ingest-token")
    assert sr.read_meta(OneRun([real]), real["run_id"], 0.0).client is True


def test_the_read_budget_goes_to_the_approvals_first(store, monkeypatch):
    """R-L-5: 20 working runs and one approval, with a budget of 1 read: the approval is the run read."""
    events = []
    for n in range(20):
        events += [da.started(run(n), at(3600), project=GAMMA), da.status(run(n), at(30), "working")]
    events += [da.started(run(50), at(3600), project=ATLAS),
               da.status(run(50), at(60), "waiting_approval", "permission prompt")]
    store.append(events)
    coll = Coll(store, events)
    snap = coll.tracker.snapshot(NOW, relevant_only=True)
    ordered = {**{k: v for k, v in snap.items() if k != run(50)}, run(50): snap[run(50)]}  # the approval met last
    monkeypatch.setattr(sr, "META_READS", 1)
    rows = sr.collector_counts(coll, ordered, NOW)["agents"]
    assert [(c.label, c.reason) for c in rows] == [("Atlas", "approval")]
