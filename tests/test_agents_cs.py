"""Stage 5.1 CS: side sessions stop landing in "Your turn" (docs/briefs/s5-cs-side-sessions.md).

Under test: a side session (RunStatus.link "side-session", the run tree's side_session edge) whose parent session is live
(not ended, not stale) is left out of "Your turn" and its "finished" toasts; one whose parent ended, went stale or is
unknown is listed; a side session that needs the user (approval, input, a failure) or may be stuck is still listed; the
Settings switch "Show side sessions in Your turn" (off by default, kept in the seen file) brings the old list back; the
count never changes; every privacy level. Synthetic data only: temp stores, a fixed clock, never the real store.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
import test_agents_a3b as a3b
from fastapi.testclient import TestClient

from core.agents import agents_settings as st
from core.agents import api, your_turn
from core.agents import projections as pj
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc)
PARENT = da.run_id("claude-code", 0x51)
SIDE = da.run_id("claude-code", 0x52)
LONE = da.run_id("claude-code", 0x53)  # a top-level run that finished its turn: always listed
VEGA = da.DEMO_HASHES[1]
LEVELS = api.PRIVACY_LEVELS


def at(seconds: float) -> str:
    return to_ts(NOW - timedelta(seconds=seconds))


def finished(run, end=120, *, parent=None, link=None, project=VEGA):
    """A run that worked and ended its turn `end` seconds ago; `parent` + `link` make it a family member."""
    return [da.started(run, at(3600), project=project, parent=parent, link=link), da.status(run, at(900), "working"),
            da.usage(run, at(end + 30), 7), da.turn_ended(run, at(end))]


def side(end=120, link="side-session"):
    return finished(SIDE, end, parent=PARENT, link=link)


def parent_working(quiet=60):
    return [da.started(PARENT, at(4000), project=VEGA), da.status(PARENT, at(quiet), "working")]


def parent_idle(quiet=300):
    return [da.started(PARENT, at(pj.STALE_IDLE_S + 9000), project=VEGA), da.status(PARENT, at(quiet + 60), "working"),
            da.status(PARENT, at(quiet), "idle")]


def parent_ended():
    return parent_working(600) + [da.ended(PARENT, at(300), "success")]


def rows_of(events, now=NOW):
    return pj.StatusTracker().feed(events).snapshot(now, relevant_only=True)


def listed(events, side_sessions=False, now=NOW):
    return [t.run_id for t in your_turn.your_turn(rows_of(events, now), now, side_sessions=side_sessions)]


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def settings(side_sessions=False):
    return st.AgentsSettings(dict(da.DEMO_LABELS), True, "file", frozenset(), (), side_sessions)


def answer(store, level="off", side_sessions=False):
    view = api.AgentsView(store.path, clock=lambda: NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: settings(side_sessions))
    return api.attention(view, level, NOW)


# --- the rule ---------------------------------------------------------------------------------------------------------------
END = at(120)  # the side session's turn end (side()'s default)


@pytest.mark.parametrize("parent", [parent_working, parent_idle], ids=["working", "idle"])
def test_a_side_session_with_a_live_parent_is_left_out_of_your_turn(parent):
    events = parent() + side() + finished(LONE)
    rows = rows_of(events)
    assert rows[SIDE].link == "side-session" and rows[SIDE].parent_run_id == PARENT  # the tree's own fact
    assert your_turn.parent_live(rows[SIDE], rows, END)
    assert SIDE not in listed(events) and LONE in listed(events)


def test_a_side_session_whose_parent_ended_before_it_finished_is_listed():
    events = parent_ended() + side()  # the parent ended 300 s ago, the side session finished 120 s ago
    rows = rows_of(events)
    assert rows[PARENT].status == "ended" and not your_turn.parent_live(rows[SIDE], rows, END)
    assert listed(events) == [SIDE]


@pytest.mark.parametrize("level", LEVELS)
def test_a_parent_that_ends_after_the_side_session_reported_brings_nothing_back(store, level):
    """Review R1: liveness is judged at the side session's turn end. Closing the main session later must not list, and
    toast, every side session that already reported to it."""
    reported = [da.started(SIDE, at(9000), project=VEGA, parent=PARENT, link="side-session"),
                da.status(SIDE, at(8000), "working"), da.usage(SIDE, at(7230), 7), da.turn_ended(SIDE, at(7200)),
                da.status(SIDE, at(7199), "idle")]  # (the registry saw it go idle: no "may be stuck")
    events = [da.started(PARENT, at(9500), project=VEGA), da.status(PARENT, at(7300), "working")] + reported + [
        da.ended(PARENT, at(300), "success")]
    rows = rows_of(events)
    assert rows[PARENT].status == "ended" and your_turn.parent_live(rows[SIDE], rows, at(7200))
    assert listed(events) == [] and listed(events, side_sessions=True) == [SIDE]
    store.append(events)
    body = answer(store, level)
    assert body["your_turn"] == [] and not any(a["run_id"] == SIDE for a in body["alerts"])


def test_a_side_session_whose_parent_went_stale_before_it_finished_is_listed():
    events = parent_idle(quiet=pj.STALE_IDLE_S + 300) + side()
    rows = rows_of(events)
    assert rows[PARENT].stale and rows[PARENT].status != "ended"
    assert listed(events) == [SIDE]


def test_the_stale_cut_off_is_the_parents_own_stale_rule_at_the_turn_end():
    """A parent whose last activity came just under STALE_IDLE_S before the side session finished was still live then
    (even though it is stale now); just over it, nobody was listening."""
    rows = rows_of(parent_idle(quiet=120 + pj.STALE_IDLE_S - 60) + side())
    assert rows[PARENT].stale  # stale NOW, but not yet when the side session finished
    assert SIDE not in listed(parent_idle(quiet=120 + pj.STALE_IDLE_S - 60) + side())
    assert listed(parent_idle(quiet=120 + pj.STALE_IDLE_S + 60) + side()) == [SIDE]
    # fix round L1: exactly STALE_IDLE_S between its last activity and the turn end is not yet stale (A3b's "longer than")
    assert SIDE not in listed(parent_idle(quiet=120 + pj.STALE_IDLE_S) + side())


def test_a_side_session_whose_parent_is_unknown_is_listed():
    """A parent the store never saw (an unresolved desktop link, a pruned run): no parent known to be listening."""
    assert listed(side()) == [SIDE]


def test_the_real_desktop_link_path_is_the_same_fact():
    """Review R3: real side sessions get their link from the desktop index (run.info parent_desktop_id + parent_link),
    resolved by the tracker, never from run.started. The rule holds on that path."""
    events = parent_working() + [da.info(PARENT, at(4000), da.demo_desktop_id(0x51))] + [
        da.started(SIDE, at(3600), project=VEGA), da.status(SIDE, at(900), "working"), da.usage(SIDE, at(150), 7),
        da.turn_ended(SIDE, at(120)),
        da._event("run.info", kind="claude-code", key=f"{SIDE}:i", ts=at(3500), run=SIDE,
                  data={"desktop_id": da.demo_desktop_id(0x52), "parent_desktop_id": da.demo_desktop_id(0x51),
                        "parent_link": "side-session"}, source="claude.desktop-index")]
    rows = rows_of(events)
    assert rows[SIDE].link == "side-session" and rows[SIDE].parent_run_id == PARENT
    assert listed(events) == [] and listed(events, side_sessions=True) == [SIDE]


def test_a_parent_that_ended_exactly_when_the_side_session_finished_was_not_listening():
    """Fix round L1: the boundary. An end at the same source ts as the side session's turn end is "had ended by then"."""
    events = parent_working(600) + side() + [da.ended(PARENT, END, "success")]
    rows = rows_of(events)
    assert rows[PARENT].since == END and not your_turn.parent_live(rows[SIDE], rows, END)
    assert listed(events) == [SIDE]


