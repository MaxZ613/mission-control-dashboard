"""Stage 5.1 HR: "Hide this run" (docs/briefs/s5-hr-hide-run.md).

Under test: a hide mark (run id + the time it was hidden, held by the collector in agents-hidden-runs.json) takes the run,
and every run under it, off the live board, the one "needs you" count, the toasts, Your turn and the stuck list, while
nothing in it happened after the mark; any newer activity or observation brings it back, an older one arriving late does
not; hiding a root hides its family; the mark survives a collector restart; "Show again" removes it; the wipe clears the
marks; the change is a signed window request (the settings route), refused with a fixed word when it is malformed,
unsigned or names a run that is not on the board; the marks file is bounded and hardened like the seen marks. Every
privacy level. Synthetic data only: temp stores and folders, a fixed clock, never the real store.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
import test_agents_a3b as a3b
from fastapi.testclient import TestClient

from core.agents import agents_settings as st
from core.agents import api, collector, hidden_runs
from core.agents import projections as pj
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc)
STUCK = da.run_id("claude-code", 0x61)  # working, quiet for 30 min: "may be stuck", on the board
DONE = da.run_id("claude-code", 0x62)  # its turn ended 2 min ago: "your turn"
ASKS = da.run_id("claude-code", 0x63)  # waiting for approval: on Needs you and in the count
KID = da.run_id("claude-code", 0x64)  # a subagent of STUCK
GRAND = da.run_id("claude-code", 0x65)  # a subagent of KID
OTHER = da.run_id("claude-code", 0x66)  # an unrelated working run (always shown)
NOBODY = da.run_id("claude-code", 0x6F)  # a run the store never saw
VEGA = da.DEMO_HASHES[1]
LEVELS = api.PRIVACY_LEVELS


def at(seconds: float, now=NOW) -> str:
    return to_ts(now - timedelta(seconds=seconds))


def stuck_run(now=NOW):
    return [da.started(STUCK, at(3600, now), project=VEGA), da.status(STUCK, at(1800, now), "working")]


def family(now=NOW):
    """STUCK with a subagent KID (and KID's own subagent GRAND), all quiet for 30 minutes."""
    return stuck_run(now) + [
        da.started(KID, at(3000, now), project=VEGA, parent=STUCK, link="subagent"),
        da.status(KID, at(1910, now), "working"), da.usage(KID, at(1900, now), 3, parent=STUCK),
        da.started(GRAND, at(2900, now), project=VEGA, parent=KID, link="subagent"),
        da.status(GRAND, at(1960, now), "working"), da.usage(GRAND, at(1950, now), 4, parent=KID)]


def done_run(now=NOW):
    return [da.started(DONE, at(3600, now), project=VEGA), da.status(DONE, at(900, now), "working"),
            da.usage(DONE, at(150, now), 7), da.turn_ended(DONE, at(120, now)), da.status(DONE, at(119, now), "idle")]


def asks_run(now=NOW):
    return [da.started(ASKS, at(3600, now), project=VEGA), da.status(ASKS, at(600, now), "working"),
            da.status(ASKS, at(300, now), "waiting_approval", "permission prompt")]


def other_run(now=NOW):
    return [da.started(OTHER, at(3600, now), project=VEGA), da.status(OTHER, at(30, now), "working")]


def everything(now=NOW):
    return family(now) + done_run(now) + asks_run(now) + other_run(now)


def rows_of(events, now=NOW):
    return pj.StatusTracker().feed(events).snapshot(now, relevant_only=True)


def stamped_info(run, ts, *, stamped=True):
    """A desktop-index run.info at `ts`: stamped by the source (lastActivityAt), or not (the index's "now")."""
    data = {"desktop_id": da.demo_desktop_id(int(run[-2:], 16))}
    if stamped:
        data["last_activity_ts"] = ts
    return da._event("run.info", kind="claude-code", key=f"{run}:{ts}:{stamped}", ts=ts, run=run, data=data,
                     source="claude.desktop-index")


def hidden_of(events, marks, now=NOW):
    """The pure rule over one tracker fed `events`: its relevant rows and its meaningful activity map."""
    tracker = pj.StatusTracker().feed(events)
    return hidden_runs.hidden_ids(tracker.snapshot(now, relevant_only=True), marks, tracker._meaningful_activity())


def settings(marks=()):
    return st.AgentsSettings(dict(da.DEMO_LABELS), True, "file", frozenset(), (), False, tuple(marks))


HID = at(60)  # a hide made a minute ago (after every activity in everything())


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def view_of(store, marks=()):
    return api.AgentsView(store.path, clock=lambda: NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: settings(marks))


def board_ids(live) -> set:
    out = set()

    def walk(runs):
        for r in runs:
            out.add(r["run_id"])
            walk(r["children"])

    for g in live["groups"]:
        walk(g["runs"])
    walk(live["older"])
    return out


def tree_ids(live) -> set:
    return {n["run_id"] for n in live["tree"]["nodes"]}


def attention_ids(body) -> set:
    return {i["run_id"] for i in body["items"] + body["your_turn"] + body["stuck"] + body["alerts"]}


# --- the rule -----------------------------------------------------------------------------------------------------------------
def test_without_marks_everything_is_on_the_board_and_needs_you(store):
    """The fixture's baseline: the stuck family on the board and the stuck list, DONE in Your turn, ASKS counted."""
    store.append(everything())
    live, body = api.live(view_of(store), "off", NOW), api.attention(view_of(store), "off", NOW)
    assert {STUCK, KID, GRAND, DONE, ASKS, OTHER} <= board_ids(live)
    assert [s["run_id"] for s in body["stuck"]] == [STUCK] and [t["run_id"] for t in body["your_turn"]] == [DONE]
    assert [i["run_id"] for i in body["items"]] == [ASKS] and body["count"] == 2
    assert live["hidden"] == [] and live["hidden_total"] == 0


@pytest.mark.parametrize("level", LEVELS)
def test_a_hidden_run_leaves_the_board_the_count_the_toasts_your_turn_and_the_stuck_list(store, level):
    store.append(everything())
    marks = [(STUCK, HID), (DONE, HID), (ASKS, HID)]
    live, body = api.live(view_of(store, marks), level, NOW), api.attention(view_of(store, marks), level, NOW)
    hidden = {STUCK, KID, GRAND, DONE, ASKS}
    assert not hidden & board_ids(live) and not hidden & tree_ids(live)
    assert OTHER in board_ids(live)
    assert live["counts"] == {"working": 1, "waiting": 0, "idle": 0, "older_idle": 0}  # OTHER only
    assert not hidden & attention_ids(body)
    assert body["count"] == 0 and body["items"] == [] and body["your_turn"] == [] and body["stuck"] == []
    assert body["alerts"] == []


def test_a_hidden_run_is_hidden_from_the_pure_rule_with_its_subtree():
    assert hidden_of(everything(), [(STUCK, HID)]) == {STUCK, KID, GRAND}
    assert hidden_of(everything(), [(KID, HID)]) == {KID, GRAND}  # a mid-family run: itself and below, not above
    assert hidden_of(everything(), [(NOBODY, HID)]) == frozenset()  # a mark for a run not in the rows: nothing
    assert hidden_of(everything(), []) == frozenset()


@pytest.mark.parametrize("newer", ["usage", "observation", "run.info", "child usage", "grandchild usage"])
def test_any_newer_activity_or_observation_brings_the_run_back_at_once(store, newer):
    late = {"usage": da.usage(STUCK, at(30), 9),
            "observation": da.status(STUCK, at(30), "idle"),
            "run.info": stamped_info(STUCK, at(30)),
            "child usage": da.usage(KID, at(30), 9, parent=STUCK),
            "grandchild usage": da.usage(GRAND, at(30), 9, parent=KID)}[newer]
    store.append(everything() + [late])
    live = api.live(view_of(store, [(STUCK, HID)]), "off", NOW)
    assert {STUCK, KID, GRAND} <= board_ids(live) | tree_ids(live)  # the family is back, its root shown with it
    assert live["hidden"] == [] and live["hidden_total"] == 0
    assert hidden_of(everything() + [late], [(STUCK, HID)]) == frozenset()


def test_an_older_observation_arriving_late_does_not_bring_it_back(store):
    late = [da.status(STUCK, at(1200), "working"), da.usage(KID, at(1100), 9, parent=STUCK)]  # older than the hide
    store.append(everything())
    store.append(late)  # stored after the hide was made, but their source times are before it
    live = api.live(view_of(store, [(STUCK, HID)]), "off", NOW)
    assert not {STUCK, KID, GRAND} & (board_ids(live) | tree_ids(live))
    assert [h["run_id"] for h in live["hidden"]] == [STUCK]


def test_activity_exactly_at_the_mark_keeps_it_hidden():
    """The boundary: "newer than the hide" is strictly after it (the collector marks at the newest activity or later)."""
    events = everything() + [da.usage(STUCK, HID, 9)]
    assert STUCK in hidden_of(events, [(STUCK, HID)])
    assert STUCK not in hidden_of(events, [(STUCK, at(61))])


LATE_KID = da.run_id("claude-code", 0x67)  # a subagent of STUCK that starts after the hide


@pytest.mark.parametrize("gone", ["ended", "quiet transcript"])
def test_a_comeback_is_for_good_when_the_child_that_brought_it_leaves_the_live_rows(store, gone):
    """Review R1: a child started after the hide brings STUCK back; once that child ends (or its transcript goes quiet
    past the active window) it leaves the relevant rows, and STUCK must stay on the board, not hide itself again."""
    if gone == "ended":
        late = [da.started(LATE_KID, at(50), project=VEGA, parent=STUCK, link="subagent"),
                da.status(LATE_KID, at(40), "working"), da.status(LATE_KID, at(10), "ended")]
    else:  # transcript only (no observation), its last activity older than the active window but newer than the hide
        late = [da.started(LATE_KID, at(55), project=VEGA, parent=STUCK, link="subagent")]
    hid = HID if gone == "ended" else at(58)
    now = NOW if gone == "ended" else NOW + timedelta(seconds=pj.ACTIVE_WINDOW_S + 60)
    store.append(everything() + late)
    assert LATE_KID not in pj.StatusTracker().feed(everything() + late).snapshot(now, relevant_only=True)  # it left
    view = api.AgentsView(store.path, clock=lambda: now, local_tz=timezone.utc,
                          load_agents_settings=lambda: settings([(STUCK, hid)]))
    live, body = api.live(view, "off", now), api.attention(view, "off", now)
    assert STUCK in board_ids(live) and live["hidden"] == [] and live["hidden_total"] == 0
    assert STUCK in {i["run_id"] for i in body["stuck"]}  # back on the stuck list too


def test_hiding_the_root_hides_the_family_and_a_child_coming_back_brings_its_root():
    assert hidden_of(family(), [(STUCK, HID)]) == {STUCK, KID, GRAND}
    assert hidden_of(family() + [da.usage(GRAND, at(10), 1, parent=KID)], [(STUCK, HID)]) == frozenset()


def test_a_root_hides_a_family_row_whose_parent_row_is_missing():
    """A child that names the root as its root but whose parent row is not in the rows (pruned, not seen yet)."""
    events = stuck_run() + [da._event("run.started", kind="claude-code", key=f"{GRAND}:s", ts=at(2000), run=GRAND,
                                      data={"model": "claude-sonnet-5-5"}, source="claude.transcript", parent=KID,
                                      root=STUCK, link="subagent"),
                            da.status(GRAND, at(1960), "working"), da.usage(GRAND, at(1950), 4, parent=KID)] + other_run()
    rows = rows_of(events)
    assert rows[GRAND].root_run_id == STUCK and KID not in rows
    assert hidden_of(events, [(STUCK, HID)]) == {STUCK, GRAND}
    assert hidden_of(events, [(GRAND, HID)]) == {GRAND}  # (GRAND is not a root: nothing else)
    assert hidden_of(events, [(OTHER, at(10))]) == {OTHER}  # GRAND's walk stops at the missing row
    # newer activity in the rooted-only child brings its root back too
    assert hidden_of(events + [da.usage(GRAND, at(30), 5, parent=KID)], [(STUCK, HID)]) == frozenset()


def test_a_parent_cycle_in_forged_data_never_loops():
    import dataclasses
    rows = rows_of(family())
    rows[STUCK] = dataclasses.replace(rows[STUCK], parent_run_id=GRAND)  # STUCK -> GRAND -> KID -> STUCK
    assert hidden_runs.subtree(rows, KID) == {KID, GRAND, STUCK}
    assert hidden_runs.subtree(rows, NOBODY) == set()


def test_a_restart_derives_the_same_answer(store):
    """A new view (the server restarted) over the same store and marks: the same board and the same Hidden list."""
    store.append(everything())
    marks = [(STUCK, HID), (DONE, at(300))]  # DONE's mark is before its last activity: not in force
    first, second = api.live(view_of(store, marks), "off", NOW), api.live(view_of(store, marks), "off", NOW)
    assert first == second
    assert [h["run_id"] for h in first["hidden"]] == [STUCK] and DONE in board_ids(first)


# --- the Hidden list ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("level", LEVELS)
def test_the_hidden_list_names_its_runs_exactly_as_the_board_would(store, level):
    store.append(everything())
    shown = api.live(view_of(store), level, NOW)
    board_row = next(r for g in shown["groups"] for r in g["runs"] if r["run_id"] == DONE)
    live = api.live(view_of(store, [(DONE, HID)]), level, NOW)
    assert live["hidden_total"] == 1
    (item,) = live["hidden"]
    assert item["hidden_at"] == HID
    assert {k: v for k, v in item.items() if k not in ("hidden_at", "children", "seconds_in_status")} == \
        {k: v for k, v in board_row.items() if k not in ("children", "seconds_in_status")}
    if level == "off":
        assert item["project"] == da.DEMO_LABELS[VEGA]
    else:
        assert item["project"] is None and item["project_masked"] is True
    if level == "full":
        assert item["model"] is None


def test_the_hidden_list_is_newest_hide_first_and_bounded_with_an_exact_total(store, monkeypatch):
    store.append(everything())
    marks = [(DONE, at(50)), (STUCK, at(40)), (ASKS, at(45))]
    live = api.live(view_of(store, marks), "off", NOW)
    assert [h["run_id"] for h in live["hidden"]] == [STUCK, ASKS, DONE] and live["hidden_total"] == 3
    monkeypatch.setattr(hidden_runs, "MAX_LISTED", 2)
    live = api.live(view_of(store, marks), "off", NOW)
    assert [h["run_id"] for h in live["hidden"]] == [STUCK, ASKS] and live["hidden_total"] == 3


def test_a_run_under_a_hidden_root_is_not_listed_on_its_own(store):
    store.append(everything())
    live = api.live(view_of(store, [(STUCK, HID), (KID, HID)]), "off", NOW)
    assert {h["run_id"] for h in live["hidden"]} == {STUCK, KID}  # both marked: both listed (each can be shown again)
    live = api.live(view_of(store, [(STUCK, HID)]), "off", NOW)
    assert [h["run_id"] for h in live["hidden"]] == [STUCK]


def test_a_hidden_pipeline_step_is_never_derived_back_into_the_tree(tmp_path):
    """b6b_tree derives the served pipelines' step runs the relevant snapshot left out; a hidden step stays out, and the
    pipeline's other steps stay in."""
    import dataclasses

    import test_agents_b6b as b6b
    path = b6b.store_with(tmp_path, da.all_demo_events(b6b.NOW))
    marks = ((b6b.S4, to_ts(b6b.NOW)),)
    view = api.AgentsView(path, clock=lambda: b6b.NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: dataclasses.replace(da.demo_settings(), hidden_runs=marks))
    live = api.live(view, "off", b6b.NOW)
    served = {n["run_id"] for n in live["tree"]["nodes"]}
    assert b6b.S4 not in served and {b6b.S1, b6b.S2, b6b.S3} <= served
    assert [h["run_id"] for h in live["hidden"]] == [b6b.S4]

# --- the marks: stored like the seen marks --------------------------------------------------------------------------------------
def test_the_marks_round_trip_through_their_own_file_and_never_touch_the_settings_file(tmp_path):
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.with_hidden_run(st.DEFAULTS, STUCK, HID), harden=lambda p: None, check=lambda p: None)
    assert "hidden_runs" not in path.read_text(encoding="utf-8") and STUCK not in path.read_text(encoding="utf-8")
    assert json.loads((tmp_path / st.HIDDEN_RUNS_FILE).read_text(encoding="utf-8")) == \
        {"version": 1, "runs": [[STUCK, HID]]}
    assert st.load(path, check=lambda p: None).hidden_runs == ((STUCK, HID),)
    st.save(path, st.without_hidden_run(st.load(path, check=lambda p: None), STUCK), harden=lambda p: None,
            check=lambda p: None)
    assert st.load(path, check=lambda p: None).hidden_runs == ()
    assert json.loads((tmp_path / st.HIDDEN_RUNS_FILE).read_text(encoding="utf-8"))["runs"] == []


