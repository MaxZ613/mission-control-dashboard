"""Stage 5.3 E2b: fewer false pings, plus the small-fix batch (docs/briefs/s5-3-e2b.md, plan E2b items 1-9).

Synthetic events, temp stores and folders, a fixed clock (tools/demo_agents.py shapes); no real store, transcript, token,
settings or Claude data is opened. Each friction the user reported is replayed by its shape (field names, timings, event
order), never its content:
  * items 1-2: the overnight replay (a planner "continuing", two reviewers finishing, two builders queued for over an
    hour): no finished or stuck alert at any minute of the night;
  * item 3: a "done" side session, an idle observation seconds after its turn end, the clock stepped across both six-hour
    marks: it never leaves the Finished fold for Running now;
  * item 4: a 60-minute soak reads "of 1h 5m" (its job's own limit), not the 2 h launch cap;
  * item 5: a failed row marked Seen leaves Needs you, its count and its alert, and comes back on a new failure;
  * item 6: a snoozed failed row is absent from both answers' counts and rows, and returns on a new failure;
  * item 7: Mark finished puts an idle session in Finished on both answers, a new turn start brings it back, and a working
    or waiting run is refused;
  * item 8: the status answer serves `done` rows and `counts.done`, and a reader from before parses the answer;
  * item 9: the loop state line says to restart the collector.
"""

import dataclasses
import json
from datetime import datetime, timedelta, timezone

import pytest
import test_agents_a3b as a3b
import test_agents_c3_status as c3
import wi_n_fixtures as wn

from core.agents import agents_settings as st
from core.agents import alerts, api, hook_ingest, jobs, loop_wiring, quiet, schema, stuck, your_turn
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import agents_status as tool
from tools import demo_agents as da

T = datetime(2026, 12, 5, 2, 0, tzinfo=timezone.utc)  # the night's "now": 02:00
PLANNER = da.run_id("claude-code", 0xE200)
REVIEW_A = da.run_id("claude-code", 0xE201, "agent-review-a")
REVIEW_B = da.run_id("claude-code", 0xE201, "agent-review-b")
BUILD_A = da.run_id("claude-code", 0xE201, "agent-build-a")  # a background worktree Agent (a subagent)
BUILD_B = da.run_id("claude-code", 0xE202)  # a side session the planner started (a top-level row)
SOAKER = da.run_id("claude-code", 0xE203)  # a session whose soak failed
SIDE = da.run_id("claude-code", 0xE204)
LONE = da.run_id("claude-code", 0xE205)
H = 3600


def ago(seconds: float, now=T) -> str:
    return to_ts(now - timedelta(seconds=seconds))


def label(run, seconds, value):
    ts = ago(seconds)
    event = schema.build_event("turn.labeled", agent_kind="claude-code", native_key=f"{run}:hook:TurnLabel:{ts}", ts=ts,
                               observed_ts=ts, run_id=run, data={"label": value}, source_kind=hook_ingest.SOURCE_KIND,
                               adapter_version=hook_ingest.ADAPTER_VERSION, attribution="path", auth=hook_ingest.AUTH)
    event["source"]["claim"] = "live"
    schema.validate_event(event)
    return event


def label_call(run, seconds):
    event = da.tool_started(run, ago(seconds), "Bash", f"toolu_01E2bLabel{run[-6:]}{int(seconds * 1000):010d}")
    event["data"]["label_call"] = True
    schema.validate_event(event)
    return event


def bg(etype, run, item, seconds, label_="other", parent=None):
    data = {"item": item, "label": label_} if etype == "bg.started" else {"item": item}
    if etype == "bg.started" and label_ == "tests":
        data["scope"] = "suite"
    return da._event(etype, kind="claude-code", key=f"{run}:{item}:{etype}", ts=ago(seconds), run=run, data=data,
                     source="claude.transcript", parent=parent, link="subagent" if parent else None)


def turn_ending(run, end, value):
    """The last moments of a turn: its label call, its label, the transcript's turn end and the Stop hook's idle."""
    return [label_call(run, end + 6), label(run, end + 5, value), da.usage(run, ago(end + 3), 1),
            da.turn_ended(run, ago(end)), da.status(run, ago(end - 1), "idle")]


def woken(run, at):
    """A task notification wakes the session `at` s before now (a machine prompt), and it works on it."""
    return [da.prompted(run, ago(at), "system"), da.status(run, ago(at - 1), "working"), da.usage(run, ago(at - 20), 1)]


