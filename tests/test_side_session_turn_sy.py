"""Stage 5.2 SY: a session another session started is not "Your turn" by itself (docs/briefs/s5-2-side-session-turn.md).

Synthetic events and desktop-index files only (tools/demo_agents.py shapes, tests/agents_a2_fixtures.py); no real
store, transcript, token, settings or Claude data is opened. Covers:
  * the child-session rule (planner, SY fix round): an unlabelled side session is not Your turn only while its starter
    is listening (CS's parent_live at its turn end, wakeParent on); a starter that ended, went stale or was not woken
    leaves it listed, as before SY (nobody else relays its result). Its own labels apply as today; a top-level
    session, an unknown starter, a fork and the Settings switch: as today; its row keeps its status, background work,
    estimate and family summary; order-free and refold-safe, also when the starter goes stale after a first fold;
  * the `done` label: accepted by the tool and the route (unknown labels still refused, test_turn_label.py); a done
    session is in no running list, no Your turn, raises no alert, is served in `finished` with the pill "done", keeps
    its background work and helpers; a later prompt clears it; refold and out-of-order the same; a top-level `done` is
    honoured; the editor panel's list leaves it out; a done ancestor of a working child stays on the board, uncounted;
  * detached sessions: the desktop index's lineageDetached (a strict flag) drops the side-session parent, on the next
    read after a first fold too; without the flag, as today.
"""

import io
import json
import time
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone

import agents_a2_fixtures as a2
import agents_a5_fixtures as a5
import pytest
import wi_n_fixtures as wn

from core.agents import alerts, api, collector, family, hook_ingest, schema, your_turn
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.adapters import claude_desktop_index as di
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import agents_status as tool
from tools import demo_agents as da
from tools import turn_label

T = datetime(2026, 11, 28, 18, 0, tzinfo=timezone.utc)
PARENT = da.run_id("claude-code", 0x5100)
SIDE = da.run_id("claude-code", 0x5101)
HELPER = da.run_id("claude-code", 0x5101, "agent-sy")  # a subagent of SIDE
LONE = da.run_id("claude-code", 0x5102)
TESTS_ITEM = "h:7777777777777777"
END = 60  # s before T: the side session's turn end
LABEL_AT = 70  # its label: its turn's last action, before that end


def ago(seconds: float) -> str:
    return to_ts(T - timedelta(seconds=seconds))


def label(value, seconds=LABEL_AT, run=SIDE):
    """A turn.labeled as the hook ingest stores it (tools/turn_label.py's, a live claim)."""
    ts = ago(seconds)
    event = schema.build_event("turn.labeled", agent_kind="claude-code", native_key=f"{run}:hook:TurnLabel:{ts}", ts=ts,
                               observed_ts=ts, run_id=run, data={"label": value}, source_kind=hook_ingest.SOURCE_KIND,
                               adapter_version=hook_ingest.ADAPTER_VERSION, attribution="path", auth=hook_ingest.AUTH)
    event["source"]["claim"] = "live"
    schema.validate_event(event)
    return event


def own_call(seconds=LABEL_AT + 1, run=SIDE, **kw):
    """5.2 FX2: the session's own transcript call of tools/turn_label.py (the adapter's label_call mark), recorded just
    before its label: a "done" or "continuing" label applies only with it (D9 S-M1)."""
    event = da.tool_started(run, ago(seconds), "Bash", f"toolu_01SyLabel{run.replace('-', '')[:12]}{int(seconds * 1000):09d}", **kw)
    event["data"]["label_call"] = True
    schema.validate_event(event)
    return event


def finished_turn(run, end=END, **kw):
    """A session that worked after the user's prompt and ended its turn `end` s ago (the registry saw it go idle)."""
    return [da.started(run, ago(3600), project=wn.ATLAS, **kw), da.status(run, ago(900), "working"),
            da.prompted(run, ago(880)), da.usage(run, ago(end + 30), 1), da.turn_ended(run, ago(end)),
            da.status(run, ago(end - 2), "idle")]


def side(value=None, end=END):
    """SIDE, started by PARENT (the run tree's side_session edge), its turn ended; `value`: its own label."""
    return finished_turn(SIDE, end, parent=PARENT, link="side-session") + (
        [own_call(end + 11), label(value, end + 10)] if value else [])


