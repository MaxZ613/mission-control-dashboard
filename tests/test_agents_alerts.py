"""Stage 3 A4: the alert projection (core/agents/alerts.py) and the alerts in the attention answer.

Rules under test (docs/briefs/s3-a4-notifications.md, Build 1-2): an alert is raised when a run ENTERS waiting_approval,
waiting_input or failed, and only once while it stays there; a run's open alert is its latest entry, so the alert_id is
stable even when the run's old history is trimmed, and across a restart, a reconnect and every kind of rebuild; stale rows and unverified claims never raise; the project
is masked per level; nothing planted in the store reaches an alert or a log. Synthetic data only.
"""

import dataclasses
import json
import logging
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from core.agents import alerts, api
from core.agents import projections as pj
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 17, 9, 0, tzinfo=timezone.utc)
RUN = da.run_id("claude-code", 41)
OTHER = da.run_id("claude-code", 42)
SHAPE = {"alert_id", "run_id", "kind", "raised_at", "project", "actions"}


def at(seconds: float) -> str:
    """A source ts `seconds` before NOW (negative: after)."""
    return to_ts(NOW - timedelta(seconds=seconds))


def rows_of(events, now=NOW):
    return pj.StatusTracker().feed(events).snapshot(now, relevant_only=True)


def open_of(events, now=NOW, **kw):
    return alerts.open_alerts(rows_of(events, now), now, **kw)


def started(run=RUN, project="h:a1b2c3d4e5f60001", seconds=3600):
    return da.started(run, at(seconds), project=project)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def view_of(path, **kw):
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("local_tz", timezone.utc)
    kw.setdefault("load_agents_settings", da.demo_settings)
    return api.AgentsView(path, **kw)


def served(view, level="off"):
    return api.attention(view, level, NOW)["alerts"]


# --- entering versus staying ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("state,kind", [("waiting_approval", "approval"), ("waiting_input", "input")])
def test_a_run_that_enters_a_waiting_state_raises_one_alert(state, kind):
    found = open_of([started(), da.status(RUN, at(600), "working"), da.status(RUN, at(60), state, "permission prompt")])
    assert len(found) == 1
    alert = found[0]
    assert (alert.run_id, alert.kind, alert.raised_at) == (RUN, kind, at(60))
    assert alert.alert_id == alerts.alert_id(RUN, at(60), kind)


def test_a_run_that_sits_in_a_waiting_state_raises_only_once_however_often_it_is_observed():
    events = [started(), da.status(RUN, at(900), "working"), da.status(RUN, at(800), "waiting_approval", "permission prompt")]
    first = open_of(events)
    # the registry keeps writing the same state (every poll, across restarts): the same alert, with one entry
    events += [da.status(RUN, at(800 - 30 * n), "waiting_approval", "permission prompt") for n in range(1, 20)]
    later = open_of(events)
    assert later == first and later[0].raised_at == at(800)


def test_a_run_that_never_waited_or_left_the_waiting_state_has_no_open_alert():
    assert open_of([started(), da.status(RUN, at(60), "working")]) == []
    left = [started(), da.status(RUN, at(600), "waiting_approval", "permission prompt"), da.status(RUN, at(500), "working")]
    assert open_of(left) == []  # the run was answered: nothing is open, the badge and the list agree
    idle = left + [da.status(RUN, at(400), "idle")]
    assert open_of(idle) == []


def test_a_run_that_ended_after_waiting_has_no_open_alert_unless_it_failed():
    waited = [started(), da.status(RUN, at(600), "waiting_input", "input needed")]
    assert open_of(waited + [da.ended(RUN, at(300), "success")]) == []
    assert open_of(waited + [da.ended(RUN, at(300), "cancelled")]) == []
    failed = open_of(waited + [da.ended(RUN, at(300), "fail")])
    assert [(a.kind, a.raised_at) for a in failed] == [("failed", at(300))]