def test_a_run_that_names_itself_as_its_parent_is_never_its_own_listener():
    """Fix round L1: a self-parent (forged or broken data) is no parent, so the side session is listed."""
    row = rows_of(parent_working())[PARENT]
    import dataclasses
    selfish = dataclasses.replace(row, link="side-session", parent_run_id=PARENT)
    assert not your_turn.parent_live(selfish, {PARENT: selfish}, END)


# --- fix round M1: only a side session that wakes its parent reports back -------------------------------------------------
_WAKE_MISSING = object()


def desktop_side(wake):
    """The working parent and a side session linked the way the desktop index writes it, with spawnedFrom.wakeParent
    `wake` (True, False, or _WAKE_MISSING: the key absent, as an older index writes it)."""
    data = {"desktop_id": da.demo_desktop_id(0x52), "parent_desktop_id": da.demo_desktop_id(0x51),
            "parent_link": "side-session", "side_session": True}
    if wake is not _WAKE_MISSING:
        data["wake_parent"] = wake
    return parent_working() + [da.info(PARENT, at(4000), da.demo_desktop_id(0x51))] + [
        da.started(SIDE, at(3600), project=VEGA), da.status(SIDE, at(900), "working"), da.usage(SIDE, at(150), 7),
        da.turn_ended(SIDE, at(120)), da.status(SIDE, at(119), "idle"),
        da._event("run.info", kind="claude-code", key=f"{SIDE}:i", ts=at(3500), run=SIDE, data=data,
                  source="claude.desktop-index")]