def parent_working():
    return [da.started(PARENT, ago(4000), project=wn.ATLAS), da.status(PARENT, ago(30), "working")]


def parent_ended():
    return [da.started(PARENT, ago(4000), project=wn.ATLAS), da.status(PARENT, ago(900), "working"),
            da.ended(PARENT, ago(300), "success")]


def parent_stale():
    return [da.started(PARENT, ago(pj.STALE_IDLE_S + 9000), project=wn.ATLAS),
            da.status(PARENT, ago(pj.STALE_IDLE_S + 400), "working"), da.status(PARENT, ago(pj.STALE_IDLE_S + 300), "idle")]


STARTERS = {"working": parent_working, "ended": parent_ended, "stale": parent_stale}


def rows_of(events, now=T, **kw):
    return pj.StatusTracker(**kw).feed(events).snapshot(now)


def listed(events, side_sessions=False, now=T):
    return [t.run_id for t in your_turn.your_turn(rows_of(events, now), now, side_sessions=side_sessions)]


def bg(etype, item, seconds, run, parent=None, label_="tests"):
    return da._event(etype, kind="claude-code", key=f"{run}:{item}:{etype}", ts=ago(seconds), run=run,
                     data={"item": item, "label": label_}, source="claude.transcript", parent=parent,
                     link="subagent" if parent else None)


# --- Step 1: the link is the tree's side_session edge (field names only) ----------------------------------------------------
def test_the_link_reaches_your_turn_from_the_desktop_index_s_spawned_from(tmp_path):
    """spawnedFrom.sessionId -> run.info parent_desktop_id + parent_link "side-session" -> the tracker's family
    resolution -> RunStatus.link and parent_run_id, the two fields your_turn.quiet_side_session reads."""
    events = desktop_events(tmp_path)
    rows = rows_of(events + finished_turn(cli_run(2)), now=NOW)
    child = rows[cli_run(2)]
    assert (child.link, child.parent_run_id, child.wake_parent) == ("side-session", cli_run(1), True)
    assert (rows[cli_run(1)].link, rows[cli_run(1)].parent_run_id) == (None, None)


# --- the child-session rule ---------------------------------------------------------------------------------------------------
def unwoken_side():
    """SIDE linked the way the desktop index writes it, with spawnedFrom.wakeParent false, its starter working."""
    data = {"desktop_id": da.demo_desktop_id(0x52), "parent_desktop_id": da.demo_desktop_id(0x51),
            "parent_link": "side-session", "side_session": True, "wake_parent": False}
    return parent_working() + [da.info(PARENT, ago(4000), da.demo_desktop_id(0x51))] + finished_turn(SIDE) + [
        da._event("run.info", kind="claude-code", key=f"{SIDE}:i", ts=ago(3500), run=SIDE, data=data,
                  source="claude.desktop-index")]


def unwoken_side_idle_starter():
    """5.3 E2b item 1: the same unwoken side session, its starter idle now: listed, as CS fix round M1 says."""
    idle = [da.started(PARENT, ago(4000), project=wn.ATLAS), da.status(PARENT, ago(900), "working"),
            da.status(PARENT, ago(800), "idle")]
    return idle + [e for e in unwoken_side() if e["run_id"] != PARENT or e["type"] == "run.info"]


CASES = {"working": parent_working() + side(), "ended": parent_ended() + side(), "stale": parent_stale() + side(),
         "not woken": unwoken_side(), "not woken, starter idle": unwoken_side_idle_starter()}


# 5.3 E2b item 1 keeps CS fix round M1: a side session started without waking its starter is listed whether the starter
# works ("not woken") or is idle ("not woken, starter idle")
@pytest.mark.parametrize("case, shown", [("working", False), ("ended", True), ("stale", True), ("not woken", True),
                                         ("not woken, starter idle", True)])