def night():
    """The night of 2026-12-04 by its shape: the planner (the user's prompt at 23:00) starts two reviewers as background
    agents and ends its turn "continuing"; each reviewer finishing wakes it (a task notification); after the second it
    starts two builders (a background worktree Agent, and a side session) and ends "continuing" again; each builder runs
    a background test run that waits in the test queue for over an hour, quiet."""
    p = PLANNER
    ev = [da.started(p, ago(3 * H + 60), project=wn.ATLAS), da.status(p, ago(3 * H), "working"),
          da.prompted(p, ago(3 * H)), da.usage(p, ago(3 * H - 300), 1)]
    for sub, n in ((REVIEW_A, 0xA1), (REVIEW_B, 0xB1)):  # the reviewers, as background agents
        ev += [bg("bg.started", p, f"h:{n:016x}", 3 * H - 600, "agent"),
               da.started(sub, ago(3 * H - 590), project=wn.ATLAS, parent=p, link="subagent"),
               da.status(sub, ago(3 * H - 580), "working"), da.usage(sub, ago(3 * H - 570), 2, parent=p)]
    ev += turn_ending(p, 3 * H - 900, "continuing")  # 23:45: "continuing"
    for sub, n, done in ((REVIEW_A, 0xA1, 2 * H + 1800), (REVIEW_B, 0xB1, 2 * H + 1500)):
        ev += [da.usage(sub, ago(done + 30), 3, parent=p), da.ended(sub, ago(done), "success", parent=p),
               bg("bg.ended", p, f"h:{n:016x}", done)]  # its finish notice reaches the planner
        ev += woken(p, done - 8)  # ...which wakes it 8 s later (the transcript poll)
        ev += turn_ending(p, done - 200, "continuing")
    # the builders (00:00), each with a background test run queued for over an hour (no activity since)
    ev += [bg("bg.started", p, "h:00000000000000a2", 2 * H + 1290, "agent"),
           da.started(BUILD_A, ago(2 * H + 1280), project=wn.ATLAS, parent=p, link="subagent"),
           da.status(BUILD_A, ago(2 * H + 1270), "working"), da.usage(BUILD_A, ago(2 * H), 4, parent=p),
           bg("bg.started", BUILD_A, "h:00000000000000a3", 2 * H - 60, "tests", parent=p),
           da.started(BUILD_B, ago(2 * H + 1260), project=wn.ATLAS, parent=p, link="side-session"),
           da.status(BUILD_B, ago(2 * H + 1250), "working"), da.prompted(BUILD_B, ago(2 * H + 1250)),
           bg("bg.started", BUILD_B, "h:00000000000000b3", 2 * H - 60, "tests")]
    # each builder works steadily (a usage record every 4 minutes) until its test run starts, then waits, quiet
    ev += [da.usage(b, ago(t), 4, parent=p if b == BUILD_A else None)
           for b in (BUILD_A, BUILD_B) for t in range(2 * H + 1240, 2 * H - 61, -240)]
    ev += turn_ending(p, 2 * H + 1200, "continuing")
    return ev


def pings(events, now):
    """Every finished or stuck alert id the page's rule raises at `now` (the toasts and the chime's sources)."""
    rows = pj.StatusTracker().feed([e for e in events if e["ts"] <= to_ts(now)]).snapshot(now, relevant_only=True)
    stuck_found, turns = your_turn.needs_you_lists(rows, now, {}, {}, False)
    return ({alerts.finished_alert(t.run_id, t.ended_at).alert_id for t in turns}
            | {alerts.stuck_alert(s.run_id, s.rule, s.since).alert_id for s in stuck_found})


# --- items 1-2: the overnight replay ----------------------------------------------------------------------------------------
def test_the_overnight_replay_raises_no_chime_at_any_minute():
    events = night()
    raised = set()
    for minute in range(0, 3 * 60 + 1):  # 23:00 to 02:00, every minute (and the seconds right after each close)
        raised |= pings(events, T - timedelta(minutes=minute))
    for done in (2 * H + 1800, 2 * H + 1500):
        for after in range(0, 30, 2):
            raised |= pings(events, T - timedelta(seconds=done - after))
    assert raised == set()


def test_the_replay_s_parts_each_hold_by_their_own_rule():
    """The holds the replay rests on, one at a time: the helper-wake hold, the work rule, and that both end."""
    events = night()
    first_close = 2 * H + 1800
    gap = T - timedelta(seconds=first_close - 4)  # 4 s after the first reviewer's notice, before the wake is read
    rows = pj.StatusTracker().feed([e for e in events if e["ts"] <= to_ts(gap)]).snapshot(gap)
    assert rows[PLANNER].status == "idle" and pj.background_of(rows[PLANNER]) == "other"  # the other reviewer still runs
    # the builder side session: working, quiet for two hours, its own test run open: waiting, not stuck
    rows = pj.StatusTracker().feed(events).snapshot(T, relevant_only=True)
    assert rows[BUILD_B].status == "working" and rows[BUILD_B].own_work == "tests"
    assert BUILD_B in pj.work_families(rows) and stuck.stuck_runs(rows, T) == []
    # its test run ends: the quiet counts again (the safety net for a session that really hangs)
    done = events + [bg("bg.ended", BUILD_B, "h:00000000000000b3", 600)]
    rows = pj.StatusTracker().feed(done).snapshot(T, relevant_only=True)
    assert [(s.run_id, s.rule) for s in stuck.stuck_runs(rows, T)] == [(BUILD_B, "no_activity")]