def test_no_marks_file_is_written_until_the_first_hide(tmp_path):
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.with_titles(st.DEFAULTS, True), harden=lambda p: None, check=lambda p: None)
    assert not (tmp_path / st.HIDDEN_RUNS_FILE).exists()


def test_the_marks_are_bounded_one_per_run_oldest_dropped():
    s = st.DEFAULTS
    for n in range(st.MAX_HIDDEN_RUNS + 5):
        s = st.with_hidden_run(s, da.run_id("claude-code", 0x1000 + n), at(1000 - n))
    assert len(s.hidden_runs) == st.MAX_HIDDEN_RUNS
    assert s.hidden_runs[0][0] == da.run_id("claude-code", 0x1000 + 5)  # the 5 oldest went
    again = st.with_hidden_run(s, da.run_id("claude-code", 0x1000 + 5), HID)  # hiding again moves it to the newest
    assert len(again.hidden_runs) == st.MAX_HIDDEN_RUNS and again.hidden_runs[-1] == (da.run_id("claude-code", 0x1005), HID)
    assert sum(1 for m in again.hidden_runs if m[0] == da.run_id("claude-code", 0x1005)) == 1


def test_the_full_bound_fits_the_file_limit(tmp_path):
    s = st.DEFAULTS
    for n in range(st.MAX_HIDDEN_RUNS):
        s = st.with_hidden_run(s, da.run_id("claude-code", 0x2000 + n), HID)
    assert len(st.hidden_runs_bytes(s.hidden_runs)) <= st.HIDDEN_RUNS_MAX_BYTES
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, s, harden=lambda p: None, check=lambda p: None)
    assert len(st.load(path, check=lambda p: None).hidden_runs) == st.MAX_HIDDEN_RUNS