def test_an_unlabelled_child_is_your_turn_only_when_its_starter_was_not_listening(case, shown):
    events = CASES[case] + finished_turn(LONE)
    rows = rows_of(events)
    assert (rows[SIDE].link, rows[SIDE].parent_run_id) == ("side-session", PARENT) and PARENT in rows
    assert (rows[SIDE].status, rows[SIDE].turn_label) == ("idle", None)
    assert rows[SIDE].wake_parent is (False if case.startswith("not woken") else None)
    expected = sorted([SIDE, LONE] if shown else [LONE])
    if case == "not woken, starter idle":
        expected = sorted(expected + [PARENT])  # (the idle starter's own finished turn is listed too)
    assert sorted(listed(events)) == expected
    assert sorted(listed(list(reversed(events)))) == expected  # order-free


def test_a_starter_that_goes_stale_after_the_first_fold_keeps_the_same_answer():
    """Live at the child's turn end, then stale: the child had reported to it, so it stays out (CS review R1), on a later
    read and after a refold. A starter already stale at that end never listened: listed, on every read."""
    events = [da.started(PARENT, ago(4000), project=wn.ATLAS), da.status(PARENT, ago(END + 100), "working"),
              da.status(PARENT, ago(END + 90), "idle")] + side()
    later = T + timedelta(seconds=pj.STALE_IDLE_S - END - 10)  # the starter is stale now, the child's end still recent
    tracker = pj.StatusTracker().feed(events)
    assert not tracker.snapshot(T)[PARENT].stale
    assert SIDE not in [t.run_id for t in your_turn.your_turn(tracker.snapshot(T), T)]
    assert tracker.snapshot(later)[PARENT].stale
    assert SIDE not in [t.run_id for t in your_turn.your_turn(tracker.snapshot(later), later)]
    for run in (PARENT, SIDE):
        tracker.drop(run)
    tracker.feed(list(reversed(events)))
    assert SIDE not in [t.run_id for t in your_turn.your_turn(tracker.snapshot(later), later)]
    tracker = pj.StatusTracker().feed(parent_stale() + side())
    assert [t.run_id for t in your_turn.your_turn(tracker.snapshot(T), T)] == [SIDE]
    tracker.drop(SIDE)
    tracker.feed(list(reversed(side())))
    assert [t.run_id for t in your_turn.your_turn(tracker.snapshot(T), T)] == [SIDE]


@pytest.mark.parametrize("starter, shown", [("working", False), ("ended", True), ("stale", True)])
def test_its_own_your_turn_label_lists_it_as_today(starter, shown):
    """The label applies as today: Your turn, except that CS still leaves it out while its starter was listening."""
    events = STARTERS[starter]() + side("your_turn")
    rows = rows_of(events)
    assert rows[SIDE].turn_label == "your_turn"
    assert (SIDE in listed(events)) is shown
    assert (SIDE in listed(list(reversed(events)))) is shown


@pytest.mark.parametrize("starter", sorted(STARTERS))
def test_its_own_needs_you_label_makes_it_wait_and_alert(starter):
    events = STARTERS[starter]() + side("needs_you")
    rows = rows_of(events)
    assert (rows[SIDE].status, rows[SIDE].waiting_for) == ("waiting_input", pj.LABEL_WAITING)
    assert [i["run_id"] for i in pj.needs_attention(rows, T) if i["run_id"] == SIDE] == [SIDE]
    assert [a.kind for a in alerts.open_alerts(rows, T) if a.run_id == SIDE] == ["input"]
    assert SIDE not in listed(events)


@pytest.mark.parametrize("starter, shown", [("working", False), ("ended", True), ("stale", True)])
def test_continuing_on_a_child_is_as_today(starter, shown):
    """With nothing open, "continuing" holds nothing back (TL): the child is judged like an unlabelled one."""
    events = STARTERS[starter]() + side("continuing")
    assert rows_of(events)[SIDE].turn_label == "continuing" and (SIDE in listed(events)) is shown


def test_a_top_level_session_is_as_today():
    assert listed(finished_turn(LONE)) == [LONE]
    assert listed(finished_turn(LONE) + [label("continuing", run=LONE)]) == [LONE]  # nothing open: listed


def test_a_child_whose_starter_is_unknown_is_as_today():
    """No row for the starter (never seen, pruned): nobody relays it, so it is listed."""
    events = side()
    rows = rows_of(events)
    assert rows[SIDE].parent_run_id == PARENT and PARENT not in rows
    assert listed(events) == [SIDE]