def test_a_helper_close_holds_the_turn_only_while_the_wake_may_come():
    """Item 1, parent side: a turn whose last background agent finished is held HELPER_WAKE_S after the close; a session
    that is not woken by then is listed (keyed on the same end: one alert, never two); a "your_turn" label is never
    held."""
    p = PLANNER
    base = [da.started(p, ago(H), project=wn.ATLAS), da.status(p, ago(1800), "working"), da.prompted(p, ago(1800)),
            bg("bg.started", p, "h:00000000000000c1", 1700, "agent")]
    closed = base + turn_ending(p, 600, "continuing") + [bg("bg.ended", p, "h:00000000000000c1", 30)]
    rows = pj.StatusTracker().feed(closed).snapshot(T)
    assert your_turn.your_turn(rows, T) == []
    later = T + timedelta(seconds=your_turn.HELPER_WAKE_S - 30)
    (item,) = your_turn.your_turn(pj.StatusTracker().feed(closed).snapshot(later), later)
    assert (item.run_id, item.ended_at, item.work_ended_at) == (p, ago(600), ago(30))
    told = base + turn_ending(p, 600, "your_turn") + [bg("bg.ended", p, "h:00000000000000c1", 30)]
    assert [t.run_id for t in your_turn.your_turn(pj.StatusTracker().feed(told).snapshot(T), T)] == [p]
    # a close far in the future (a skewed or planted time) holds nothing
    planted = base + turn_ending(p, 600, "continuing") + [
        da._event("bg.ended", kind="claude-code", key="planted", ts=to_ts(T + timedelta(hours=3)), run=p,
                  data={"item": "h:00000000000000c1"}, source="claude.transcript")]
    assert not your_turn.helper_wake(((ago(1700), to_ts(T + timedelta(hours=3)), "other"),), ago(600), T)
    assert pj.StatusTracker().feed(planted).snapshot(T)[p].status == "idle"


def side_events(wake):
    return [da.started(SIDE, ago(H), project=wn.ATLAS, parent=PLANNER, link="side-session"),
            da.status(SIDE, ago(900), "working"), da.prompted(SIDE, ago(880)), da.usage(SIDE, ago(90), 1),
            da.turn_ended(SIDE, ago(60)), da.status(SIDE, ago(58), "idle"),
            da._event("run.info", kind="claude-code", key=f"{SIDE}:i", ts=ago(3000), run=SIDE,
                      data={"desktop_id": da.demo_desktop_id(0xE4), "wake_parent": wake},
                      source="claude.desktop-index")]


def test_a_side_session_is_held_while_its_parent_works_and_one_that_does_not_wake_it_is_listed():
    """Item 1, helper side: a side session that wakes its starter and finished while the starter still works is not the
    user's turn ("Show side sessions" lists it); one started without waking its starter is listed at once (CS fix round
    M1 kept: its report reaches the starter only later; review finding, premise question 1)."""
    starter = [da.started(PLANNER, ago(H), project=wn.ATLAS), da.status(PLANNER, ago(60), "working")]
    rows = pj.StatusTracker().feed(starter + side_events(True)).snapshot(T)
    assert rows[SIDE].wake_parent is True and your_turn.parent_busy(rows[SIDE], rows)
    assert your_turn.your_turn(rows, T) == []
    assert [t.run_id for t in your_turn.your_turn(rows, T, side_sessions=True)] == [SIDE]
    rows = pj.StatusTracker().feed(starter + side_events(False)).snapshot(T)
    assert rows[SIDE].wake_parent is False and your_turn.parent_busy(rows[SIDE], rows)
    assert [t.run_id for t in your_turn.your_turn(rows, T)] == [SIDE]
    # parent_busy's own answer: a starter that is idle with nothing open is free
    free = starter + [da.status(PLANNER, ago(30), "idle")] + side_events(True)
    rows = pj.StatusTracker().feed(free).snapshot(T)
    assert not your_turn.parent_busy(rows[SIDE], rows)