def test_a_failure_raises_at_its_end_and_drops_out_with_the_attention_window():
    events = [started(), da.status(RUN, at(1200), "working"), da.ended(RUN, at(600), "fail")]
    found = open_of(events)
    assert [(a.kind, a.raised_at) for a in found] == [("failed", at(600))]
    late = NOW + timedelta(seconds=pj.FAILED_WINDOW_S - 600)
    assert len(open_of(events, late)) == 1  # exactly at the window's end: still on the attention list
    assert open_of(events, late + timedelta(milliseconds=1)) == []  # past it: no longer open


def test_a_failure_with_no_observed_end_raises_at_the_rows_since():
    row = rows_of([started(), da.ended(RUN, at(300), "fail")])[RUN]
    bare = dataclasses.replace(row, transitions=[])  # an end the bounded history no longer holds
    assert alerts.entries(bare) == [(bare.since, "failed")]
    assert alerts.entries(row) == [(at(300), "failed")]


def test_the_entries_are_the_waiting_transitions_and_the_last_end_of_a_failed_run():
    events = [started(), da.status(RUN, at(900), "waiting_approval", "permission prompt"),
              da.status(RUN, at(800), "working"), da.ended(RUN, at(700), "success"),
              da.status(RUN, at(600), "waiting_input", "input needed"), da.ended(RUN, at(500), "fail")]
    row = pj.StatusTracker().feed(events).snapshot(NOW)[RUN]
    assert alerts.entries(row) == [(at(900), "approval"), (at(600), "input"), (at(500), "failed")]


def test_a_failed_run_resumed_into_waiting_raises_at_the_new_wait_not_at_the_failure():
    """The failure entry is added after the waiting ones; the entries are put back in time order, so the latest is the wait."""
    events = [started(), da.status(RUN, at(1200), "working"), da.ended(RUN, at(900), "fail"),
              da.status(RUN, at(300), "waiting_approval", "permission prompt")]
    row = rows_of(events)[RUN]
    assert alerts.entries(row) == [(at(900), "failed"), (at(300), "approval")]
    assert [(a.kind, a.raised_at) for a in alerts.open_alerts({RUN: row}, NOW)] == [("approval", at(300))]


def test_a_failed_run_resumed_that_asks_and_works_keeps_its_failure_alert():
    """Review 2, R1: the run's attention reason stays "failed" for the window while it works on after a resume; its alert
    is raised by the failure, so approving and continuing never makes a new "failed" alert."""
    events = [started(seconds=4000), da.status(RUN, at(3000), "working"), da.ended(RUN, at(2000), "fail"),
              da.status(RUN, at(900), "working")]
    expected = [("failed", at(2000), alerts.alert_id(RUN, at(2000), "failed"))]
    assert [(a.kind, a.raised_at, a.alert_id) for a in open_of(events)] == expected
    for n in range(5):  # waiting_approval, then working again: five approve-and-continue cycles
        events += [da.status(RUN, at(800 - 200 * n), "waiting_approval", "permission prompt"),
                   da.status(RUN, at(700 - 200 * n), "working")]
        assert [(a.kind, a.raised_at, a.alert_id) for a in open_of(events)] == expected, n


def test_the_open_alert_is_raised_by_an_entry_of_the_kind_the_run_is_in_now():
    """By the attention rule (projections.needs_attention): a row whose status has no entry of its own raises nothing."""
    events = [started(), da.status(RUN, at(900), "working"), da.status(RUN, at(300), "waiting_approval", "permission prompt")]
    row = rows_of(events)[RUN]
    assert [(a.kind, a.raised_at) for a in alerts.open_alerts({RUN: row}, NOW)] == [("approval", at(300))]
    assert alerts.open_alerts({RUN: dataclasses.replace(row, status="waiting_input")}, NOW) == []


def waits(n: int, start: float = 3000.0, step: float = 20.0):
    """`n` observations of one waiting status, its waiting_for alternating (each one a transition to the tracker)."""
    return [da.status(RUN, at(start - step * k), "waiting_approval", "permission prompt" if k % 2 == 0 else "sandbox request")
            for k in range(n)]