@pytest.mark.parametrize("link", ["fork", "resume", None])
def test_other_links_are_not_child_sessions(link):
    events = parent_working() + finished_turn(SIDE, parent=PARENT if link else None, link=link)
    assert listed(events) == [SIDE]


def test_the_settings_switch_shows_side_sessions_as_before():
    for events in CASES.values():
        assert SIDE in listed(events, side_sessions=True)


def test_a_child_session_keeps_its_row_background_estimate_and_family():
    """Only Your turn changes: its status, its open test run (the board's ring) and its helpers' summary stay."""
    events = parent_working() + side() + [bg("bg.started", TESTS_ITEM, 50, SIDE)]
    tracker = pj.StatusTracker().feed(events)
    rows = tracker.snapshot(T)
    assert (rows[SIDE].status, pj.background_of(rows[SIDE])) == ("idle", "tests")
    assert SIDE not in listed(events)
    helper = [da.started(HELPER, ago(200), parent=SIDE, link="subagent"), da.usage(HELPER, ago(5), 2, parent=SIDE)]
    tracker = pj.StatusTracker().feed(parent_working() + side() + helper)
    rows = tracker.snapshot(T)
    found = family.family_of(SIDE, rows, family.children_of(rows), tracker, T)
    assert found is not None and found["helpers"] == 1 and found["helpers_working"] == 1
    assert family.family_of(PARENT, rows, family.children_of(rows), tracker, T) is None  # a side session is no helper


@pytest.mark.parametrize("starter", sorted(STARTERS))
def test_the_rule_survives_a_refold_and_the_collector_s_lean_tracker(starter):
    for value in (None, "your_turn", "continuing"):
        events = STARTERS[starter]() + side(value)
        tracker = pj.StatusTracker().feed(events)
        before = [t.run_id for t in your_turn.your_turn(tracker.snapshot(T), T)]
        for run in (PARENT, SIDE):
            tracker.drop(run)
        tracker.feed(list(reversed(events)))
        assert [t.run_id for t in your_turn.your_turn(tracker.snapshot(T), T)] == before
        lean = pj.StatusTracker(turns=False).feed(events).snapshot(T, relevant_only=True)
        assert [t.run_id for t in your_turn.your_turn(lean, T)] == before


# --- one test per caller: the page and the editor panel's list -------------------------------------------------------------------
@pytest.fixture
def store_with(tmp_path):
    opened = []

    def make(events):
        s = Store(tmp_path / f"events{len(opened)}.sqlite3", Salt.fixed())
        opened.append(s)
        made = collector.Collector(s, {}, settings=wn.settings())
        made._store_batch(hook_ingest._Batch(events))
        return s, made

    yield make
    for s in opened:
        s.close()


def view_of(store):
    return api.AgentsView(store.path, clock=lambda: T, local_tz=timezone.utc, load_agents_settings=wn.settings,
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)


def route_rows(made, now=T):
    parts = sr.collector_counts(made, made.tracker.snapshot(now, relevant_only=True), now)
    rows = dict(sr.ranked_rows(parts, []))
    return {run: tool.clean_agent(row, row["ref"])["status"] for run, row in rows.items()}, sr.board_counts(parts, 0)


@pytest.mark.parametrize("starter, value, page_turn", [("working", None, False), ("ended", None, True),
                                                      ("working", "your_turn", False), ("ended", "continuing", True)])
def test_the_page_and_the_editor_panel_agree_on_a_child_session(store_with, starter, value, page_turn):
    store, made = store_with(STARTERS[starter]() + side(value) + finished_turn(LONE))
    attention = api.attention(view_of(store), "full", T)
    page = {t["run_id"] for t in attention["your_turn"]}
    toasts = {a["run_id"] for a in attention["alerts"] if a["kind"] == "finished"}
    assert page == toasts == ({SIDE, LONE} if page_turn else {LONE})
    statuses, counts = route_rows(made)
    assert statuses[SIDE] == ("your_turn" if page_turn else "idle") and statuses[LONE] == "your_turn"
    assert counts["your_turn"] == len(page)