# --- item 3: the six-hour step that never leaves Finished ---------------------------------------------------------------------
def done_session(end=60, idle_after=4):
    """LONE's turn ended with "done" `end` s ago; the registry's idle observation came `idle_after` s later."""
    return [da.started(LONE, ago(H), project=wn.ATLAS), da.status(LONE, ago(900), "working"),
            da.prompted(LONE, ago(880)), label_call(LONE, end + 6), label(LONE, end + 5, "done"),
            da.usage(LONE, ago(end + 3), 1), da.turn_ended(LONE, ago(end)), da.status(LONE, ago(end - idle_after), "idle")]


@pytest.mark.parametrize("idle_after", [1, 4, 30])
def test_a_done_row_never_falls_back_to_running_now_between_the_two_six_hour_marks(idle_after):
    tracker = pj.StatusTracker().feed(done_session(idle_after=idle_after))
    end_mark = T + timedelta(seconds=pj.STALE_IDLE_S - 60)  # six hours after the turn end
    stale_mark = end_mark + timedelta(seconds=idle_after)  # six hours after the idle observation
    step = timedelta(seconds=1)
    moment = end_mark - 2 * step
    while moment <= stale_mark + 2 * step:
        rows = tracker.snapshot(moment)
        row = rows[LONE]
        on_board = LONE in {n["run_id"] for g in pj.live_board(rows) for n in g["runs"]}
        assert not on_board, moment  # never in Running now
        assert pj.done_row(row) or row.stale, moment  # in Finished until it is stale (Older), never plain Idle
        moment += step
    assert pj.done_row(tracker.snapshot(stale_mark - step)[LONE])
    assert tracker.snapshot(stale_mark + step)[LONE].stale


def test_the_label_and_staleness_read_one_anchor():
    tracker = pj.StatusTracker().feed(done_session())
    state = tracker._runs[LONE]
    assert pj.last_active_of(state) == tracker.snapshot(T)[LONE].last_active == ago(56)


# --- item 4: the soak reads "of 1h 5m" ------------------------------------------------------------------------------------------
def test_a_saved_job_serves_its_own_limit_and_a_launch_without_one_keeps_the_cap():
    soak = jobs.Timeout(per="minutes", factor_s=60, plus_s=300)  # the soak's limit: its minutes plus 5
    assert soak.seconds({"minutes": 60}) == 3900
    raw = {"id": "soak", "env": "real", "where": "export", "params": {"minutes": 60}, "summary": None,
           "summary_state": None, "limit_s": 3900}
    assert api.c1a_job_view(raw)["limit_s"] == 3900
    assert api.c1a_job_view({**raw, "limit_s": None})["limit_s"] is None  # a launch from before the field
    for planted in (0, -5, 86_401, 3900.5, "3900", True):
        assert api.c1a_job_view({**raw, "limit_s": planted})["limit_s"] is None
    item = api._launch_item({"launch_id": da.run_id("claude-code", 0xE300), "run_id": da.run_id("script", 0xE300),
                             "status": "running", "wall_s": 7200, "job": raw}, "off", {}, {}, {})
    assert (item["wall_s"], item["job"]["limit_s"]) == (7200, 3900)  # the row reads the job's own, the cap stays


def test_the_launcher_records_the_job_s_computed_timeouts_as_its_limit():
    import inspect
    from core.agents import launcher
    source = inspect.getsource(launcher)
    assert '"limit_s": sum(seconds)}' in source and "seconds = saved_jobs.timeouts(job, values)" in source
    assert '"limit_s": r.job.get("limit_s")}' in source


# --- items 5 and 6: Seen and the snooze reach every reader ---------------------------------------------------------------------
SEEN_AT = None  # (set per test)


def failed_soak(fail_at=1800):
    return [da.started(SOAKER, ago(2 * H), project=wn.ATLAS), da.status(SOAKER, ago(2 * H - 60), "working"),
            da.ended(SOAKER, ago(fail_at), "fail")]


def again(fail_at=120):
    """The same session resumed and failed again (a later end)."""
    return [da.status(SOAKER, ago(fail_at + 300), "working"), da.ended(SOAKER, ago(fail_at), "fail")]


def settings_with(**kw):
    return dataclasses.replace(da.demo_settings(), **kw)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def view_of(store, settings):
    return api.AgentsView(store.path, clock=lambda: T, local_tz=timezone.utc, load_agents_settings=lambda: settings)


def answers(store, events, settings):
    """(the attention answer, the status answer's parts) over the same events and settings."""
    store.append(events)
    body = api.attention(view_of(store, settings), "off", T)
    parts = c3.collector_parts(events, settings, T, store)
    return body, parts


def ids(body):
    return {i["run_id"] for i in body["items"]} | {a["run_id"] for a in body["alerts"]}