def test_a_run_waiting_through_more_observations_than_the_tracker_keeps_keeps_its_alert():
    """Review 2, R3: 70 observations of one waiting status (more than MAX_OBSERVATIONS) trim the entry out of the window;
    the tracker carries when the trimmed status began, so the alert id never moves."""
    assert pj.MAX_OBSERVATIONS < 70
    base = [started(seconds=4000), da.status(RUN, at(3500), "working")]
    expected = alerts.alert_id(RUN, at(3000), "approval")
    tracker = pj.StatusTracker().feed(base)
    for k, event in enumerate(waits(70)):
        tracker.feed([event])
        found = alerts.open_alerts(tracker.snapshot(NOW, relevant_only=True), NOW)
        assert [(a.alert_id, a.raised_at) for a in found] == [(expected, at(3000))], k
    row = tracker.snapshot(NOW, relevant_only=True)[RUN]
    assert row.entered_before == ("waiting_approval", at(3000))
    # a late, older observation is trimmed at once and can't be placed: it changes nothing
    tracker.feed([da.status(RUN, at(3900), "working")])
    assert [a.alert_id for a in alerts.open_alerts(tracker.snapshot(NOW, relevant_only=True), NOW)] == [expected]


def test_a_trimmed_history_that_ended_in_another_status_makes_the_window_start_a_new_entry():
    base = [started(seconds=5000), da.status(RUN, at(4500), "waiting_input", "input needed")]
    working = [da.status(RUN, at(4400 - 10 * k), "working") for k in range(pj.MAX_OBSERVATIONS)]
    tracker = pj.StatusTracker().feed(base + working + [da.status(RUN, at(3000), "waiting_approval", "permission prompt")])
    row = tracker.snapshot(NOW, relevant_only=True)[RUN]
    assert row.entered_before == ("working", at(4400))  # the trimmed history's last status, and when it began
    assert alerts.entries(row) == [(at(3000), "approval")]
    # and a whole window of one status that continues the trimmed one keeps the trimmed entry time
    many = pj.StatusTracker().feed(base + [da.status(RUN, at(4490 - 10 * k), "waiting_input",
                                                     "input needed" if k % 2 else "dialog open")
                                           for k in range(pj.MAX_OBSERVATIONS + 5)])
    assert alerts.entries(many.snapshot(NOW, relevant_only=True)[RUN]) == [(at(4500), "input")]


def test_a_failure_is_open_for_the_attention_window_by_the_rows_own_time():
    """open_alerts applies the failure window itself (the snapshot's relevance filter is not its only guard)."""
    events = [started(), da.status(RUN, at(1200), "working"), da.ended(RUN, at(600), "fail")]
    row = pj.StatusTracker().feed(events).snapshot(NOW, relevant_only=False)[RUN]
    late = NOW + timedelta(seconds=pj.FAILED_WINDOW_S - 600)
    assert len(alerts.open_alerts({RUN: row}, late)) == 1
    assert alerts.open_alerts({RUN: row}, late + timedelta(milliseconds=1)) == []


def test_a_failed_run_that_was_resumed_raises_at_its_end_not_at_its_new_status():
    """The row's `since` is the resumed status; the failure's entry is still the end that failed (same as the list)."""
    events = [started(), da.status(RUN, at(1200), "working"), da.ended(RUN, at(900), "fail"),
              da.status(RUN, at(300), "working")]
    row = rows_of(events)[RUN]
    assert row.since == at(300) and row.outcome == "fail"
    assert alerts.entries(row) == [(at(900), "failed")]
    assert [(a.kind, a.raised_at) for a in alerts.open_alerts({RUN: row}, NOW)] == [("failed", at(900))]