# --- the `done` label --------------------------------------------------------------------------------------------------------------
def done_session(run=LONE, end=END, **kw):
    return finished_turn(run, end, **kw) + [own_call(end + 11, run), label("done", end + 10, run=run)]


def test_the_tool_sends_done_and_the_enums_agree(tmp_path):
    (tmp_path / "ingest-token").write_text(a5.INGEST_KEY.hex() + "\n", encoding="ascii")
    env = {"CLAUDE_CODE_SESSION_ID": a5.SESSION, "MC_INGEST_TOKEN_FILE": str(tmp_path / "ingest-token")}
    sent = []
    out = io.StringIO()
    with redirect_stdout(out):
        code = turn_label.main(["done"], env, send=lambda _key, _port, raw: sent.append(raw) or ("ok", 200))
    assert (code, out.getvalue()) == (0, "label sent\n")
    assert [json.loads(raw) for raw in sent] == [{"hook_event_name": "TurnLabel", "session_id": a5.SESSION,
                                                 "label": "done"}]
    assert set(turn_label.LABELS.values()) == schema.TURN_LABEL == set(pj.TURN_LABELS)
    assert "done" in schema.TURN_LABEL


@pytest.fixture
def h(tmp_path):
    harness = a5.Harness(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def test_the_command_and_the_route_record_done(h):
    env = {"CLAUDE_CODE_SESSION_ID": a5.SESSION, "MC_INGEST_TOKEN_FILE": str(h.secret_dir / "ingest-token")}
    out = io.StringIO()
    with redirect_stdout(out):
        code = turn_label.main(["done", "--port", str(h.port)], env)
    assert (code, out.getvalue()) == (0, "label sent\n")
    h.pump()
    found = [e for e in h.events() if e["type"] == "turn.labeled"]
    assert [(e["run_id"], e["data"], e["source"]["claim"]) for e in found] == [(a5.RUN, {"label": "done"}, "live")]


def test_a_done_session_is_in_no_running_or_your_turn_list_and_raises_nothing():
    for events in (done_session(), list(reversed(done_session()))):
        rows = rows_of(events)
        assert (rows[LONE].status, rows[LONE].turn_label) == ("idle", "done") and pj.done_row(rows[LONE])
        assert your_turn.your_turn(rows, T) == [] and alerts.open_alerts(rows, T) == []
        assert pj.needs_attention(rows, T) == []
        assert pj.live_board(rows) == [] and pj.board_counts(pj.live_board(rows), rows) == {
            "working": 0, "waiting": 0, "idle": 0}
        assert [r.run_id for r in pj.finished_runs(rows)] == [LONE] and pj.older_idle(rows) == []


def test_a_done_child_session_is_honoured_too():
    events = parent_working() + side("done")
    rows = rows_of(events)
    assert pj.done_row(rows[SIDE]) and [r.run_id for r in pj.finished_runs(rows)] == [SIDE]
    assert [n["run_id"] for g in pj.live_board(rows) for n in g["runs"]] == [PARENT]  # the starter stays on the board
    assert SIDE not in listed(events, side_sessions=True)  # whatever the switch says


def test_a_later_prompt_clears_done_and_it_shows_as_working_again():
    events = done_session() + [da.prompted(LONE, ago(20)), da.status(LONE, ago(19), "working"), da.usage(LONE, ago(10), 2)]
    rows = rows_of(events)
    assert (rows[LONE].status, rows[LONE].turn_label) == ("working", None) and not pj.done_row(rows[LONE])
    assert pj.finished_runs(rows) == [] and [n["run_id"] for g in pj.live_board(rows) for n in g["runs"]] == [LONE]
    again = events + [da.turn_ended(LONE, ago(5)), da.status(LONE, ago(4), "idle")]  # that turn ends with no label
    assert listed(again) == [LONE]


def test_a_done_label_that_lapsed_or_was_for_an_older_turn_is_not_done():
    old = T + timedelta(seconds=pj.STALE_IDLE_S - END + 1)  # past the stale window after the end
    # 5.3 E2b item 3: the label lapses on the staleness anchor (the idle observation 2 s after the end), not the end
    assert pj.done_row(rows_of(done_session(), old)[LONE])
    stale = T + timedelta(seconds=pj.STALE_IDLE_S - (END - 2) + 1)
    assert not pj.done_row(rows_of(done_session(), stale)[LONE]) and rows_of(done_session(), stale)[LONE].stale
    before = finished_turn(LONE) + [label("done", seconds=885, run=LONE)]  # before the turn's prompt (880)
    assert rows_of(before)[LONE].turn_label is None and listed(before) == [LONE]


def test_a_done_session_keeps_its_background_work_and_helpers():
    events = done_session() + [bg("bg.started", TESTS_ITEM, 50, LONE)]
    tracker = pj.StatusTracker().feed(events)
    rows = tracker.snapshot(T)
    assert pj.done_row(rows[LONE]) and pj.background_of(rows[LONE]) == "tests"
    assert family.open_work(rows[LONE], tracker, T) == ("tests", ago(50))
    helper = [da.started(da.run_id("claude-code", 0x5102, "agent-h"), ago(200), parent=LONE, link="subagent"),
              da.usage(da.run_id("claude-code", 0x5102, "agent-h"), ago(5), 2, parent=LONE)]
    tracker = pj.StatusTracker().feed(done_session() + helper)
    rows = tracker.snapshot(T)
    assert family.family_of(LONE, rows, family.children_of(rows), tracker, T)["helpers"] == 1


def test_a_done_ancestor_of_a_working_run_stays_on_the_board_uncounted():
    child = [da.started(SIDE, ago(500), project=wn.ATLAS, parent=LONE, link="side-session"),
             da.status(SIDE, ago(20), "working")]
    rows = rows_of(done_session() + child)
    board = pj.live_board(rows)
    assert [(n["run_id"], [c["run_id"] for c in n["children"]]) for g in board for n in g["runs"]] == [(LONE, [SIDE])]
    assert pj.board_counts(board, rows) == {"working": 1, "waiting": 0, "idle": 0}
    assert pj.finished_runs(rows) == []


def test_a_done_session_whose_helper_still_works_stays_on_the_board_uncounted_with_it():
    """Review finding 2: a working subagent is a shown run, so its done starter stays above it (uncounted), not in Finished."""
    helper = da.run_id("claude-code", 0x5102, "agent-h")
    events = done_session() + [da.started(helper, ago(200), parent=LONE, link="subagent"),
                               da.usage(helper, ago(5), 2, parent=LONE)]
    rows = rows_of(events)
    assert pj.done_row(rows[LONE]) and rows[helper].status == "working"
    board = pj.live_board(rows)
    assert [(n["run_id"], [c["run_id"] for c in n["children"]]) for g in board for n in g["runs"]] == [(LONE, [helper])]
    assert pj.board_counts(board, rows) == {"working": 1, "waiting": 0, "idle": 0}
    assert pj.finished_runs(rows) == [] and your_turn.your_turn(rows, T) == []


def test_a_session_seen_working_again_after_done_is_back_on_the_board():
    """Review finding 4: the label stays until a new turn, but a later "working" observation means it is not finished."""
    events = done_session() + [da.status(LONE, ago(20), "working")]
    for order in (events, list(reversed(events))):
        rows = rows_of(order)
        assert rows[LONE].status == "working" and not pj.done_row(rows[LONE])
        assert pj.finished_runs(rows) == [] and [n["run_id"] for g in pj.live_board(rows) for n in g["runs"]] == [LONE]


def test_the_newest_label_wins_so_done_then_your_turn_is_your_turn():
    events = finished_turn(LONE) + [label("done", 80, LONE), label("your_turn", LABEL_AT, LONE)]
    assert listed(events) == [LONE] and listed(list(reversed(events))) == [LONE]
    tie = finished_turn(LONE) + [own_call(LABEL_AT + 1, LONE), label("continuing", LABEL_AT, LONE), dict(label("done", LABEL_AT, LONE),
                                                                            event_id="y" * 26)]
    for order in (tie, list(reversed(tie))):
        tracker = pj.StatusTracker()
        for e in order:
            tracker._one(e, 1)
        assert tracker.snapshot(T)[LONE].turn_label == "continuing"  # the louder on a tie, order-free


def test_done_survives_a_refold_and_the_lean_tracker():
    events = done_session() + [bg("bg.started", TESTS_ITEM, 50, LONE)]
    tracker = pj.StatusTracker().feed(events)
    full = tracker.snapshot(T)[LONE]
    tracker.drop(LONE)
    tracker.feed(list(reversed(events)))
    assert tracker.snapshot(T)[LONE] == full
    lean = pj.StatusTracker(turns=False).feed(events).snapshot(T, relevant_only=True)
    assert pj.done_row(lean[LONE]) and [r.run_id for r in pj.finished_runs(lean)] == [LONE]


@pytest.mark.parametrize("level", api.PRIVACY_LEVELS)
def test_the_page_serves_a_done_session_in_finished_and_the_editor_panel_leaves_it_out(store_with, level):
    events = done_session() + [bg("bg.started", TESTS_ITEM, 50, LONE)] + finished_turn(SIDE)
    store, made = store_with(events)
    live = api.live(view_of(store), level, T)
    assert [r["run_id"] for r in live["finished"]] == [LONE] and live["finished_total"] == 1
    row = live["finished"][0]
    assert (row["pill"], row["status"], row["background"], row["children"]) == ("done", "idle", "tests", [])
    on_board = {n["run_id"] for g in live["groups"] for n in g["runs"]}
    assert on_board == {SIDE} and live["counts"]["idle"] == 1
    assert all(n["run_id"] != LONE for n in (live["tree"] or {}).get("nodes", []))
    attention = api.attention(view_of(store), level, T)
    assert {t["run_id"] for t in attention["your_turn"]} == {SIDE}
    assert not any(a["run_id"] == LONE for a in attention["alerts"])
    statuses, counts = route_rows(made)
    # 5.3 E2b item 8: the done session is served as "done" (the page's Finished fold), no longer left out
    assert statuses[LONE] == "done" and statuses[SIDE] == "your_turn"
    assert (counts["idle"], counts["your_turn"], counts["done"]) == (live["counts"]["idle"], 1, live["finished_total"])
    made.rebuild()  # the collector's restart path
    assert route_rows(made)[0][LONE] == "done"  # (5.3 E2b item 8) the same after a restart


def test_the_run_detail_says_done_for_the_run_and_for_a_done_child(store_with):
    store, _made = store_with(done_session() + parent_working() + side("done"))
    detail = api.run_detail(view_of(store), LONE, "off", T)
    assert detail is not None and detail["run"]["pill"] == "done"
    assert list(detail["run"])[:9] == list(api.run_detail(view_of(store), PARENT, "off", T)["run"])[:9]  # (its place)
    starter = api.run_detail(view_of(store), PARENT, "off", T)
    assert starter["run"]["pill"] == "working"
    assert [(c["run_id"], c["pill"]) for c in starter["children"]] == [(SIDE, "done")]


def test_the_finished_list_is_newest_turn_end_first():
    events = done_session(LONE, end=200) + parent_working() + side("done", end=END)
    assert [r.run_id for r in pj.finished_runs(rows_of(events))] == [SIDE, LONE]
    older_first = done_session(LONE, end=40) + parent_working() + side("done", end=END)
    assert [r.run_id for r in pj.finished_runs(rows_of(older_first))] == [LONE, SIDE]


# --- detached sessions (the desktop index's lineageDetached) ---------------------------------------------------------------------
NOW = datetime(2026, 11, 15, 12, 30, tzinfo=timezone.utc)  # the A2 fixtures' clock
CLIS = {1: "51515151-0000-4000-8000-000000000001", 2: "51515151-0000-4000-8000-000000000002"}


def cli_run(n):
    return schema.make_run_id("claude-code", CLIS[n])


def adapter(tmp_path):
    return di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", Salt.fixed(), clock=lambda: NOW,
                                        wall=lambda: time.time() + 10)