def test_a_failed_row_marked_seen_leaves_both_answers_and_returns_on_a_new_failure(store):
    events = failed_soak()
    body, parts = answers(store, events, settings_with())
    assert SOAKER in ids(body) and parts["failed"] == 1 and body["count"] == 1
    seen = settings_with(seen=((SOAKER, ago(1800)),))  # Seen on the row: the mark names the failure's since
    body, parts = answers(store, [], seen)
    assert SOAKER not in ids(body) and body["count"] == 0
    assert parts["failed"] == 0 and SOAKER not in dict(sr.ranked_rows(parts, []) or [])
    body, parts = answers(store, again(), seen)  # it fails again: back on both, with a new alert
    assert SOAKER in ids(body) and parts["failed"] == 1
    (alert,) = [a for a in body["alerts"] if a["run_id"] == SOAKER]
    assert alert["raised_at"] == ago(120) and alert["kind"] == "failed"


def test_the_pure_rule_for_seen_on_a_failure():
    rows = pj.StatusTracker().feed(failed_soak()).snapshot(T)
    marked = pj.apply_marks(rows, (), {SOAKER: ago(1800)})
    assert marked[SOAKER].failure_seen and not rows[SOAKER].failure_seen  # a new object; the tracker's row untouched
    assert pj.needs_attention(marked, T) == [] and alerts.open_alerts(marked, T) == []
    assert alerts.current_reason(marked[SOAKER], T) is None
    early = pj.apply_marks(rows, (), {SOAKER: ago(1801)})  # a mark from before this failure clears nothing
    assert [i["run_id"] for i in pj.needs_attention(early, T)] == [SOAKER]
    assert pj.apply_marks(rows, (), {}) is rows  # no marks: the same rows


def test_a_snoozed_failed_row_is_absent_from_both_answers_and_returns_on_a_new_failure(store):
    events = failed_soak()
    snoozed = settings_with(quiet=quiet.QuietState(snoozes=((SOAKER, ago(60), to_ts(T + timedelta(minutes=59))),)))
    body, parts = answers(store, events, snoozed)
    assert SOAKER not in ids(body) and body["count"] == 0 and [s["run_id"] for s in body["snoozed"]] == [SOAKER]
    assert parts["failed"] == 0 and sr.board_counts(parts, 0)["needs_you"]["total"] == 0
    assert SOAKER not in dict(sr.ranked_rows(parts, []) or [])
    body, parts = answers(store, again(30), snoozed)  # a new failure (after the mark) wakes it on both
    assert SOAKER in ids(body) and parts["failed"] == 1 and body["snoozed"] == []


def test_both_answers_split_by_the_one_rule():
    state = quiet.QuietState(snoozes=(("a", ago(60), to_ts(T + timedelta(minutes=10))),
                                      ("b", ago(600), to_ts(T - timedelta(minutes=1)))))
    held, woke, levels = quiet.split(state, [("a", ago(70), "needs"), ("a", ago(65), None), ("b", ago(900), "turn"),
                                             ("c", ago(5), "needs")], T)
    assert held == {"a": (ago(60), to_ts(T + timedelta(minutes=10)))} and woke == ["b"]
    assert levels == {"a": "needs", "b": "turn", "c": "needs"}
    risen = quiet.split(state, [("a", ago(30), "needs")], T)[0]  # an entry after the mark wakes it
    assert risen == {}
    # the anchor is a row's NEWEST entry, whatever the order: an older entry listed first never hides a newer one
    assert quiet.split(state, [("a", ago(70), "needs"), ("a", ago(30), None)], T)[0] == {}


# --- item 7: Mark finished ------------------------------------------------------------------------------------------------------
def idle_session(now=T, end=120):
    return [da.started(LONE, ago(H, now), project=wn.ATLAS), da.status(LONE, ago(900, now), "working"),
            da.prompted(LONE, ago(880, now)), da.usage(LONE, ago(end + 30, now), 1), da.turn_ended(LONE, ago(end, now)),
            da.status(LONE, ago(end - 1, now), "idle")]


def board_ids(rows):
    return {n["run_id"] for g in pj.live_board(rows) for n in g["runs"]}


def test_marked_finished_is_in_finished_on_both_answers_and_never_your_turn(store):
    events = idle_session()
    marked = settings_with(finished_runs=((LONE, ago(60)),))
    store.append(events)
    live = api.live(view_of(store, marked), "off", T)
    body = api.attention(view_of(store, marked), "off", T)
    assert [r["run_id"] for r in live["finished"]] == [LONE] and live["finished"][0]["pill"] == "done"
    assert LONE not in {r["run_id"] for g in live["groups"] for r in g["runs"]} and live["counts"]["idle"] == 0
    assert body["your_turn"] == [] and body["alerts"] == []
    parts = c3.collector_parts(events, marked, T, store)
    assert parts["done"] == 1 and parts["idle"] == 0 and parts["your_turn"] == 0
    assert dict(sr.ranked_rows(parts, []))[LONE]["status"] == "done"
    unmarked = api.attention(view_of(store, settings_with()), "off", T)
    assert [t["run_id"] for t in unmarked["your_turn"]] == [LONE]  # without the mark: Your turn, as before