# --- the latest entry (the cool-down is the frontend's: src/alerts/scheduler.ts) ------------------------------------------
def reentry(gap_s: float):
    """Waiting, answered 10 s later, waiting again `gap_s` after the first entry."""
    first = 1000.0
    return [started(), da.status(RUN, at(first + 60), "working"),
            da.status(RUN, at(first), "waiting_approval", "permission prompt"),
            da.status(RUN, at(first - 10), "working"),
            da.status(RUN, at(first - gap_s), "waiting_input", "input needed")]


def test_a_reentry_is_a_new_alert_at_its_own_time_with_its_own_kind():
    found = open_of(reentry(30))
    assert len(found) == 1
    alert = found[0]
    assert (alert.alert_id, alert.raised_at, alert.kind) == (alerts.alert_id(RUN, at(970), "input"), at(970), "input")


def test_a_new_waiting_for_within_the_same_waiting_status_is_not_a_new_entry():
    events = [started(), da.status(RUN, at(900), "working"),
              da.status(RUN, at(800), "waiting_approval", "permission prompt"),
              da.status(RUN, at(500), "waiting_approval", "sandbox request")]
    row = rows_of(events)[RUN]
    assert len(row.transitions) == 3  # the tracker sees the new waiting_for as a transition...
    assert alerts.entries(row) == [(at(800), "approval")]  # ...but the run never left waiting_approval
    assert [a.raised_at for a in open_of(events)] == [at(800)]


def test_trimming_the_runs_old_history_never_changes_its_open_alert():
    """Review R1: the tracker keeps only the newest MAX_OBSERVATIONS of a run, and pruning drops old events. The open alert
    depends on the latest entry alone, so dropping any older observations keeps its id."""
    cycles = [da.status(RUN, at(4000 - 20 * n), "waiting_approval" if n % 2 == 0 else "working",
                        "permission prompt" if n % 2 == 0 else None) for n in range(100)]
    cycles.append(da.status(RUN, at(1000), "waiting_input", "input needed"))
    full = open_of([started()] + cycles)
    assert [(a.raised_at, a.kind) for a in full] == [(at(1000), "input")]
    for keep in (1, 2, 5, 30, pj.MAX_OBSERVATIONS):
        assert open_of([started()] + cycles[-keep:]) == full, keep


def test_fifty_transitions_of_one_run_in_one_second_are_one_open_alert():
    events = [started()]
    for n in range(50):  # the hard limit's burst: 50 transitions within 1 s
        events.append(da.status(RUN, at(10 - n * 0.02), "waiting_approval" if n % 2 == 0 else "working",
                                "permission prompt" if n % 2 == 0 else None))
    events.append(da.status(RUN, at(8.98), "waiting_approval", "permission prompt"))
    found = open_of(events)
    assert len(found) == 1 and found[0].raised_at == at(8.98)  # the latest entry


def test_fifty_runs_entering_at_once_are_fifty_alerts_with_distinct_ids_and_the_list_is_uncut_here(monkeypatch):
    runs = [da.run_id("claude-code", 500 + n) for n in range(50)]
    events = [e for n, run in enumerate(runs)
              for e in (started(run), da.status(run, at(1 - n * 0.02), "waiting_input", "input needed"))]
    found = open_of(events)
    assert len(found) == 50 and len({a.alert_id for a in found}) == 50
    assert [a.raised_at for a in found] == sorted(a.raised_at for a in found)  # oldest first
    # b9b S1: open_alerts no longer cuts (it kept the OLDEST, so a flood hid the newest); api.attention bounds the list,
    # waiting kinds first and then the newest (test_the_attention_items_and_alerts_keep_the_waiting_ones_and_the_newest_failures)
    monkeypatch.setattr(alerts, "MAX_ALERTS", 7)
    assert [a.run_id for a in open_of(events)] == [a.run_id for a in found]