@pytest.mark.parametrize("wake,expected", [(True, True), (False, False), (_WAKE_MISSING, None)],
                         ids=["true", "false", "missing"])
def test_the_status_row_carries_wake_parent_from_the_desktop_index(wake, expected):
    assert rows_of(desktop_side(wake))[SIDE].wake_parent is expected


def test_a_non_boolean_wake_parent_is_unknown():
    from core.agents import projections
    assert [projections._flag(v) for v in (True, False, None, 1, "true", [True])] == [True, False, None, None, None,
                                                                                      None]


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("wake,hidden", [(True, True), (False, False), (_WAKE_MISSING, True)],
                         ids=["true", "false", "missing"])
def test_only_a_side_session_that_wakes_its_parent_is_left_out(store, level, wake, hidden):
    """wakeParent true or unknown: it reports to its live parent, left out (as before). False: the report only reaches
    an idle parent at its next turn, so it is listed and toasted like any finished run."""
    events = desktop_side(wake)
    assert (SIDE not in listed(events)) is hidden
    store.append(events)
    body = answer(store, level)
    assert (SIDE in [t["run_id"] for t in body["your_turn"]]) is not hidden
    assert any(a["run_id"] == SIDE and a["kind"] == "finished" for a in body["alerts"]) is not hidden
    assert body["count"] == 0  # the count never held "your turn" rows
    on = answer(store, level, side_sessions=True)
    assert SIDE in [t["run_id"] for t in on["your_turn"]]  # the switch on lists it whatever wakeParent says


@pytest.mark.parametrize("link", [None, "fork", "resume"])
def test_other_links_are_not_side_sessions(link):
    events = parent_working() + side(link=link)
    assert listed(events) == [SIDE]


def test_a_subagent_stays_out_as_before():
    events = parent_working() + side(link="subagent")
    assert listed(events) == []


@pytest.mark.parametrize("status,waiting", [("waiting_approval", "permission prompt"), ("waiting_input", "input needed")])
def test_a_side_session_that_needs_the_user_is_never_quiet(status, waiting):
    events = parent_working() + side() + [da.status(SIDE, at(30), status, waiting)]
    rows = rows_of(events)
    assert rows[SIDE].status == status and your_turn.parent_live(rows[SIDE], rows, END)
    assert not your_turn.quiet_side_session(rows[SIDE], rows, NOW, END)  # only the user can approve or answer


def test_a_failed_side_session_is_never_quiet():
    events = parent_working() + side() + [da.ended(SIDE, at(60), "fail")]
    rows = rows_of(events)
    assert rows[SIDE].outcome == "fail" and not your_turn.quiet_side_session(rows[SIDE], rows, NOW, END)


def test_the_switch_on_restores_the_old_list():
    events = parent_working() + side() + finished(LONE, end=200)
    assert listed(events) == [LONE]
    assert listed(events, side_sessions=True) == [SIDE, LONE]  # newest end first, as before CS
    rows = rows_of(events)
    assert not any(your_turn.quiet_side_session(row, rows, NOW, END) for run, row in rows.items() if run != SIDE)


def test_the_switch_on_lists_every_side_session_whatever_its_parent():
    for parent in (parent_working, parent_idle, parent_ended):
        assert SIDE in listed(parent() + side(), side_sessions=True)  # (an idle parent is listed too: its own turn)