def test_a_new_turn_start_brings_a_marked_run_back_to_running_now():
    marks = ((LONE, ago(60)),)
    rows = pj.apply_marks(pj.StatusTracker().feed(idle_session()).snapshot(T), marks)
    assert pj.done_row(rows[LONE]) and LONE not in board_ids(rows)
    for more in ([da.prompted(LONE, ago(20))], [da.status(LONE, ago(20), "working")]):
        rows = pj.apply_marks(pj.StatusTracker().feed(idle_session() + more).snapshot(T), marks)
        assert not rows[LONE].marked_finished and LONE in board_ids(rows)
    # the new turn ends: it is the user's turn again (the old mark never comes back)
    ended = idle_session() + [da.prompted(LONE, ago(20)), da.status(LONE, ago(19), "working"),
                              da.usage(LONE, ago(10), 2), da.turn_ended(LONE, ago(5)), da.status(LONE, ago(4), "idle")]
    rows = pj.apply_marks(pj.StatusTracker().feed(ended).snapshot(T), marks)
    assert not rows[LONE].marked_finished and [t.run_id for t in your_turn.your_turn(rows, T)] == [LONE]


def live_collector(tmp_path, events):
    c, path = a3b.a_collector(tmp_path)
    c.tracker.feed(events)
    return c, path