# --- stable ids ----------------------------------------------------------------------------------------------------------
def test_the_alert_id_is_a_uuid5_of_the_run_the_entry_time_and_the_kind_in_a_fixed_namespace():
    assert alerts.ALERT_NAMESPACE == uuid.UUID("6f0c2b4e-8a51-5d3e-9c47-a4a1e7d2b913")  # changing it re-raises everything
    expected = str(uuid.uuid5(alerts.ALERT_NAMESPACE, f"{RUN}\0{at(60)}\0approval"))
    assert alerts.alert_id(RUN, at(60), "approval") == expected
    assert len({alerts.alert_id(RUN, at(60), "approval"), alerts.alert_id(OTHER, at(60), "approval"),
                alerts.alert_id(RUN, at(61), "approval"), alerts.alert_id(RUN, at(60), "input")}) == 4


def waiting_store(store):
    store.append(da.demo_events(NOW))
    store.append([started(RUN), da.status(RUN, at(120), "working"), da.status(RUN, at(30), "waiting_approval", "permission prompt")])


def test_the_same_alerts_after_a_restart_a_reconnect_and_every_rebuild(store, monkeypatch):
    waiting_store(store)
    view = view_of(store.path)
    first = served(view)
    assert {a["run_id"] for a in first} >= {RUN} and len(first) == 4  # the demo's three plus RUN
    assert served(view) == first  # a reconnect: the same answer
    assert served(view_of(store.path)) == first  # a restart: a new process derives the same ids
    for reason in ("rewritten", "deleted", "store_replaced"):
        view.reset(reason)
        view.refresh(force=True)
        assert served(view) == first, reason
    mono = [1000.0]
    timed = view_of(store.path, mono=lambda: mono[0], rebuild_every_s=300)
    assert served(timed) == first
    mono[0] += 301
    timed.refresh(force=True)
    assert timed.rebuilds.get("timer") == 1 and served(timed) == first
    # the store rebuilt from the same events (a wipe and a re-ingest by the collector) gives the same ids
    events = [e for e in da.demo_events(NOW)]
    store.wipe()
    store.append(events)
    store.append([started(RUN), da.status(RUN, at(120), "working"), da.status(RUN, at(30), "waiting_approval", "permission prompt")])
    view.refresh(force=True)
    assert served(view) == first


def test_new_observations_of_the_same_state_keep_the_id_and_a_new_entry_is_a_new_id(store):
    waiting_store(store)
    view = view_of(store.path)
    mine = [a for a in served(view) if a["run_id"] == RUN]
    store.append([da.status(RUN, at(20), "waiting_approval", "permission prompt")])
    view.refresh(force=True)
    assert [a for a in served(view) if a["run_id"] == RUN] == mine
    store.append([da.status(RUN, at(10), "working"), da.status(RUN, to_ts(NOW + timedelta(seconds=100)), "waiting_input",
                                                                 "input needed")])
    view.refresh(force=True)
    again = [a for a in served(view) if a["run_id"] == RUN]
    assert len(again) == 1 and again[0]["alert_id"] != mine[0]["alert_id"] and again[0]["kind"] == "input"


# --- ignored -------------------------------------------------------------------------------------------------------------
def test_a_stale_row_never_raises():
    row = rows_of([started(), da.status(RUN, at(60), "waiting_approval", "permission prompt")])[RUN]
    assert len(alerts.open_alerts({RUN: row}, NOW)) == 1
    assert alerts.open_alerts({RUN: dataclasses.replace(row, stale=True)}, NOW) == []


def test_an_unverified_hook_claim_never_raises(store):
    store.append([started(RUN), da.status(RUN, at(300), "working")])
    claim = da.status(RUN, at(30), "waiting_approval", "permission prompt")
    claim["source"]["claim"] = "unverified"
    conn = sqlite3.connect(store.path)  # written past the store's own checks, as a claim the collector could not confirm
    conn.execute("INSERT INTO events(event_id, ts, type, run_id, root_run_id, agent_kind, schema_v, body) "
                 "VALUES (?, ?, ?, ?, ?, ?, 1, ?)", ("claim-1", claim["ts"], claim["type"], RUN, RUN, "claude-code",
                                                     json.dumps(claim)))
    conn.commit()
    conn.close()
    view = view_of(store.path)
    assert served(view) == [] and api.attention(view, "off", NOW)["items"] == []