def desktop_events(tmp_path, ad=None, store=None, **child):
    """The starter (session 1) and its side session (session 2, spawnedFrom session 1) as the desktop app writes them,
    `child`: extra keys on session 2's file; their run.info events."""
    ad = ad or adapter(tmp_path)
    a2.write_desktop(tmp_path / "cdata", 1, CLIS[1])
    a2.write_desktop(tmp_path / "cdata", 2, CLIS[2], spawned_from=1, wake=True, **child)
    own = store is None
    s = store or Store(":memory:", Salt.fixed())
    try:
        ingest_once(ad, s)
        return [e for e in s.iter_events() if e["type"] == "run.info"]
    finally:
        if own:
            s.close()


def child_info(events):
    return [e for e in events if e["run_id"] == cli_run(2)][-1]


def test_a_detached_side_session_has_no_side_session_parent(tmp_path):
    ad = adapter(tmp_path)
    events = desktop_events(tmp_path, ad, lineageDetached=True, lineageDetachedBy="CANARY-who")
    info = child_info(events)
    assert not {"parent_desktop_id", "parent_link", "side_session", "wake_parent"} & set(info["data"])
    assert (info["parent_run_id"], info["link"]) == (None, None)
    assert "lineageDetached" in di.ALLOWED and "lineageDetachedBy" not in di.ALLOWED
    assert "CANARY-who" not in json.dumps(events)
    schema.validate_event(info)
    rows = rows_of(events + finished_turn(cli_run(2)), now=NOW)
    assert (rows[cli_run(2)].link, rows[cli_run(2)].parent_run_id) == (None, None)
    assert [t.run_id for t in your_turn.your_turn(rows, NOW)] == [cli_run(2)]  # top level: judged as today
    board = pj.live_board(rows)
    assert {n["run_id"]: g["root_run_id"] for g in board for n in g["runs"]}[cli_run(2)] == cli_run(2)  # its own group
    assert all(not n["children"] for g in board for n in g["runs"])