@pytest.mark.parametrize("bad", ["not-a-run", 7, None])
def test_a_mark_needs_a_run_id_and_a_real_time(bad):
    with pytest.raises(st.ShapeError):
        st.with_hidden_run(st.DEFAULTS, bad, HID)
    with pytest.raises(st.ShapeError):
        st.without_hidden_run(st.DEFAULTS, bad)
    for when in ("2026-13-45T99:99:99.000Z", "yesterday", None):
        with pytest.raises(st.ShapeError):
            st.with_hidden_run(st.DEFAULTS, STUCK, when)


def test_a_bad_entry_in_the_file_is_dropped_on_its_own(tmp_path):
    raw = {"version": 1, "runs": [[STUCK, HID], ["nope", HID], [DONE, "2026-13-45T99:99:99.000Z"], [ASKS], "x",
                                  [DONE, at(30)], [STUCK, at(20)]]}
    (tmp_path / st.HIDDEN_RUNS_FILE).write_text(json.dumps(raw), encoding="utf-8")
    assert st.load_hidden_runs(tmp_path / st.HIDDEN_RUNS_FILE, check=lambda p: None) == ((DONE, at(30)), (STUCK, at(20)))


def test_a_planted_file_with_too_many_marks_keeps_the_newest(tmp_path):
    runs = [[da.run_id("claude-code", 0x3000 + n), HID] for n in range(st.MAX_HIDDEN_RUNS + 50)]
    (tmp_path / st.HIDDEN_RUNS_FILE).write_text(json.dumps({"version": 1, "runs": runs}), encoding="utf-8")
    loaded = st.load_hidden_runs(tmp_path / st.HIDDEN_RUNS_FILE, check=lambda p: None)
    assert len(loaded) == st.MAX_HIDDEN_RUNS and loaded[0][0] == runs[50][0] and loaded[-1][0] == runs[-1][0]