# --- the served shape and masking ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("level", ["off", "semi", "full"])
def test_each_alert_has_exactly_the_shape_with_no_actions_yet_and_the_project_masked_per_level(store, level):
    waiting_store(store)
    view = view_of(store.path)
    answer = api.attention(view, level, NOW)
    assert answer["alerts"], level
    for alert in answer["alerts"]:
        assert set(alert) == SHAPE and alert["actions"] == []
        assert alert["kind"] in ("approval", "input", "failed")
        uuid.UUID(alert["alert_id"]) and uuid.UUID(alert["run_id"])
    projects = {a["run_id"]: a["project"] for a in answer["alerts"]}
    items = {i["run_id"]: i["project"] for i in answer["items"]}
    assert projects == items  # the alert names the run exactly as its attention item does
    if level == "off":
        assert projects[RUN] == "DemoProject Orion"  # the user's label for the hash (A3b), never a title
        assert set(projects.values()) <= set(da.DEMO_PROJECTS)
    else:
        assert set(projects.values()) == {None}


def test_the_alerts_follow_the_attention_items_one_per_run():
    events = [started(), da.status(RUN, at(300), "waiting_input", "input needed"),
              started(OTHER), da.status(OTHER, at(200), "working"), da.ended(OTHER, at(100), "fail")]
    rows = rows_of(events)
    items = pj.needs_attention(rows, NOW)
    found = alerts.open_alerts(rows, NOW)
    assert [(i["run_id"], i["reason"]) for i in items] == [(a.run_id, {"input": "waiting_input", "failed": "failed"}[a.kind])
                                                           for a in found]


def test_the_served_fields_are_reduced_to_their_patterns(store):
    view = view_of(store.path)
    view.refresh(force=True)
    odd = alerts.Alert("not-a-uuid", "also not", "sneaky", "yesterday")
    out = api.alert_view(view, view.state(), odd, "off")
    assert out == {"alert_id": "other", "run_id": "other", "kind": "failed", "raised_at": None, "project": None,
                   "actions": []}


def test_the_attention_route_serves_the_alerts_signed(tmp_path):
    from fastapi.testclient import TestClient
    from tests.test_agents_api import agents_app, signed
    path = tmp_path / "agents" / "events.sqlite3"
    path.parent.mkdir()
    s = Store(path, Salt.fixed())
    try:
        waiting_store(s)
    finally:
        s.close()
    with TestClient(agents_app(path)) as c:
        response = signed(c, "GET", "/api/agents/attention?privacy=semi")
    assert response.status_code == 200 and response.verified
    body = response.json()
    assert len(body["alerts"]) == body["count"] == 4 and all(a["project"] is None for a in body["alerts"])


# --- no content: the planted proof --------------------------------------------------------------------------------------
PLANTED = ("PlantedTitleAcme", "Bash_rm_rf_planted", "sk" + "-ant-api03-PLANTEDSECRET0000", "victim@example.com",
           "C:\\Users\\someone\\victim\\secret")