@pytest.mark.parametrize("value", [False, None, "true", 1, [True]])
def test_without_a_strict_true_flag_the_side_session_is_as_today(tmp_path, value):
    info = child_info(desktop_events(tmp_path, lineageDetached=value))
    assert (info["data"]["parent_link"], info["link"], info["parent_run_id"]) == ("side-session", "side-session",
                                                                                 cli_run(1))
    assert info["data"]["wake_parent"] is True


def test_a_record_without_the_flag_is_as_today_and_counts_nothing_new(tmp_path):
    ad = adapter(tmp_path)
    info = child_info(desktop_events(tmp_path, ad))
    assert (info["data"]["parent_link"], info["parent_run_id"]) == ("side-session", cli_run(1))
    assert ad.stats.invalid_ids == 0


def test_detaching_after_the_first_fold_moves_it_on_the_next_read(tmp_path):
    ad = adapter(tmp_path)
    with Store(":memory:", Salt.fixed()) as s:
        first = desktop_events(tmp_path, ad, s)
        tracker = pj.StatusTracker().feed(first + finished_turn(cli_run(2)))
        rows = tracker.snapshot(NOW)
        assert rows[cli_run(2)].link == "side-session" and [t.run_id for t in your_turn.your_turn(rows, NOW)] == []
        a2.write_desktop(tmp_path / "cdata", 2, CLIS[2], spawned_from=1, wake=True, lineageDetached=True)
        ingest_once(ad, s)
        later = [e for e in s.iter_events() if e["type"] == "run.info" and e not in first]
    assert len(later) == 1 and later[0]["link"] is None
    tracker.feed(later)
    rows = tracker.snapshot(NOW)
    assert (rows[cli_run(2)].link, rows[cli_run(2)].parent_run_id) == (None, None)
    assert [t.run_id for t in your_turn.your_turn(rows, NOW)] == [cli_run(2)]
    # a refold in the store's order (a restart, a rebuild) gives the same. (Both records carry the same lastActivityAt
    # here, so, as for any run.info change, the later one in the store's order is the newest: the store never reorders.)
    refold = rows_of(finished_turn(cli_run(2)) + first + later, now=NOW)
    assert (refold[cli_run(2)].link, refold[cli_run(2)].parent_run_id) == (None, None)
    newer = dict(later[0], ts=to_ts(NOW - timedelta(minutes=1)), event_id="z" * 26)  # a detach that moved the time
    assert rows_of(list(reversed(first + [newer] + finished_turn(cli_run(2)))), now=NOW)[cli_run(2)].link is None