@pytest.mark.parametrize("content", [b"{not json", b'{"version": 2, "runs": []}', b'{"version": true, "runs": []}',
                                     b'[1, 2]', b'{"version": 1, "runs": {"a": 1}}', b'{"version": 1, "runs": NaN}'])
def test_a_broken_marks_file_means_no_marks_and_keeps_the_settings(tmp_path, content):
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.with_titles(st.DEFAULTS, True), harden=lambda p: None, check=lambda p: None)
    (tmp_path / st.HIDDEN_RUNS_FILE).write_bytes(content)
    loaded = st.load(path, check=lambda p: None)
    assert loaded.hidden_runs == () and loaded.titles is True and loaded.status == "file"


def test_an_oversized_or_untrusted_marks_file_is_ignored(tmp_path):
    target = tmp_path / st.HIDDEN_RUNS_FILE
    valid = json.dumps({"version": 1, "runs": [[STUCK, HID]]}).encode()
    target.write_bytes(valid + b" " * (st.HIDDEN_RUNS_MAX_BYTES + 1 - len(valid)))  # valid JSON, one byte too big
    assert st.load_hidden_runs(target, check=lambda p: None) == ()
    target.write_text(json.dumps({"version": 1, "runs": [[STUCK, HID]]}), encoding="utf-8")

    def refuse(_path):
        raise st.winsec.NotPrivate("planted")

    assert st.load_hidden_runs(target, check=refuse) == ()
    assert st.load_hidden_runs(target, check=lambda p: None) == ((STUCK, HID),)
    assert st.load_hidden_runs(tmp_path / "missing.json", check=lambda p: None) == ()


def test_every_settings_change_keeps_the_marks():
    s = settings([(STUCK, HID)])
    for change in ({"titles": False}, {"project_hash": a3b.HASH_A, "label": "Orion"}, {"side_sessions": True},
                   {"project_hash": a3b.HASH_A, "hidden": True}, {"run_id": DONE, "turn_ended_at": at(120)}):
        assert st.apply_change(s, change, NOW).hidden_runs == ((STUCK, HID),)
    assert st.is_hide_change({"run_id": STUCK, "hidden": True}) and not st.is_hide_change({"run_id": STUCK})
    assert not st.is_hide_change({"run_id": STUCK, "hidden": True, "x": 1}) and not st.is_hide_change([STUCK])
    with pytest.raises(st.ShapeError):  # the hide shape never goes through apply_change: the collector handles it
        st.apply_change(s, {"run_id": STUCK, "hidden": True}, NOW)