# --- the attention answer: the list, the count, the toasts, the kept kinds ------------------------------------------------
@pytest.mark.parametrize("level", LEVELS)
def test_the_answer_leaves_the_side_session_out_of_the_list_and_its_toast(store, level):
    store.append(parent_working() + side() + finished(LONE, end=200))
    body = answer(store, level)
    assert [t["run_id"] for t in body["your_turn"]] == [LONE]
    assert [a["run_id"] for a in body["alerts"] if a["kind"] == "finished"] == [LONE]  # the toast path skips it
    assert body["count"] == 0 and body["items"] == []  # the count never held "your turn" rows (B4 defaults)
    assert SIDE not in json.dumps(body)


@pytest.mark.parametrize("level", LEVELS)
def test_the_switch_on_brings_the_list_and_toast_back_and_the_count_follows(store, level):
    store.append(parent_working() + side() + finished(LONE, end=200))
    off, on = answer(store, level), answer(store, level, side_sessions=True)
    assert [t["run_id"] for t in on["your_turn"]] == [SIDE, LONE]
    assert sorted(a["run_id"] for a in on["alerts"] if a["kind"] == "finished") == sorted([SIDE, LONE])
    assert on["count"] == off["count"] == 0  # one count everywhere: the same rule with the switch either way


@pytest.mark.parametrize("level", LEVELS)
def test_a_side_session_waiting_for_approval_is_still_listed_counted_and_toasted(store, level):
    store.append(parent_working() + side() + [da.status(SIDE, at(30), "waiting_approval", "permission prompt")])
    body = answer(store, level)
    assert [i["run_id"] for i in body["items"]] == [SIDE] and body["count"] == 1
    assert [a["kind"] for a in body["alerts"] if a["run_id"] == SIDE] == ["approval"]


@pytest.mark.parametrize("level", LEVELS)
def test_a_failed_side_session_is_still_listed_counted_and_toasted(store, level):
    store.append(parent_working() + side() + [da.ended(SIDE, at(60), "fail")])
    body = answer(store, level)
    assert [(i["run_id"], i["reason"]) for i in body["items"]] == [(SIDE, "failed")] and body["count"] == 1
    assert [a["kind"] for a in body["alerts"] if a["run_id"] == SIDE] == ["failed"]


@pytest.mark.parametrize("level", LEVELS)
def test_a_side_session_that_may_be_stuck_is_still_listed_counted_and_toasted(store, level):
    store.append(parent_working() + [da.started(SIDE, at(3600), project=VEGA, parent=PARENT, link="side-session"),
                                     da.status(SIDE, at(900), "working")])
    body = answer(store, level)
    assert [s["run_id"] for s in body["stuck"]] == [SIDE] and body["count"] == 1
    assert [a["kind"] for a in body["alerts"] if a["run_id"] == SIDE] == ["stuck"]


@pytest.mark.parametrize("level", LEVELS)
def test_a_side_session_whose_parent_ended_is_listed_in_the_answer(store, level):
    store.append(parent_ended() + side())
    body = answer(store, level)
    assert [t["run_id"] for t in body["your_turn"]] == [SIDE]
    assert [a["kind"] for a in body["alerts"] if a["run_id"] == SIDE] == ["finished"]


# --- the switch: stored in the seen file, off by default, through the collector's change shapes ---------------------------
def test_the_switch_is_off_by_default():
    assert st.DEFAULTS.side_sessions is False and settings().side_sessions is False


def test_the_change_shape_sets_and_clears_the_switch_and_refuses_anything_else():
    on = st.apply_change(st.DEFAULTS, {"side_sessions": True})
    assert on.side_sessions is True and st.apply_change(on, {"side_sessions": False}).side_sessions is False
    for bad in ({"side_sessions": 1}, {"side_sessions": "true"}, {"side_sessions": None},
                {"side_sessions": True, "titles": True}):
        with pytest.raises(st.ShapeError):
            st.apply_change(st.DEFAULTS, bad)


