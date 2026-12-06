"""Stage 5.2 SN and FO: snooze a row, and focus mode (docs/briefs/s5-2-snfo-snooze-focus.md).

Under test: the one store (core/agents/quiet.py, agents-quiet.json next to the agents settings, written by the collector
only) and its one rules function (quiet.apply_change), which the collector's settings route, the demo stand-in and
(later) the desk's command route all call. A snoozed row is off the attention lists, the count and the alerts (so the
toasts, the chime and the taskbar dot) until its time is up or it rises again (a new approval, turn end or failure), and
is listed apart with its wake time; a row that resolves meanwhile leaves the snoozed list silently. Focus mode is served
with its end time and "hold everything"; it ends on time and survives a restart. The store is bounded, cleaned on every
write, holds run ids and times only, and a broken file means nothing is snoozed. Synthetic data only: temp stores and
folders, a fixed clock, never the real store or any of the user's files.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
import test_agents_a3b as a3b
from fastapi.testclient import TestClient

from core.agents import agents_settings as st
from core.agents import api, collector, quiet
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
ASKS = da.run_id("claude-code", 0x71)  # waiting for approval for 5 min: Needs you, in the count
DONE = da.run_id("claude-code", 0x72)  # its turn ended 2 min ago: Your turn
STUCK = da.run_id("claude-code", 0x73)  # working, quiet for 30 min: May be stuck, in the count
OTHER = da.run_id("claude-code", 0x74)  # working: on the board only
NOBODY = da.run_id("claude-code", 0x7F)  # a run the store never saw
VEGA = da.DEMO_HASHES[1]
LEVELS = api.PRIVACY_LEVELS


def at(seconds: float, now=NOW) -> str:
    return to_ts(now - timedelta(seconds=seconds))


def later(seconds: float, now=NOW) -> str:
    return to_ts(now + timedelta(seconds=seconds))


def asks_run(now=NOW):
    return [da.started(ASKS, at(3600, now), project=VEGA), da.status(ASKS, at(600, now), "working"),
            da.status(ASKS, at(300, now), "waiting_approval", "permission prompt")]


def done_run(now=NOW):
    return [da.started(DONE, at(3600, now), project=VEGA), da.status(DONE, at(900, now), "working"),
            da.usage(DONE, at(150, now), 7), da.turn_ended(DONE, at(120, now)), da.status(DONE, at(119, now), "idle")]


def stuck_run(now=NOW):
    return [da.started(STUCK, at(3600, now), project=VEGA), da.status(STUCK, at(1800, now), "working")]


def other_run(now=NOW):
    return [da.started(OTHER, at(3600, now), project=VEGA), da.status(OTHER, at(30, now), "working")]


def everything(now=NOW):
    return asks_run(now) + done_run(now) + stuck_run(now) + other_run(now)


def snooze(run, mark_s=60, until_s=15 * 60, now=NOW):
    """A snooze made `mark_s` ago that wakes `until_s` after NOW."""
    return (run, at(mark_s, now), later(until_s, now))


def settings(q=quiet.EMPTY):
    return st.AgentsSettings(dict(da.DEMO_LABELS), True, "file", quiet=q)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def view_of(store, q=quiet.EMPTY, now=NOW):
    return api.AgentsView(store.path, clock=lambda: now, local_tz=timezone.utc,
                          load_agents_settings=lambda: settings(q))


def listed(body) -> dict:
    return {"items": [i["run_id"] for i in body["items"]], "turn": [t["run_id"] for t in body["your_turn"]],
            "stuck": [s["run_id"] for s in body["stuck"]], "alerts": sorted(a["run_id"] for a in body["alerts"]),
            "snoozed": [s["run_id"] for s in body["snoozed"]], "count": body["count"]}


def anchors_of(rows: dict):
    return lambda run_id: rows.get(run_id)


# --- the change shapes ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("body", [
    {"snooze": ASKS, "minutes": 15}, {"snooze": ASKS, "minutes": 60}, {"wake": ASKS},
    {"focus": "on", "minutes": 30}, {"focus": "on", "minutes": 60}, {"focus": "on", "minutes": None},
    {"focus": "off"}, {"focus_hold_all": True}, {"focus_hold_all": False}])
def test_every_change_shape_is_taken_as_it_is(body):
    assert quiet.is_quiet_change(body) and quiet.normalize(body) == body


@pytest.mark.parametrize("body", [
    {"snooze": ASKS, "minutes": 30}, {"snooze": ASKS, "minutes": 0}, {"snooze": ASKS, "minutes": 15.0},
    {"snooze": ASKS, "minutes": True}, {"snooze": ASKS, "minutes": None}, {"snooze": "not-a-run", "minutes": 15},
    {"snooze": ASKS}, {"snooze": ASKS, "minutes": 15, "x": 1}, {"wake": 7}, {"wake": ASKS, "minutes": 15},
    {"focus": "on", "minutes": 15}, {"focus": "on", "minutes": 0}, {"focus": "on", "minutes": "30"},
    {"focus": "on"}, {"focus": "On", "minutes": 30}, {"focus": "off", "minutes": 30}, {"focus": True},
    {"focus_hold_all": 1}, {"focus_hold_all": "yes"}, [], "snooze", None])
def test_anything_else_is_not_a_change(body):
    assert quiet.normalize(body) is None
    with pytest.raises(quiet.ShapeError):
        quiet.apply_change(quiet.EMPTY, body, NOW, lambda run: at(10))


# --- the rules ------------------------------------------------------------------------------------------------------------
def test_a_snooze_is_marked_at_the_clock_and_wakes_after_its_minutes():
    for minutes in (15, 60):
        state, outcome = quiet.apply_change(quiet.EMPTY, {"snooze": ASKS, "minutes": minutes}, NOW, lambda run: at(300))
        assert outcome == "done" and state.snoozes == ((ASKS, to_ts(NOW), later(minutes * 60)),)


def test_the_mark_is_the_rows_newest_activity_when_a_source_clock_ran_ahead():
    ahead = later(30)
    state, _ = quiet.apply_change(quiet.EMPTY, {"snooze": ASKS, "minutes": 15}, NOW, lambda run: ahead)
    assert state.snoozes[0][1] == ahead  # so the snooze takes at once
    assert quiet.snoozed_now(state, {ASKS: ahead}, NOW) == {ASKS: (ahead, later(900))}


def test_a_snooze_of_a_run_with_no_row_is_refused():
    with pytest.raises(quiet.UnknownRun):
        quiet.apply_change(quiet.EMPTY, {"snooze": NOBODY, "minutes": 15}, NOW, lambda run: None)


def test_a_snooze_is_in_force_until_its_time_is_up_and_not_a_moment_after():
    state = quiet.QuietState((snooze(ASKS, until_s=900),))
    anchors = {ASKS: at(300)}
    assert ASKS in quiet.snoozed_now(state, anchors, NOW + timedelta(seconds=899))
    assert quiet.snoozed_now(state, anchors, NOW + timedelta(seconds=900)) == {}  # wakes on time
    assert quiet.snoozed_now(state, anchors, NOW + timedelta(hours=3)) == {}


def test_a_new_rise_wakes_the_row_at_once_and_one_at_the_mark_does_not():
    state = quiet.QuietState((snooze(ASKS, mark_s=60),))
    assert ASKS in quiet.snoozed_now(state, {ASKS: at(60)}, NOW)  # what was there when it was snoozed
    assert quiet.snoozed_now(state, {ASKS: at(59)}, NOW) == {}  # a newer approval, turn end or failure
    assert ASKS in quiet.snoozed_now(state, {}, NOW)  # a row on no list: in force until its time is up


def test_a_second_snooze_replaces_the_first():
    state, _ = quiet.apply_change(quiet.EMPTY, {"snooze": ASKS, "minutes": 60}, NOW, lambda run: at(10))
    state, _ = quiet.apply_change(state, {"snooze": ASKS, "minutes": 15}, NOW, lambda run: at(10))
    assert state.snoozes == ((ASKS, to_ts(NOW), later(900)),)


def test_wake_undoes_a_snooze_and_says_nothing_happened_when_there_was_none():
    state, _ = quiet.apply_change(quiet.EMPTY, {"snooze": ASKS, "minutes": 15}, NOW, lambda run: at(10))
    woken, outcome = quiet.apply_change(state, {"wake": ASKS}, NOW, lambda run: at(10))
    assert outcome == "done" and woken.snoozes == ()
    assert quiet.apply_change(woken, {"wake": ASKS}, NOW, lambda run: at(10)) == (woken, "nothing")


def test_every_write_drops_snoozes_that_ran_out_or_whose_run_is_gone():
    state = quiet.QuietState((snooze(ASKS, until_s=-1), snooze(DONE), snooze(STUCK)))
    rows = {ASKS: at(10), DONE: at(10), STUCK: at(10), OTHER: at(10)}  # ASKS ran out (its run is still held)
    new, _ = quiet.apply_change(state, {"snooze": OTHER, "minutes": 15}, NOW, rows.get)
    assert [s[0] for s in new.snoozes] == [DONE, STUCK, OTHER]
    gone, _ = quiet.apply_change(new, {"focus": "off"}, NOW, {OTHER: at(10)}.get)
    assert [s[0] for s in gone.snoozes] == [OTHER]


def test_the_snoozes_are_bounded_newest_kept(monkeypatch):
    monkeypatch.setattr(quiet, "MAX_SNOOZES", 3)
    state = quiet.EMPTY
    runs = [da.run_id("claude-code", 0x100 + n) for n in range(5)]
    for run in runs:
        state, _ = quiet.apply_change(state, {"snooze": run, "minutes": 15}, NOW, lambda r: at(10))
    assert [s[0] for s in state.snoozes] == runs[-3:]


@pytest.mark.parametrize("minutes", [30, 60])
def test_a_timed_focus_ends_on_time(minutes):
    state, outcome = quiet.apply_change(quiet.EMPTY, {"focus": "on", "minutes": minutes}, NOW, lambda run: None)
    assert outcome == "done" and state.focus == (to_ts(NOW), later(minutes * 60))
    assert quiet.focus_now(state, NOW + timedelta(seconds=minutes * 60 - 1)) == state.focus
    assert quiet.focus_now(state, NOW + timedelta(seconds=minutes * 60)) is None
    assert quiet.served_focus(state, NOW) == {"since": to_ts(NOW), "until": later(minutes * 60)}
    assert quiet.served_focus(state, NOW + timedelta(hours=2)) is None


def test_focus_until_turned_off_never_ends_by_itself_and_off_ends_it():
    state, _ = quiet.apply_change(quiet.EMPTY, {"focus": "on", "minutes": None}, NOW, lambda run: None)
    assert quiet.focus_now(state, NOW + timedelta(days=3)) == (to_ts(NOW), None)
    off, outcome = quiet.apply_change(state, {"focus": "off"}, NOW, lambda run: None)
    assert outcome == "done" and off.focus is None and quiet.focus_now(off, NOW) is None
    assert quiet.apply_change(off, {"focus": "off"}, NOW, lambda run: None)[1] == "nothing"


@pytest.mark.parametrize("minutes", [30, 60, None])
def test_focus_turned_on_again_while_on_keeps_its_start_and_takes_the_new_end(minutes):
    state, _ = quiet.apply_change(quiet.EMPTY, {"focus": "on", "minutes": 30}, NOW, lambda run: None)
    later_now = NOW + timedelta(minutes=10)
    again, outcome = quiet.apply_change(state, {"focus": "on", "minutes": minutes}, later_now, lambda run: None)
    end = None if minutes is None else to_ts(later_now + timedelta(minutes=minutes))
    assert outcome == "done" and again.focus == (to_ts(NOW), end)  # one period: the app's held count carries on


def test_focus_turned_on_after_the_last_one_ran_out_is_a_new_period():
    state = quiet.QuietState(focus=(at(3600), at(60)))
    new, _ = quiet.apply_change(state, {"focus": "on", "minutes": 30}, NOW, lambda run: None)
    assert new.focus == (to_ts(NOW), later(1800))


def test_the_mark_rule_from_the_trackers_rows_is_their_newest_activity():
    class Row:
        def __init__(self, since, last_active):
            self.since, self.last_active = since, last_active
    anchor_of = quiet.anchor_from_rows({ASKS: Row(at(600), at(30)), DONE: Row(at(600), None), STUCK: Row(None, None)})
    assert (anchor_of(ASKS), anchor_of(DONE), anchor_of(STUCK), anchor_of(NOBODY)) == (at(30), at(600), "", None)


def test_a_focus_that_ran_out_is_dropped_on_the_next_write():
    state = quiet.QuietState(focus=(at(3600), at(60)))
    new, _ = quiet.apply_change(state, {"focus_hold_all": True}, NOW, lambda run: None)
    assert new.focus is None and new.hold_all is True


def test_hold_everything_is_a_setting_that_outlasts_focus():
    state, outcome = quiet.apply_change(quiet.EMPTY, {"focus_hold_all": True}, NOW, lambda run: None)
    assert outcome == "done" and state.hold_all is True
    state, _ = quiet.apply_change(state, {"focus": "on", "minutes": 30}, NOW, lambda run: None)
    state, _ = quiet.apply_change(state, {"focus": "off"}, NOW, lambda run: None)
    assert state.hold_all is True
    assert quiet.apply_change(state, {"focus_hold_all": True}, NOW, lambda run: None)[1] == "nothing"


def test_snooze_and_focus_live_side_by_side():
    state, _ = quiet.apply_change(quiet.EMPTY, {"focus": "on", "minutes": 60}, NOW, lambda run: at(10))
    state, _ = quiet.apply_change(state, {"snooze": ASKS, "minutes": 15}, NOW, lambda run: at(10))
    assert state.focus is not None and [s[0] for s in state.snoozes] == [ASKS]
    state, _ = quiet.apply_change(state, {"wake": ASKS}, NOW, lambda run: at(10))
    assert state.focus is not None and state.snoozes == ()


# --- the file -------------------------------------------------------------------------------------------------------------
def no_check(_path):
    return None


def test_the_state_round_trips_through_its_own_file_with_run_ids_and_times_only(tmp_path):
    path = tmp_path / quiet.QUIET_FILE
    state = quiet.QuietState((snooze(ASKS), snooze(DONE, until_s=3600)), (to_ts(NOW), later(1800)), True)
    quiet.save(path, state, harden=no_check, check=no_check)
    assert quiet.load(path, check=no_check) == state
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert set(doc) == {"version", "snoozes", "focus", "hold_all"}  # no title, project, prompt or other content
    for run, mark, until in doc["snoozes"]:
        assert run in (ASKS, DONE) and quiet.parse_ts(mark) and quiet.parse_ts(until)
    assert all(quiet.parse_ts(t) for t in doc["focus"])


def test_the_agents_settings_load_reads_it_and_no_other_change_writes_or_drops_it(tmp_path):
    path = tmp_path / st.SETTINGS_FILE
    state = quiet.QuietState((snooze(ASKS),), (to_ts(NOW), None), False)
    quiet.save(quiet.quiet_path(path), state, harden=no_check, check=no_check)
    loaded = st.load(path, check=no_check)
    assert loaded.quiet == state
    for change in ({"titles": False}, {"project_hash": VEGA, "label": "Vega"}, {"project_hash": VEGA, "hidden": True},
                   {"side_sessions": True}, {"run_id": ASKS, "turn_ended_at": at(10)}):
        assert st.apply_change(loaded, change, NOW).quiet == state
    st.save(path, st.apply_change(loaded, {"titles": False}, NOW), harden=no_check, check=no_check)
    assert "snooze" not in path.read_text(encoding="utf-8")  # the settings file never holds it
    assert quiet.load(quiet.quiet_path(path), check=no_check) == state


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b'{"version": 2, "snoozes": []}',
                                     b'{"version": true, "snoozes": []}', b'{"version": 1, "snoozes": NaN}'])
def test_a_broken_file_means_nothing_is_snoozed_and_focus_is_off(tmp_path, content):
    path = tmp_path / quiet.QUIET_FILE
    path.write_bytes(content)
    assert quiet.load(path, check=no_check) == quiet.EMPTY


def test_a_bad_entry_is_dropped_on_its_own_and_a_planted_long_span_too(tmp_path):
    path = tmp_path / quiet.QUIET_FILE
    good = list(snooze(ASKS))
    doc = {"version": 1, "snoozes": [good, ["nope", at(1), later(60)], [DONE, at(1)], [STUCK, at(60), later(86400)],
                                     [OTHER, "2026-13-45T99:99:99.000Z", later(60)]],
           "focus": [at(60), later(86400)], "hold_all": "yes"}
    path.write_text(json.dumps(doc), encoding="utf-8")
    assert quiet.load(path, check=no_check) == quiet.QuietState((tuple(good),), None, False)


def test_an_oversized_or_untrusted_file_is_ignored(tmp_path):
    path = tmp_path / quiet.QUIET_FILE
    quiet.save(path, quiet.QuietState((snooze(ASKS),)), harden=no_check, check=no_check)

    def refuse(_path):
        raise st.winsec.NotPrivate("planted")

    assert quiet.load(path, check=refuse) == quiet.EMPTY
    path.write_bytes(b" " * (quiet.QUIET_MAX_BYTES + 1))
    assert quiet.load(path, check=no_check) == quiet.EMPTY
    assert quiet.load(None) == quiet.EMPTY


def test_the_full_bound_fits_the_file_limit(tmp_path):
    path = tmp_path / quiet.QUIET_FILE
    runs = [da.run_id("claude-code", 0x1000 + n) for n in range(quiet.MAX_SNOOZES)]
    state = quiet.QuietState(tuple(snooze(run) for run in runs), (to_ts(NOW), None), True)
    quiet.save(path, state, harden=no_check, check=no_check)
    assert path.stat().st_size <= quiet.QUIET_MAX_BYTES and quiet.load(path, check=no_check) == state


# --- the attention answer -------------------------------------------------------------------------------------------------
def test_without_snoozes_every_row_is_listed(store):
    store.append(everything())
    body = api.attention(view_of(store), "off", NOW)
    assert listed(body) == {"items": [ASKS], "turn": [DONE], "stuck": [STUCK], "alerts": sorted([ASKS, DONE, STUCK]),
                            "snoozed": [], "count": 2}
    assert body["hold"] is None and body["hold_all"] is False


@pytest.mark.parametrize("level", LEVELS)
def test_a_snoozed_row_is_off_the_lists_the_count_and_the_alerts_and_listed_apart(store, level):
    store.append(everything())
    plain = api.attention(view_of(store), level, NOW)
    q = quiet.QuietState((snooze(ASKS, until_s=900), snooze(DONE, until_s=3600)))
    body = api.attention(view_of(store, q), level, NOW)
    assert listed(body) == {"items": [], "turn": [], "stuck": [STUCK], "alerts": [STUCK], "snoozed": [ASKS, DONE],
                            "count": 1}  # soonest wake first
    asks, done = body["snoozed"]
    assert (asks["level"], asks["until"], asks["snoozed_at"]) == ("needs", later(900), at(60))
    assert (done["level"], done["until"]) == ("turn", later(3600))
    named = {i["run_id"]: i for i in plain["items"] + plain["your_turn"]}
    for row in body["snoozed"]:  # named exactly as the lists name them (masked per privacy)
        for key in ("project", "project_masked", "project_hash", "title", "kind", "model", "desktop_id"):
            assert row[key] == named[row["run_id"]][key]


def test_a_snoozed_stuck_row_is_a_needs_you_row(store):
    store.append(everything())
    body = api.attention(view_of(store, quiet.QuietState((snooze(STUCK),))), "off", NOW)
    assert listed(body)["stuck"] == [] and body["snoozed"][0]["level"] == "needs" and body["count"] == 1


def test_at_its_wake_time_the_row_is_back_with_the_same_alert(store):
    """Wakes at the right time; the alert id is the one already handled, so the app's wake chime (not a second toast)
    is what tells the user (frontend/src/alerts/quietSignals.ts)."""
    store.append(everything())
    q = quiet.QuietState((snooze(ASKS, until_s=900),))
    before = api.attention(view_of(store), "off", NOW)["alerts"]
    still = api.attention(view_of(store, q, NOW + timedelta(seconds=899)), "off", NOW + timedelta(seconds=899))
    woke = api.attention(view_of(store, q, NOW + timedelta(seconds=900)), "off", NOW + timedelta(seconds=900))
    assert listed(still)["snoozed"] == [ASKS] and ASKS not in listed(still)["items"]
    assert listed(woke)["items"] == [ASKS] and woke["snoozed"] == []
    assert still["woke"] == [] and woke["woke"] == [ASKS]  # woken by time: the app's one wake chime
    assert {a["alert_id"] for a in woke["alerts"] if a["run_id"] == ASKS} == \
        {a["alert_id"] for a in before if a["run_id"] == ASKS}


def test_a_new_approval_wakes_it_early_with_a_new_alert(store):
    store.append(everything())
    q = quiet.QuietState((snooze(ASKS, mark_s=60),))
    old = {a["alert_id"] for a in api.attention(view_of(store), "off", NOW)["alerts"] if a["run_id"] == ASKS}
    assert listed(api.attention(view_of(store, q), "off", NOW))["snoozed"] == [ASKS]
    store.append([da.status(ASKS, at(40), "working"), da.status(ASKS, at(20), "waiting_approval", "permission prompt")])
    body = api.attention(view_of(store, q), "off", NOW)
    assert listed(body)["items"] == [ASKS] and body["snoozed"] == [] and body["woke"] == []  # woken by the rise
    new = {a["alert_id"] for a in body["alerts"] if a["run_id"] == ASKS}
    assert new and new != old  # a new rise: the app toasts and chimes it as usual


def test_a_new_turn_end_wakes_a_snoozed_your_turn_row(store):
    store.append(everything())
    q = quiet.QuietState((snooze(DONE, mark_s=60),))
    assert listed(api.attention(view_of(store, q), "off", NOW))["snoozed"] == [DONE]
    store.append([da.prompted(DONE, at(50)), da.status(DONE, at(49), "working"), da.turn_ended(DONE, at(20)),
                  da.status(DONE, at(19), "idle")])
    body = api.attention(view_of(store, q), "off", NOW)
    assert listed(body)["turn"] == [DONE] and body["snoozed"] == []


def test_a_snoozed_row_that_resolves_meanwhile_leaves_silently(store):
    store.append(everything())
    q = quiet.QuietState((snooze(ASKS, mark_s=60, until_s=900),))
    store.append([da.status(ASKS, at(30), "working")])  # answered elsewhere: no longer needs the user
    body = api.attention(view_of(store, q), "off", NOW)
    assert ASKS not in listed(body)["items"] and body["snoozed"] == []  # not listed as snoozed either
    woke = api.attention(view_of(store, q, NOW + timedelta(seconds=900)), "off", NOW + timedelta(seconds=900))
    # the approval does not come back (a quiet working run may later count as stuck: that is a new rise of its own)
    assert ASKS not in listed(woke)["items"] and woke["snoozed"] == [] and woke["woke"] == []
    assert not [a for a in woke["alerts"] if a["run_id"] == ASKS and a["kind"] == "approval"]


def test_a_snooze_of_a_row_on_no_list_lists_nothing_and_hides_nothing(store):
    store.append(everything())
    body = api.attention(view_of(store, quiet.QuietState((snooze(OTHER),))), "off", NOW)
    assert body["snoozed"] == [] and listed(body)["count"] == 2


def test_a_cost_alert_is_never_snoozed_with_its_row(store, monkeypatch):
    store.append(everything())
    cost = {"alert_id": "cost-asks", "run_id": ASKS, "kind": "cost", "raised_at": at(10)}
    monkeypatch.setattr(api, "b7_cost_alerts", lambda view, state, now, level: [dict(cost)])
    body = api.attention(view_of(store, quiet.QuietState((snooze(ASKS),))), "off", NOW)
    assert ASKS not in listed(body)["items"] and [s["run_id"] for s in body["snoozed"]] == [ASKS]
    assert [a["alert_id"] for a in body["alerts"] if a["run_id"] == ASKS] == ["cost-asks"]  # about money: still served


def test_woken_by_time_is_only_a_row_back_on_a_list_that_has_not_risen_since():
    state = quiet.QuietState((snooze(ASKS, mark_s=60, until_s=-1), snooze(DONE, mark_s=60, until_s=-1),
                              snooze(STUCK, mark_s=60, until_s=600), snooze(OTHER, mark_s=60, until_s=-1)))
    anchors = {ASKS: at(300), DONE: at(30), STUCK: at(300)}  # DONE rose after its mark; OTHER is on no list
    assert quiet.woken_now(state, anchors, NOW) == [ASKS]  # STUCK is still snoozed


def test_a_snooze_undone_with_wake_now_is_never_woken_by_time(store):
    store.append(everything())
    undone, _ = quiet.apply_change(quiet.QuietState((snooze(ASKS),)), {"wake": ASKS}, NOW, lambda run: at(10))
    later_now = NOW + timedelta(seconds=900)
    body = api.attention(view_of(store, undone, later_now), "off", later_now)
    assert body["woke"] == [] and body["snoozed"] == []


def test_focus_and_hold_everything_are_served_with_their_times(store):
    store.append(everything())
    q = quiet.QuietState(focus=(at(60), later(1800)), hold_all=True)
    body = api.attention(view_of(store, q), "semi", NOW)
    assert body["hold"] == {"since": at(60), "until": later(1800)} and body["hold_all"] is True
    ended = api.attention(view_of(store, q, NOW + timedelta(seconds=1800)), "semi", NOW + timedelta(seconds=1800))
    assert ended["hold"] is None and ended["hold_all"] is True
    until_off = quiet.QuietState(focus=(at(60), None))
    assert api.attention(view_of(store, until_off), "full", NOW)["hold"] == {"since": at(60), "until": None}


def test_focus_never_takes_a_row_off_the_lists(store):
    """Focus holds sounds and toasts in the app; the lists, the count and the taskbar dot still show everything."""
    store.append(everything())
    body = api.attention(view_of(store, quiet.QuietState(focus=(at(60), None), hold_all=True)), "off", NOW)
    assert listed(body)["count"] == 2 and listed(body)["alerts"] == sorted([ASKS, DONE, STUCK])


def test_snooze_and_focus_together(store):
    store.append(everything())
    q = quiet.QuietState((snooze(ASKS),), (at(60), later(1800)), False)
    body = api.attention(view_of(store, q), "off", NOW)
    assert listed(body)["snoozed"] == [ASKS] and body["hold"]["until"] == later(1800) and body["count"] == 1


def test_while_late_nothing_snoozed_is_served(store, monkeypatch):
    store.append(everything())
    view = view_of(store, quiet.QuietState((snooze(ASKS),)))
    monkeypatch.setattr(view, "warmup", lambda: "late")
    body = api.attention(view, "off", NOW)
    assert body["snoozed"] == [] and body["items"] == [] and body["count"] == 0


# --- the collector: the one route, the restart, the clean-up --------------------------------------------------------------
def live_collector(tmp_path, events=None):
    real = datetime.now(timezone.utc)
    c, path = a3b.a_collector(tmp_path)
    c.tracker.feed(everything(real) if events is None else events)
    return c, path, real


def test_the_collector_snoozes_a_row_and_it_survives_a_restart(tmp_path, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    c, path, real = live_collector(tmp_path)
    with c.store:
        status, body = c._settings_command({"snooze": ASKS, "minutes": 15})
        assert status == 200 and body["ok"] is True and body["result"] == "done"
        ((run, mark, until),) = c.settings.quiet.snoozes
        assert run == ASKS and to_ts(real - timedelta(seconds=1)) <= mark <= to_ts(datetime.now(timezone.utc))
        assert quiet.parse_ts(until) - quiet.parse_ts(mark) <= timedelta(minutes=15)
        assert st.load(path).quiet == c.settings.quiet
        assert c._settings_command({"focus": "on", "minutes": None})[0] == 200
    restarted, _ = a3b.a_collector(tmp_path)  # a new collector reads its settings (and the quiet state) at start
    with restarted.store:
        assert restarted.settings.quiet == c.settings.quiet and restarted.settings.quiet.focus[1] is None
    assert ASKS not in caplog.text  # only counts are logged


def test_the_collector_route_goes_through_the_one_rules_function(tmp_path, monkeypatch):
    calls = []
    real_apply = quiet.apply_change

    def spy(state, body, now, anchor_of):
        calls.append(body)
        return real_apply(state, body, now, anchor_of)

    monkeypatch.setattr(quiet, "apply_change", spy)
    c, _path, _ = live_collector(tmp_path)
    with c.store:
        for body in ({"snooze": ASKS, "minutes": 60}, {"wake": ASKS}, {"focus": "on", "minutes": 30},
                     {"focus": "off"}, {"focus_hold_all": True}):
            assert c._settings_command(body)[0] == 200
    demo_path = a3b.make_store(tmp_path / "demo.sqlite3", everything(datetime.now(timezone.utc)))
    assert da.DemoCollector(demo_path).settings({"snooze": ASKS, "minutes": 15}).state == "ok"
    assert len(calls) == 6 and calls[-1] == {"snooze": ASKS, "minutes": 15}


@pytest.mark.parametrize("body, answer", [
    ({"snooze": NOBODY, "minutes": 15}, (400, {"error": "unknown run"})),
    ({"snooze": ASKS, "minutes": 30}, (400, {"error": "invalid request"})),
    ({"focus": "on", "minutes": 15}, (400, {"error": "invalid request"})),
    ({"focus_hold_all": "yes"}, (400, {"error": "invalid request"}))])
def test_a_refused_change_writes_nothing(tmp_path, body, answer):
    c, path, _ = live_collector(tmp_path)
    with c.store:
        assert c._settings_command(body) == answer
    assert not quiet.quiet_path(path).exists() and c.settings.quiet == quiet.EMPTY


def test_a_failed_save_leaves_the_state_as_it_was(tmp_path, monkeypatch):
    c, _path, _ = live_collector(tmp_path)
    with c.store:
        assert c._settings_command({"snooze": ASKS, "minutes": 15})[0] == 200
        before = c.settings.quiet

        def broken(*_a, **_k):
            raise OSError("disk full")

        monkeypatch.setattr(quiet, "save", broken)
        assert c._settings_command({"wake": ASKS}) == (500, {"error": "settings not saved"})
        assert c.settings.quiet == before


def test_a_collector_without_a_settings_file_answers_503(tmp_path):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    c = collector.Collector(store, {}, settings_path=None, settings=st.DEFAULTS)
    c.tracker.feed(everything(datetime.now(timezone.utc)))
    with store:
        assert c._settings_command({"focus": "off"}) == (503, {"error": "no settings file"})


def test_the_wipe_that_resets_the_salt_keeps_snoozes_and_focus(tmp_path):
    c, path, _ = live_collector(tmp_path)
    with c.store:
        assert c._settings_command({"project_hash": VEGA, "label": "Vega"})[0] == 200
        assert c._settings_command({"snooze": ASKS, "minutes": 60})[0] == 200
        assert c._settings_command({"focus": "on", "minutes": 60})[0] == 200
        kept = c.settings.quiet
        c._clear_labels()
        assert c.settings.labels == {} and c.settings.quiet == kept
        assert c._settings_command({"titles": True})[0] == 200 and c.settings.quiet == kept
    assert st.load(path).quiet == kept


def test_the_collector_snooze_reaches_the_answer_through_the_file(tmp_path):
    """End to end inside the backend: the collector writes the state, the view reads it next to the store."""
    real = datetime.now(timezone.utc)
    c, path, _ = live_collector(tmp_path)
    with c.store:
        c.store.append(everything(real))
        assert c._settings_command({"snooze": ASKS, "minutes": 15})[0] == 200
        assert c._settings_command({"focus": "on", "minutes": 30})[0] == 200
        view = api.AgentsView(c.store.path, clock=lambda: real, local_tz=timezone.utc,
                              **api.a3b_settings(path=path))
        body = api.attention(view, "off", real)
    assert listed(body)["snoozed"] == [ASKS] and ASKS not in listed(body)["items"] and body["count"] == 1
    assert body["hold"]["since"] <= to_ts(datetime.now(timezone.utc)) and body["hold"]["until"] is not None


# --- server.py: the signed window request ---------------------------------------------------------------------------------
def test_the_server_route_forwards_only_the_quiet_shapes(tmp_path):
    (tmp_path / "agents").mkdir()
    fake = a3b.FakeCollector()
    app, _ = a3b.app_for(tmp_path, collector=fake)
    good = [{"snooze": ASKS, "minutes": 15}, {"wake": ASKS}, {"focus": "on", "minutes": None}, {"focus": "off"},
            {"focus_hold_all": True}]
    with TestClient(app) as client:
        for body in good:
            response = a3b.signed(client, "POST", "/api/agents/settings", body)
            assert response.status_code == 200 and response.verified
        for bad in ({"snooze": ASKS, "minutes": 5}, {"snooze": ASKS, "minutes": 15, "titles": True}, {"wake": 1},
                    {"focus": "on", "minutes": 45}, {"focus": "maybe"}, {"focus_hold_all": None}):
            response = a3b.signed(client, "POST", "/api/agents/settings", bad)
            assert response.status_code == 400 and response.verified
        unsigned = client.post("/api/agents/settings", json={"snooze": ASKS, "minutes": 15})
        assert unsigned.status_code == 401
    assert fake.changes == good


def test_the_server_names_an_unknown_run_with_its_fixed_word(tmp_path):
    (tmp_path / "agents").mkdir()
    fake = a3b.FakeCollector(api.CollectorAnswer("error", {"error": "unknown run"}, 400))
    app, _ = a3b.app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        response = a3b.signed(client, "POST", "/api/agents/settings", {"snooze": NOBODY, "minutes": 15})
    assert response.status_code == 400 and response.json()["detail"]["error"] == "unknown run"


# --- the demo stand-in (the e2e's collector) ------------------------------------------------------------------------------
def test_the_demo_collector_snoozes_wakes_focuses_and_expires_by_the_same_rules(tmp_path):
    real = datetime.now(timezone.utc)
    path = a3b.make_store(tmp_path / "demo.sqlite3", everything(real))
    demo = da.DemoCollector(path, now=lambda: real)
    assert demo.settings({"snooze": ASKS, "minutes": 15}).body["result"] == "done"
    assert demo.settings({"snooze": NOBODY, "minutes": 15}).body == {"error": "unknown run"}
    assert demo.settings({"snooze": ASKS, "minutes": 2}).body == {"error": "invalid request"}
    assert demo.settings({"focus": "on", "minutes": 30}).state == "ok"
    assert demo.settings({"titles": True}).state == "ok" and demo.load_settings().quiet.focus is not None
    demo.quiet_expire()
    q = demo.load_settings().quiet
    assert quiet.snoozed_now(q, {}, real) == {} and quiet.focus_now(q, real) is None
    assert demo.settings({"focus": "on", "minutes": None}).state == "ok"
    demo.quiet_expire()  # "until I turn it off" is never expired by time
    assert quiet.focus_now(demo.load_settings().quiet, real) is not None
    da.b4_reset(demo)  # the e2e's clean-up: no snoozes, focus off
    assert demo.load_settings().quiet == quiet.EMPTY