# --- the collector: the hide command, the restart, the wipe -------------------------------------------------------------------
def live_collector(tmp_path, events=None):
    """A collector whose tracker holds `events` (by default everything(), at the real clock: the command marks at it)."""
    real = datetime.now(timezone.utc)
    c, path = a3b.a_collector(tmp_path)
    c.tracker.feed(everything(real) if events is None else events)
    return c, path, real


def test_the_collector_hides_a_live_run_and_the_mark_survives_a_restart(tmp_path, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    c, path, real = live_collector(tmp_path)
    with c.store:
        status, body = c._settings_command({"run_id": STUCK, "hidden": True})
        assert status == 200 and body["ok"] is True and body["hidden_runs"] == 1
        ((run, marked),) = c.settings.hidden_runs
        assert run == STUCK and to_ts(real - timedelta(seconds=1)) <= marked <= to_ts(datetime.now(timezone.utc))
        assert st.load(path).hidden_runs == c.settings.hidden_runs
    restarted, _ = a3b.a_collector(tmp_path)  # a new collector reads its settings (and the marks) at start
    with restarted.store:
        assert restarted.settings.hidden_runs == ((STUCK, marked),)
    assert STUCK not in caplog.text  # only counts are logged


def test_the_mark_is_at_the_newest_activity_when_a_source_clock_ran_ahead(tmp_path):
    real = datetime.now(timezone.utc)
    ahead = to_ts(real + timedelta(minutes=5))
    c, _path, _ = live_collector(tmp_path, everything(real) + [da.usage(KID, ahead, 9, parent=STUCK)])
    with c.store:
        assert c._settings_command({"run_id": STUCK, "hidden": True})[0] == 200
        assert c.settings.hidden_runs == ((STUCK, ahead),)  # so the hide takes at once
    assert STUCK in hidden_of(everything(real) + [da.usage(KID, ahead, 9, parent=STUCK)], ((STUCK, ahead),), real)


def test_the_mark_covers_a_child_that_ran_ahead_and_has_since_ended(tmp_path):
    """The mark is at or after the newest activity of the whole family, a child no longer in the live rows included
    (else the hide would undo itself at once, review R1)."""
    real = datetime.now(timezone.utc)
    ahead = to_ts(real + timedelta(minutes=5))
    late = [da.started(LATE_KID, at(50, real), project=VEGA, parent=STUCK, link="subagent"),
            da.status(LATE_KID, at(40, real), "working"), da.ended(LATE_KID, ahead, "success", parent=STUCK)]
    c, _path, _ = live_collector(tmp_path, everything(real) + late)
    with c.store:
        assert c._settings_command({"run_id": STUCK, "hidden": True})[0] == 200
        assert c.settings.hidden_runs == ((STUCK, ahead),)


def test_show_again_removes_the_mark(tmp_path):
    c, path, _ = live_collector(tmp_path)
    with c.store:
        assert c._settings_command({"run_id": STUCK, "hidden": True})[0] == 200
        assert c._settings_command({"run_id": DONE, "hidden": True})[0] == 200
        status, body = c._settings_command({"run_id": STUCK, "hidden": False})
        assert status == 200 and body["hidden_runs"] == 1
        assert [m[0] for m in st.load(path).hidden_runs] == [DONE]


@pytest.mark.parametrize("body", [{"run_id": NOBODY, "hidden": True}, {"run_id": NOBODY, "hidden": False},
                                  {"run_id": DONE, "hidden": False}])
def test_an_unknown_run_is_refused_with_a_fixed_word(tmp_path, body):
    """A run the board cannot show (not in the live snapshot), or a Show again for a run with no mark."""
    c, path, _ = live_collector(tmp_path)
    with c.store:
        assert c._settings_command(body) == (400, {"error": "unknown run"})
    assert not (tmp_path / st.HIDDEN_RUNS_FILE).exists() and not path.exists()


def test_a_run_the_board_holds_but_the_live_snapshot_does_not_can_be_hidden(tmp_path):
    """Fix round L2: Run details offer the button for every run that has not ended, so the collector takes any run its
    tracker holds that has not ended (here a transcript-only run quiet for an hour: in no live snapshot)."""
    real = datetime.now(timezone.utc)
    quiet = [da.started(NOBODY, at(3600, real), project=VEGA), da.usage(NOBODY, at(3500, real), 1)]
    c, _path, _ = live_collector(tmp_path, everything(real) + quiet)
    assert NOBODY not in c.tracker.snapshot(real, relevant_only=True)
    with c.store:
        assert c._settings_command({"run_id": NOBODY, "hidden": True})[0] == 200
        assert [m[0] for m in c.settings.hidden_runs] == [NOBODY]


def test_an_ended_run_long_gone_is_not_on_the_board_so_it_cannot_be_hidden(tmp_path):
    real = datetime.now(timezone.utc)
    gone = [da.started(NOBODY, at(90000, real)), da.ended(NOBODY, at(89000, real), "success")]
    c, _path, _ = live_collector(tmp_path, everything(real) + gone)
    with c.store:
        assert c._settings_command({"run_id": NOBODY, "hidden": True}) == (400, {"error": "unknown run"})
    just_ended = [da.status(STUCK, at(5, real), "ended")]  # an end the button would not offer either (status ended)
    c2, _path, _ = live_collector(tmp_path / "2", everything(real) + just_ended)
    with c2.store:
        assert c2._settings_command({"run_id": STUCK, "hidden": True}) == (400, {"error": "unknown run"})


@pytest.mark.parametrize("body", [{"run_id": "nope", "hidden": True}, {"run_id": STUCK, "hidden": 1},
                                  {"run_id": STUCK, "hidden": "yes"}, {"run_id": STUCK, "hidden": None},
                                  {"run_id": 7, "hidden": True}])
def test_a_malformed_hide_is_refused(tmp_path, body):
    c, _path, _ = live_collector(tmp_path)
    with c.store:
        assert c._settings_command(body) == (400, {"error": "invalid request"})
        assert c.settings.hidden_runs == ()


def test_a_failed_save_leaves_the_marks_as_they_were(tmp_path, monkeypatch):
    c, _path, _ = live_collector(tmp_path)

    def broken(*_a, **_k):
        raise OSError("disk full")

    with c.store:
        monkeypatch.setattr(st, "save", broken)
        assert c._settings_command({"run_id": STUCK, "hidden": True}) == (500, {"error": "settings not saved"})
        assert c.settings.hidden_runs == ()


def test_a_collector_without_a_settings_file_answers_503(tmp_path):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    c = collector.Collector(store, {}, settings_path=None, settings=st.DEFAULTS)
    c.tracker.feed(everything(datetime.now(timezone.utc)))
    with c.store:
        assert c._settings_command({"run_id": STUCK, "hidden": True}) == (503, {"error": "no settings file"})


@pytest.mark.parametrize("include_salt", [False, True])
def test_the_wipe_clears_the_marks(tmp_path, include_salt):
    c, path, _ = live_collector(tmp_path)
    with c.store:
        assert c._settings_command({"run_id": STUCK, "hidden": True})[0] == 200
        assert c._settings_command({"titles": True})[0] == 200
        assert c._command(collector.Command("wipe", {"include_salt": include_salt}))[0] == 200
        assert c.settings.hidden_runs == ()
        loaded = st.load(path)
        assert loaded.hidden_runs == () and loaded.titles is True  # the rest of the settings stays
        assert json.loads((tmp_path / st.HIDDEN_RUNS_FILE).read_text(encoding="utf-8"))["runs"] == []


def test_a_wipe_with_no_marks_writes_no_marks_file(tmp_path):
    c, _path, _ = live_collector(tmp_path)
    with c.store:
        assert c._command(collector.Command("wipe", {"include_salt": False}))[0] == 200
    assert not (tmp_path / st.HIDDEN_RUNS_FILE).exists()


def test_the_collector_hide_reaches_the_answers_through_the_file(tmp_path):
    """End to end inside the backend: the collector writes the mark, the view reads the file next to the store."""
    real = datetime.now(timezone.utc)
    c, path, _ = live_collector(tmp_path)
    with c.store:
        c.store.append(everything(real))
        assert c._settings_command({"run_id": STUCK, "hidden": True})[0] == 200
        view = api.AgentsView(c.store.path, clock=lambda: real, local_tz=timezone.utc,
                              **api.a3b_settings(path=path))
        live, body = api.live(view, "off", real), api.attention(view, "off", real)
    assert not {STUCK, KID, GRAND} & board_ids(live) and [h["run_id"] for h in live["hidden"]] == [STUCK]
    assert body["stuck"] == [] and body["count"] == 1  # ASKS still counts


# --- server.py: the signed window request -----------------------------------------------------------------------------------
def test_the_server_route_forwards_only_the_hide_shape(tmp_path):
    (tmp_path / "agents").mkdir()
    fake = a3b.FakeCollector()
    app, _ = a3b.app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        for hide in (True, False):
            response = a3b.signed(client, "POST", "/api/agents/settings", {"run_id": STUCK, "hidden": hide})
            assert response.status_code == 200 and response.verified
        for bad in ({"run_id": STUCK, "hidden": 1}, {"run_id": STUCK, "hidden": "yes"}, {"run_id": 7, "hidden": True},
                    {"run_id": STUCK, "hidden": True, "titles": True}, {"run_id": STUCK}):
            response = a3b.signed(client, "POST", "/api/agents/settings", bad)
            assert response.status_code == 400 and response.verified
        unsigned = client.post("/api/agents/settings", json={"run_id": STUCK, "hidden": True})
        assert unsigned.status_code == 401
        forged = a3b.signed(client, "POST", "/api/agents/settings", {"run_id": STUCK, "hidden": True}, key=b"x" * 32)
        assert forged.status_code == 401
    assert fake.changes == [{"run_id": STUCK, "hidden": True}, {"run_id": STUCK, "hidden": False}]


@pytest.mark.parametrize("word", ["unknown run", "invalid request"])
def test_the_server_passes_the_collectors_refusal_on_as_a_fixed_word(tmp_path, word):
    (tmp_path / "agents").mkdir()
    fake = a3b.FakeCollector(api.CollectorAnswer("error", {"error": word}, 400))
    app, _ = a3b.app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        response = a3b.signed(client, "POST", "/api/agents/settings", {"run_id": NOBODY, "hidden": True})
    assert response.status_code == 400 and response.verified
    assert response.json()["detail"]["error"] == word


# --- fix round: meaningful activity, through the REAL registry adapter (M1) ------------------------------------------------
class RegistryCase:
    """The real ClaudeRegistryAdapter over fake session files (one busy session, pid 31), a store, a hide made at the
    adapter's clock after the first poll (as the collector marks it: its clock, the activity being older)."""

    def __init__(self, tmp_path):
        import agents_a2_fixtures as a2
        import agents_fixtures as fx
        import test_agents_registry as treg
        from core.agents import schema
        from core.agents.adapters import claude_registry as reg
        from core.agents.ingest import ingest_once
        self.a2, self.ingest_once, self.dir = a2, ingest_once, tmp_path / "claude"
        self.session = fx.SESSION
        self.run = schema.make_run_id("claude-code", fx.SESSION)
        self.clock = treg.Clock()
        self.live = a2.FakeLiveness({31: str(a2.FT0 + 31)})
        self.adapter = reg.ClaudeRegistryAdapter(self.dir, Salt.fixed(), clock=self.clock, liveness=self.live)
        self.store = Store(tmp_path / "events.sqlite3", Salt.fixed())
        self.file = self.write(status="busy", status_at=a2.T0_MS + 1000)
        assert self.poll() == 2  # run.started + run.status working
        self.mark = to_ts(self.clock())

    def write(self, **kw):
        return self.a2.write_registry(self.dir, 31, self.session, **kw)

    def later(self, minutes):
        self.clock.moment = self.clock.moment + timedelta(minutes=minutes)

    def ms(self):
        return int(self.clock.moment.timestamp() * 1000)

    def poll(self):
        return self.ingest_once(self.adapter, self.store).inserted

    def events(self):
        return [e for _s, e in self.store.events(limit=100000)]

    def hidden(self, extra=()):
        """Hidden by the rule over a FRESH tracker fed the whole store (a restart derives the same)."""
        return self.run in hidden_of(self.events() + list(extra), [(self.run, self.mark)], self.clock())

    def close(self):
        self.store.close()


@pytest.fixture
def reg_case(tmp_path):
    case = RegistryCase(tmp_path)
    yield case
    case.close()


def test_registry_the_same_busy_file_polled_again_and_again_stays_hidden(reg_case):
    for _ in range(4):
        reg_case.later(1)
        assert reg_case.poll() == 0
        assert reg_case.hidden()


def test_registry_a_fresh_status_time_with_the_same_status_stays_hidden(reg_case):
    """The Claude app rewrites a busy session's file with a fresh statusUpdatedAt while nothing changes (review R2)."""
    for _ in range(3):
        reg_case.later(2)
        reg_case.write(status="busy", status_at=reg_case.ms(), updated=reg_case.ms())
        assert reg_case.poll() == 1  # a new observation is stored, newer than the hide...
        assert reg_case.hidden()  # ...and it is not news


def test_registry_busy_to_waiting_brings_the_run_back(reg_case):
    reg_case.later(2)
    reg_case.write(status="waiting", waiting="permission prompt", status_at=reg_case.ms(), updated=reg_case.ms())
    assert reg_case.poll() == 1
    assert not reg_case.hidden()


@pytest.mark.parametrize("status, back", [("busy", False), ("idle", True)])
def test_registry_a_reopening_brings_the_run_back_only_with_another_status(reg_case, status, back):
    """The file goes missing for two polls (the process alive): an end; then it is back: "reopened" at the adapter's
    clock. The same status as before the end is no news; another status is."""
    reg_case.file.unlink()
    for _ in range(2):
        reg_case.later(1)
        reg_case.poll()
    assert [e["type"] for e in reg_case.events()].count("run.ended") == 1
    reg_case.later(1)
    reg_case.write(status=status, status_at=reg_case.a2.T0_MS + 1000 if status == "busy" else reg_case.ms())
    reg_case.poll()
    reasons = [e["data"].get("reason") for e in reg_case.events() if e["type"] == "run.status"]
    assert "reopened" in reasons
    assert reg_case.hidden() is not back


def test_registry_hook_and_transcript_activity_after_the_mark_bring_the_run_back(reg_case):
    reg_case.later(2)
    ts = to_ts(reg_case.clock())
    hook = da._event("run.status", kind="claude-code", key=f"{reg_case.run}:hook:{ts}", ts=ts, run=reg_case.run,
                     data={"status": "working"}, source="claude.hook")  # the same status, from a hook: activity
    usage = da.usage(reg_case.run, ts, 1)
    older = da.usage(reg_case.run, at(60, reg_case.clock.moment - timedelta(minutes=5)), 2)  # before the mark
    assert reg_case.hidden([older])
    assert not reg_case.hidden([hook])
    assert not reg_case.hidden([usage])


@pytest.mark.parametrize("stamped, back", [(False, False), (True, True)])
def test_registry_a_run_info_counts_only_when_the_source_stamped_it(reg_case, stamped, back):
    reg_case.later(2)
    assert reg_case.hidden([stamped_info(reg_case.run, to_ts(reg_case.clock()), stamped=stamped)]) is not back


def test_an_end_from_another_source_that_a_later_observation_undid_is_no_news():
    """A transcript's run.ended after the hide, then the registry still saying working: the end was undone, the status in
    force before it is unchanged; while the end is in force it is a real outcome (it counts)."""
    end = da.ended(STUCK, at(50), "unknown")
    assert hidden_of(stuck_run() + [end], [(STUCK, at(55))], NOW) == frozenset()  # (ended: off the live rows anyway)
    tracker = pj.StatusTracker().feed(stuck_run() + [end])
    assert tracker._meaningful_activity()[STUCK] == at(50)  # the end in force counts
    events = stuck_run() + [end, da.status(STUCK, at(40), "working")]
    assert STUCK in hidden_of(events, [(STUCK, at(55))])


def test_meaningful_activity_survives_a_trimmed_history():
    """More registry observations than the tracker keeps: the repeats stay no news, a change still is."""
    repeats = [da.status(STUCK, at(1700 - i), "working") for i in range(pj.MAX_OBSERVATIONS + 10)]
    events = stuck_run() + repeats
    assert STUCK in hidden_of(events, [(STUCK, at(1695))])  # (the oldest kept repeat is newer than this mark)
    assert STUCK not in hidden_of(events + [da.status(STUCK, at(1000), "idle")], [(STUCK, at(1695))])


def test_the_board_and_the_badge_ignore_a_registry_repeat_after_the_hide(store):
    """M1 through the answers: the registry saying working again (a fresh time, the same status) after the hide."""
    store.append(everything() + [da.status(STUCK, at(30), "working"), da.status(ASKS, at(20), "waiting_approval",
                                                                                 "permission prompt")])
    marks = [(STUCK, HID), (ASKS, HID)]
    live, body = api.live(view_of(store, marks), "off", NOW), api.attention(view_of(store, marks), "off", NOW)
    assert not {STUCK, ASKS} & board_ids(live) and live["hidden_total"] == 2
    assert not {STUCK, ASKS} & attention_ids(body)


def test_the_collector_mark_ignores_a_registry_repeat_stamped_ahead(tmp_path):
    real = datetime.now(timezone.utc)
    ahead = to_ts(real + timedelta(minutes=5))
    c, _path, _ = live_collector(tmp_path, everything(real) + [da.status(STUCK, ahead, "working")])
    with c.store:
        assert c._settings_command({"run_id": STUCK, "hidden": True})[0] == 200
    ((_run, marked),) = c.settings.hidden_runs
    assert marked < ahead  # at the collector's clock: the repeat is no activity


# --- fix round: the bound keeps the runs still hidden (M2), the health count (4), the ingest token (L5) --------------------
def test_a_new_hide_drops_marks_no_longer_worth_keeping_so_the_bound_keeps_a_long_stuck_run(tmp_path, monkeypatch):
    real = datetime.now(timezone.utc)
    monkeypatch.setattr(st, "MAX_HIDDEN_RUNS", 3)
    gone = da.run_id("claude-code", 0x6A)  # a mark for a run the tracker no longer holds (pruned or wiped)
    back = DONE  # a mark its run outlived (newer activity)
    c, _path, _ = live_collector(tmp_path)
    c.settings = settings([(STUCK, to_ts(real)), (gone, at(30, real)), (back, at(3000, real))])
    with c.store:
        assert c._settings_command({"run_id": ASKS, "hidden": True})[0] == 200
        assert [m[0] for m in c.settings.hidden_runs] == [STUCK, ASKS]  # STUCK kept: still hidden, long stuck
        assert c._settings_command({"run_id": OTHER, "hidden": True})[0] == 200
        assert [m[0] for m in c.settings.hidden_runs] == [STUCK, ASKS, OTHER]


def test_an_ended_hidden_run_keeps_its_mark_when_another_run_is_hidden(tmp_path):
    """A registry end (a missed file, a dead process) is no news: the run may reopen with the same status."""
    real = datetime.now(timezone.utc)
    c, _path, _ = live_collector(tmp_path, everything(real) + [da.status(STUCK, at(10, real), "ended")])
    c.settings = settings([(STUCK, at(20, real))])
    with c.store:
        assert c._settings_command({"run_id": ASKS, "hidden": True})[0] == 200
    assert [m[0] for m in c.settings.hidden_runs] == [STUCK, ASKS]


def test_the_collector_health_attention_count_leaves_hidden_runs_out(tmp_path):
    real = datetime.now(timezone.utc)
    c, _path, _ = live_collector(tmp_path)
    with c.store:
        c._refresh_snapshot()
        before = c.health()["attention"]
        assert c._settings_command({"run_id": ASKS, "hidden": True})[0] == 200
        assert c._dirty  # the snapshot follows at its next refresh
        c._refresh_snapshot()
        assert c.health()["attention"] == before - 1
        assert c._settings_command({"run_id": ASKS, "hidden": False})[0] == 200
        c._refresh_snapshot()
        assert c.health()["attention"] == before
    assert real  # (the tracker holds everything() at the real clock)


@pytest.mark.parametrize("auth", ["ingest", "bearer"])
def test_the_ingest_token_is_refused_on_the_hide_route(tmp_path, auth):
    """Fix round L5: the collector's /settings route takes the APP principal only; the hook ingest token (signed, or as a
    bare bearer value) never hides a run."""
    import agents_a5_fixtures as a5
    h = a5.Harness(tmp_path)
    try:
        body = {"run_id": a5.RUN, "hidden": True}
        header = None if auth == "ingest" else "Bearer " + a5.INGEST_KEY.hex()
        status, _hdrs, answer, _a = a5.post_ingest(h.port, body, key=a5.INGEST_KEY, path="/settings", auth=header)
        assert status == 401 and json.loads(answer) == {"error": "unauthorized"}
        h.pump()
        assert h.collector.settings.hidden_runs == ()
    finally:
        h.close()


# --- the demo stand-in (the e2e's collector) --------------------------------------------------------------------------------
def test_the_demo_collector_hides_and_shows_by_the_same_rules(tmp_path):
    real = datetime.now(timezone.utc)
    path = a3b.make_store(tmp_path / "demo.sqlite3", everything(real))
    demo = da.DemoCollector(path, now=lambda: real)
    answer = demo.settings({"run_id": STUCK, "hidden": True})
    assert answer.state == "ok" and answer.body["hidden_runs"] == 1
    assert demo.load_settings().hidden_runs[0][0] == STUCK
    assert demo.settings({"run_id": NOBODY, "hidden": True}).body == {"error": "unknown run"}
    assert demo.settings({"run_id": "nope", "hidden": True}).body == {"error": "invalid request"}
    assert demo.settings({"titles": True}).state == "ok" and demo.load_settings().hidden_runs[0][0] == STUCK
    assert demo.settings({"run_id": STUCK, "hidden": False}).state == "ok"
    assert demo.load_settings().hidden_runs == ()
    assert demo.settings({"run_id": STUCK, "hidden": False}).body == {"error": "unknown run"}
    assert demo.settings({"run_id": DONE, "hidden": True}).state == "ok"
    da.b4_reset(demo)  # the e2e's clean-up clears the marks
    assert demo.load_settings().hidden_runs == ()