def test_every_other_change_keeps_the_switch():
    on = st.with_side_sessions(st.DEFAULTS, True)
    hashed = da.DEMO_HASHES[0]
    kept = [st.with_label(on, hashed, "Orion"), st.with_titles(on, True), st.with_hidden(on, hashed, True),
            st.without_names(on), st.with_seen(on, SIDE, at(120), now=NOW)]
    assert all(s.side_sessions is True for s in kept)


def test_the_switch_round_trips_through_the_seen_file_and_never_touches_the_settings_file(tmp_path):
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.with_side_sessions(st.with_label(st.DEFAULTS, VEGA, "Vega"), True), harden=lambda p: None,
            check=lambda p: None)
    assert "side_sessions" not in json.loads(path.read_text(encoding="utf-8"))  # an older collector still reads it
    seen = json.loads((tmp_path / st.SEEN_FILE).read_text(encoding="utf-8"))
    assert seen == {"version": 1, "seen": [], "side_sessions": True}
    loaded = st.load(path, check=lambda p: None)
    assert loaded.side_sessions is True and dict(loaded.labels) == {VEGA: "Vega"}
    assert st.load_seen(tmp_path / st.SEEN_FILE, check=lambda p: None) == ()  # B4's reader ignores the key
    st.save(path, st.with_side_sessions(loaded, False), harden=lambda p: None, check=lambda p: None)
    assert json.loads((tmp_path / st.SEEN_FILE).read_text(encoding="utf-8")) == {"version": 1, "seen": []}
    assert st.load(path, check=lambda p: None).side_sessions is False


def test_no_seen_file_is_written_while_the_switch_is_off_and_nothing_is_marked(tmp_path):
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.with_side_sessions(st.DEFAULTS, False), harden=lambda p: None, check=lambda p: None)
    assert not (tmp_path / st.SEEN_FILE).exists()


@pytest.mark.parametrize("value", [1, "true", None, [True], {"on": True}])
def test_only_a_literal_true_turns_the_switch_on(tmp_path, value):
    (tmp_path / st.SEEN_FILE).write_text(json.dumps({"version": 1, "seen": [], "side_sessions": value}),
                                         encoding="utf-8")
    assert st.load_seen_file(tmp_path / st.SEEN_FILE, check=lambda p: None) == ((), False)


def test_a_broken_seen_file_means_the_switch_is_off(tmp_path):
    (tmp_path / st.SEEN_FILE).write_text("{not json", encoding="utf-8")
    assert st.load_seen_file(tmp_path / st.SEEN_FILE, check=lambda p: None) == ((), False)


@pytest.mark.parametrize("level", LEVELS)
@pytest.mark.parametrize("on", [False, True])
def test_the_projects_answer_serves_the_switch_at_every_level(store, level, on):
    view = api.AgentsView(store.path, clock=lambda: NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: settings(on))
    assert api.projects(view, level, NOW)["side_sessions"] is on


def test_the_server_route_forwards_only_a_boolean_switch(tmp_path):
    """server.py's shape check: {"side_sessions": bool} reaches the collector; anything else is a 400 before it."""
    (tmp_path / "agents").mkdir()
    fake = a3b.FakeCollector()
    app, _ = a3b.app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        for on in (True, False):
            response = a3b.signed(client, "POST", "/api/agents/settings", {"side_sessions": on})
            assert response.status_code == 200 and response.verified
        for bad in ({"side_sessions": 1}, {"side_sessions": "yes"}, {"side_sessions": None},
                    {"side_sessions": True, "titles": True}):
            assert a3b.signed(client, "POST", "/api/agents/settings", bad).status_code == 400
    assert fake.changes == [{"side_sessions": True}, {"side_sessions": False}]


def test_the_collector_writes_the_switch_and_a_reader_sees_it(tmp_path):
    c, path = a3b.a_collector(tmp_path)
    with c.store:
        assert c._settings_command({"side_sessions": True})[0] == 200 and c.settings.side_sessions is True
        assert st.load(path).side_sessions is True
        assert c._settings_command({"project_hash": a3b.HASH_A, "label": "Orion"})[0] == 200
        assert st.load(path).side_sessions is True  # a rename keeps it
        assert c._settings_command({"side_sessions": "on"}) == (400, {"error": "invalid request"})
        assert c._settings_command({"side_sessions": False})[0] == 200 and st.load(path).side_sessions is False