def test_the_collector_marks_an_idle_run_and_refuses_a_working_or_waiting_one(tmp_path, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    real = datetime.now(timezone.utc)
    working = [da.started(PLANNER, ago(H, real), project=wn.ATLAS), da.status(PLANNER, ago(30, real), "working")]
    waiting = [da.started(SIDE, ago(H, real), project=wn.ATLAS), da.status(SIDE, ago(30, real), "waiting_approval",
                                                                             "permission prompt")]
    c, path = live_collector(tmp_path, idle_session(real) + working + waiting)
    with c.store:
        assert c._settings_command({"run_id": PLANNER, "finished": True}) == (400, {"error": "run busy"})
        assert c._settings_command({"run_id": SIDE, "finished": True}) == (400, {"error": "run busy"})
        assert c._settings_command({"run_id": SOAKER, "finished": True}) == (400, {"error": "unknown run"})
        assert c._settings_command({"run_id": LONE, "finished": False}) == (400, {"error": "not marked"})
        assert c._settings_command({"run_id": "nope", "finished": True}) == (400, {"error": "invalid request"})
        assert c._settings_command({"run_id": LONE, "finished": "yes"}) == (400, {"error": "invalid request"})
        status, body = c._settings_command({"run_id": LONE, "finished": True})
        assert status == 200 and body["finished_runs"] == 1
        ((run, marked),) = c.settings.finished_runs
        assert run == LONE and marked >= to_ts(real - timedelta(seconds=1))
        assert st.load(path).finished_runs == c.settings.finished_runs  # its own file, read back at start
        rows = c.tracker.snapshot(datetime.now(timezone.utc), relevant_only=True)
        parts = sr.collector_counts(c, rows, datetime.now(timezone.utc))
        assert parts["done"] == 1
        assert c._settings_command({"run_id": LONE, "finished": False})[0] == 200
        assert st.load(path).finished_runs == ()
    assert LONE not in caplog.text  # only counts are logged


def test_every_other_settings_change_keeps_the_finished_marks():
    s = settings_with(finished_runs=((LONE, ago(60)),))
    for change in ({"titles": False}, {"side_sessions": True}, {"run_id": LONE, "turn_ended_at": ago(120)}):
        assert st.apply_change(s, change, T).finished_runs == ((LONE, ago(60)),)
    assert st.is_finish_change({"run_id": LONE, "finished": True}) and not st.is_finish_change({"run_id": LONE})
    with pytest.raises(st.ShapeError):
        st.with_finished_run(s, "nope", ago(1))
    with pytest.raises(st.ShapeError):
        st.with_finished_run(s, LONE, "yesterday")


def test_the_server_route_forwards_the_finish_shape_and_names_each_refusal(tmp_path):
    """Item 7 through the signed route (review finding 6): the shape is forwarded as is, a bad one never reaches the
    collector, and each refusal keeps its fixed word."""
    from fastapi.testclient import TestClient
    (tmp_path / "agents").mkdir()
    fake = a3b.FakeCollector()
    app, _ = a3b.app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        for finish in (True, False):
            response = a3b.signed(client, "POST", "/api/agents/settings", {"run_id": LONE, "finished": finish})
            assert response.status_code == 200 and response.verified
        for bad in ({"run_id": LONE, "finished": 1}, {"run_id": LONE, "finished": "yes"}, {"run_id": 7, "finished": True},
                    {"run_id": LONE, "finished": True, "hidden": True}):
            assert a3b.signed(client, "POST", "/api/agents/settings", bad).status_code == 400
        unsigned = client.post("/api/agents/settings", json={"run_id": LONE, "finished": True})
        assert unsigned.status_code == 401
    assert fake.changes == [{"run_id": LONE, "finished": True}, {"run_id": LONE, "finished": False}]
    for word, finish in (("run busy", True), ("not marked", False), ("unknown run", True)):
        refusing = a3b.FakeCollector(api.CollectorAnswer("error", {"error": word}, 400))
        app, _ = a3b.app_for(tmp_path, collector=refusing)
        with TestClient(app) as client:
            response = a3b.signed(client, "POST", "/api/agents/settings", {"run_id": LONE, "finished": finish})
        assert response.status_code == 400 and response.verified and response.json()["detail"]["error"] == word


# --- item 8: done in the status answer, and a reader from before ------------------------------------------------------------------
def test_done_rows_and_count_are_served_and_an_old_reader_still_parses_the_answer(store):
    events = done_session() + idle_session_other()
    parts = None
    store.append(events)
    parts = c3.collector_parts(events, settings_with(), T, store)
    rows = dict(sr.ranked_rows(parts, []))
    assert rows[LONE]["status"] == "done" and parts["done"] == 1
    counts = sr.board_counts(parts, 0)
    assert counts["done"] == 1 and list(counts)[-1] == "done"
    served = list(rows.values())
    assert served[-1]["status"] == "done"  # ranked last
    # today's tool reads the row and the count
    assert tool.clean_agent(rows[LONE]) is not None and tool.clean_counts(counts)["done"] == 1
    # a reader from before (its ROW_STATUSES without "done", its counts keys only) drops that row, keeps the others,
    # and reads its own counts unchanged
    old = ("needs_you", "working", "idle", "stuck", "your_turn")
    kept = [r for i, r in enumerate(served) if r["status"] in old and tool.clean_agent(r, i) is not None]
    assert len(kept) == len(served) - 1
    assert {k: v for k, v in tool.clean_counts(json.loads(json.dumps(counts))).items() if k != "done"} == {
        k: v for k, v in tool.clean_counts(counts).items() if k != "done"}
    assert "done" not in tool.counts_line(tool.clean_counts({**counts, "done": 0}))
    assert tool.counts_line(tool.clean_counts(counts)).endswith("| done: 1")


def idle_session_other():
    other = da.run_id("claude-code", 0xE206)
    return [da.started(other, ago(H), project=wn.ATLAS), da.status(other, ago(30), "working")]


def test_the_status_enums_stay_in_step():
    assert sr.ROW_STATUSES[-1] == "done" and set(sr.ROW_STATUSES) == set(sr.STATUS_RANK)
    assert tool.ROW_STATUSES == sr.ROW_STATUSES
    assert pj.WORKING_LIKE_STATUSES == your_turn.WORKING_LIKE


# --- item 9: the loop state line ------------------------------------------------------------------------------------------------
def test_the_loop_state_line_says_to_restart_the_collector():
    line = loop_wiring.STATE_UNREADABLE_LINE
    assert "move the file away or delete it, then restart the collector" in line
    assert len(line) <= api.LOOP_STATE_NOTE_MAX


# --- review round (the fresh reviewer's findings) ----------------------------------------------------------------------------------
def test_a_seen_failure_stays_cleared_while_the_resumed_run_changes_status():
    """Review finding 1: Seen anchors on the failure's own time (projections.failure_at, the alert's key), not on the row's
    since, which moves on every status change of a resumed run; a new failure still brings it back."""
    events = failed_soak() + [da.status(SOAKER, ago(900), "working"), da.status(SOAKER, ago(600), "idle")]
    rows = pj.StatusTracker().feed(events).snapshot(T)
    assert rows[SOAKER].outcome == "fail" and rows[SOAKER].since == ago(600) and pj.failure_at(rows[SOAKER]) == ago(1800)
    marked = pj.apply_marks(rows, (), {SOAKER: ago(1800)})  # Seen while it sat failed (the item's since then)
    assert pj.needs_attention(marked, T) == [] and alerts.open_alerts(marked, T) == []
    again_rows = pj.StatusTracker().feed(events + again(120)).snapshot(T)
    assert pj.failure_at(again_rows[SOAKER]) == ago(120)
    assert not pj.apply_marks(again_rows, (), {SOAKER: ago(1800)})[SOAKER].failure_seen


@pytest.mark.parametrize("content", [b"{not json", b'{"version": 2, "runs": []}', b'[1, 2]',
                                     b'{"version": 1, "runs": [["not-a-uuid", "2026-12-05T01:00:00.000Z"]]}'])
def test_a_broken_finished_marks_file_means_no_marks_and_keeps_the_settings(tmp_path, content):
    """Review finding 8: the Mark finished file is read like the hide marks file: a broken one is no marks, never an
    error, and the settings file is untouched."""
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.with_titles(st.DEFAULTS, True), harden=lambda p: None, check=lambda p: None)
    (tmp_path / st.FINISHED_RUNS_FILE).write_bytes(content)
    loaded = st.load(path, check=lambda p: None)
    assert loaded.finished_runs == () and loaded.titles is True and loaded.status == "file"