def plant(path):
    """A waiting run with a planted title (run.info, run.title), a tool name and a command (tool.started), a secret in
    its project label and its status fields, written straight into the store, past every check the collector makes."""
    text = " ".join(PLANTED)
    events = [da.started(RUN, at(600), project="Fine"),
              da.info(RUN, at(500), da.demo_desktop_id(41), title=PLANTED[0]),
              da.title_event(RUN, at(500), PLANTED[0], kind="claude-code", source="custom-title"),
              da.status(RUN, at(300), "working"),
              da.status(RUN, at(60), "waiting_approval", "permission prompt")]
    tool = da._event("tool.started", kind="claude-code", key="tool-planted", ts=at(100), run=RUN,
                     data={"tool_use_id": "toolu_planted", "tool": "Bash"}, source="claude.transcript")
    tool["data"].update(tool=PLANTED[1], tool_input=text, file_path=PLANTED[4])  # past the schema's checks
    events.append(tool)
    events[0]["data"].update(title=text, project_label="l:" + text, cwd=PLANTED[4])
    events[-2]["data"].update(waiting_for=text, tool=PLANTED[1], title=text)
    other = da.run_id("claude-code", 43)  # a run whose project label is the planted text alone
    events += [da.started(other, at(600), project="Fine"), da.status(other, at(50), "waiting_input", "input needed")]
    events[-2]["data"]["project_label"] = "l:" + PLANTED[2]
    conn = sqlite3.connect(path)
    for n, event in enumerate(events):
        conn.execute("INSERT INTO events(event_id, ts, type, run_id, root_run_id, agent_kind, schema_v, body) "
                     "VALUES (?, ?, ?, ?, ?, ?, 1, ?)", (f"planted-{n}", event["ts"], event["type"], event["run_id"],
                                                         event["run_id"], "claude-code", json.dumps(event)))
    conn.commit()
    conn.close()


@pytest.mark.parametrize("level", ["off", "semi", "full"])
def test_a_planted_title_tool_name_and_secret_reach_no_alert_and_no_log(store, level, caplog):
    plant(store.path)
    caplog.set_level(logging.DEBUG)
    titles_on = lambda: dataclasses.replace(da.demo_settings(), titles=True)  # noqa: E731  (the opt-in on: worst case)
    view = view_of(store.path, load_agents_settings=titles_on)
    found = served(view, level)
    assert len(found) == 2 and {a["kind"] for a in found} == {"approval", "input"}
    text = json.dumps(found) + caplog.text
    for marker in ("Planted", "PLANTED", "planted", "Acme", "Bash", "rm_rf", "sk-ant", "victim", "example.com", "secret",
                   "Fine "):
        assert marker not in text, (level, marker)
    if level == "off":  # the label rule reduced the planted labels to nothing: the alert says only "An agent ..."
        assert [a["project"] for a in found] == [None, None]
        # the key-shaped label passes the label rule (the attention item shows it; the collector's redaction would never
        # have stored it): only the alert's own redaction check keeps it out of the toast
        items = api.attention(view, level, NOW)["items"]
        assert PLANTED[2] in {i["project"] for i in items}


# --- the demo server's e2e controls (tools/demo_agents.py) --------------------------------------------------------------
def test_the_demo_raise_adds_late_waiting_runs_and_reset_restores_the_demo_store(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    path = da.populate_demo_store(tmp_path / "demo.sqlite3", NOW)
    collector = da.DemoCollector(path, now=lambda: NOW)
    view = view_of(path)
    assert len(served(view)) == 3
    assert collector.demo_raise(2) == 2 and collector.demo_raise(1, "waiting_input") == 1
    view.refresh(force=True)
    found = served(view)
    assert len(found) == 6 and sorted(a["kind"] for a in found).count("input") == 2
    assert collector.demo_raise(10_000) == da.MAX_RAISE and collector.demo_raise(0) == 1  # bounded both ways
    collector.demo_reset()
    view.refresh(force=True)
    assert len(served(view)) == 3 and collector.raised == 0
    app = FastAPI()
    config = api.AgentsConfig(api.DEMO_KEY, path, collector, demo=True)
    da.add_demo_routes(app, config)
    with TestClient(app) as c:
        assert c.post("/api/demo/agents/raise?count=2&kind=input").json() == {"ok": True, "added": 2}
        assert c.post("/api/demo/agents/reset").json() == {"ok": True}
    view.refresh(force=True)
    assert len(served(view)) == 3
    bare = FastAPI()
    da.add_demo_routes(bare, api.AgentsConfig(api.DEMO_KEY, path, object(), demo=True))  # not the demo stand-in: no routes
    da.add_demo_routes(bare, None)
    assert not [r for r in bare.routes if getattr(r, "path", "").startswith("/api/demo")]