def test_a_future_activity_time_cannot_stretch_a_finished_mark():
    """Review finding 5: the collector stamps the mark at most FOCUS_SKEW_S past its clock, so a planted or skewed
    activity time hours ahead never outlives a real new turn."""
    from core.agents import collector
    tracker = pj.StatusTracker().feed(idle_session())
    new = collector.finish_run_change(settings_with(), {"run_id": LONE, "finished": True}, tracker, T)
    assert new.finished_runs == ((LONE, to_ts(T)),)  # an ordinary run: marked at the clock
    planted = idle_session() + [da._event("run.info", kind="claude-code", key="planted", ts=to_ts(T + timedelta(hours=3)),
                                          run=LONE, data={"desktop_id": da.demo_desktop_id(0xE5)},
                                          source="claude.desktop-index")]
    tracker = pj.StatusTracker().feed(planted)
    assert tracker.snapshot(T, relevant_only=True)[LONE].last_active > to_ts(T + timedelta(hours=2))
    new = collector.finish_run_change(settings_with(), {"run_id": LONE, "finished": True}, tracker, T)
    ((_run, marked),) = new.finished_runs
    assert marked == to_ts(T + timedelta(seconds=your_turn.FOCUS_SKEW_S))  # capped, not three hours ahead
    # the refusals, by the same one rule the demo stand-in calls
    assert collector.finish_run_change(new, {"run_id": SOAKER, "finished": True}, tracker, T) == (
        400, {"error": "unknown run"})
    assert collector.finish_run_change(settings_with(), {"run_id": LONE, "finished": False}, tracker, T) == (
        400, {"error": "not marked"})


def test_the_health_snapshot_s_attention_number_follows_seen_and_snooze(tmp_path):
    """Review finding 4: the collector's own attention number (its health snapshot) leaves out a failed row marked Seen
    or snoozed, like both answers."""
    real = datetime.now(timezone.utc)
    events = [da.started(SOAKER, ago(2 * H, real), project=wn.ATLAS), da.status(SOAKER, ago(2 * H - 60, real), "working"),
              da.ended(SOAKER, ago(1800, real), "fail")]
    c, _path = live_collector(tmp_path, events)
    with c.store:
        rows = c.tracker.snapshot(real, relevant_only=True)
        assert c._attention_count(rows) == 1
        c.settings = settings_with(quiet=quiet.QuietState(snoozes=((SOAKER, ago(60, real),
                                                                    to_ts(real + timedelta(minutes=59))),)))
        assert c._attention_count(rows) == 0
        c.settings = settings_with(seen=((SOAKER, ago(1800, real)),))
        assert c._attention_count(rows) == 0


def test_a_side_session_s_own_work_never_covers_a_hung_starter():
    """Review finding 2 (the planted bug that survived the first run): the starter of a side session hangs, quiet for 48
    minutes while working; the side session's own test run is open. The side session waits (not stuck), the starter is
    still "may be stuck": only a subagent's work covers its parent."""
    events = [da.started(PLANNER, ago(H), project=wn.ATLAS), da.status(PLANNER, ago(3000), "working"),
              da.started(SIDE, ago(H), project=wn.ATLAS, parent=PLANNER, link="side-session"),
              da.status(SIDE, ago(2950), "working"), da.prompted(SIDE, ago(2950)),
              bg("bg.started", SIDE, "h:00000000000000d1", 2900, "tests")]
    rows = pj.StatusTracker().feed(events).snapshot(T, relevant_only=True)
    assert rows[SIDE].own_work == "tests" and rows[SIDE].link == "side-session"
    assert pj.work_families(rows) == {SIDE}
    assert [s.run_id for s in stuck.stuck_runs(rows, T)] == [PLANNER]
