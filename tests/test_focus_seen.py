"""Stage 5.2 focus-seen (docs/briefs/s5-2-focus-seen.md): opening a chat marks its "Your turn" row seen.

The desktop app's session file records when the user last switched into the chat (lastFocusedAt, epoch ms). The desktop
index adapter keeps it as run.info.last_focused_ts; the tracker keeps the newest one per run (RunStatus.last_focused);
your_turn treats a focus at or after the turn end like a seen mark. Pinned on every caller of needs_you_lists: the Agents
page (api.attention's your_turn list and its "finished" alerts, which the toasts are made from) and the status route
(status_route.judge through collector_counts and its ranked rows). Synthetic fixtures only.
"""

import dataclasses
import json
import time
from datetime import datetime, timedelta, timezone

import agents_a2_fixtures as a2
import pytest
import wi_n_fixtures as fx

from core.agents import api, collector, hook_ingest, projections, schema, your_turn
from core.agents import status_route as sr
from core.agents.adapters import claude_desktop_index as di
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

R = fx.RUNS
END = 120  # R["your_turn"] ended its turn 120 s before fx.NOW (fx.finished)
_keys = iter(range(10 ** 6))


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def focus(name: str, seconds_ago: float | None, *, info_ts: float = 3500, n: int | None = None, **data) -> dict:
    """A desktop-index run.info for R[name] (ts = its lastActivityAt) carrying lastFocusedAt `seconds_ago` before NOW
    (None: an event without the key, as adapter 1.2.0 wrote it)."""
    run = R[name]
    body = {"desktop_id": da.demo_desktop_id(n if n is not None else 900 + list(R).index(name)), **data}
    if seconds_ago is not None:
        body["last_focused_ts"] = fx.at(seconds_ago)
    return da._event("run.info", kind="claude-code", key=f"{run}:focus:{next(_keys)}", ts=fx.at(info_ts), run=run,
                     data=body, source="claude.desktop-index")


def build(store, extra=(), settings=None):
    made = collector.Collector(store, {}, settings=settings or fx.settings())
    made._store_batch(hook_ingest._Batch(fx.adapter_events()))
    collector.store_launch_events(made, fx.launch_events())
    if extra:
        made._store_batch(hook_ingest._Batch(list(extra)))
    return made


def view_of(store, settings=None):
    return api.AgentsView(store.path, clock=lambda: fx.NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: settings or fx.settings(),
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)


def judged(store, extra=(), settings=None):
    """(page Your turn ids, page "finished" alert run ids, route Your turn ids, route count, page attention, route parts)
    for the mixed store plus `extra` events, judged by both callers of needs_you_lists."""
    settings = settings or fx.settings()
    made = build(store, extra, settings)
    parts = sr.collector_counts(made, made.tracker.snapshot(fx.NOW, relevant_only=True), fx.NOW)
    attention = api.attention(view_of(store, settings), "full", fx.NOW)
    page = {t["run_id"] for t in attention["your_turn"]}
    toasts = {a["run_id"] for a in attention["alerts"] if a["kind"] == "finished"}
    route = {r for r, row in sr.ranked_rows(parts, []) if row["status"] == "your_turn"}
    return page, toasts, route, parts["your_turn"], attention, parts


def assert_agree(page, toasts, route, count):
    assert page == toasts == route and count == len(page)


# --- the rule on both callers --------------------------------------------------------------------------------------------------
def test_the_mixed_store_lists_the_run_before_any_focus(store):
    page, toasts, route, count, _a, _p = judged(store)
    assert R["your_turn"] in page
    assert_agree(page, toasts, route, count)


def test_a_focus_after_the_turn_end_clears_the_row_on_the_page_the_toasts_and_the_status_route(store):
    page, toasts, route, count, _a, parts = judged(store, [focus("your_turn", END - 30)])
    assert R["your_turn"] not in page and R["your_turn"] not in route and R["your_turn"] not in toasts
    assert_agree(page, toasts, route, count)
    assert dict(sr.ranked_rows(parts, []))[R["your_turn"]]["status"] == "idle"  # still on the list, as an idle run


def test_a_focus_before_the_turn_end_leaves_the_row(store):
    page, toasts, route, count, _a, _p = judged(store, [focus("your_turn", END + 1)])
    assert R["your_turn"] in page and R["your_turn"] in route and R["your_turn"] in toasts
    assert_agree(page, toasts, route, count)


def test_a_focus_exactly_at_the_turn_end_counts_as_seen(store):
    page, toasts, route, count, _a, _p = judged(store, [focus("your_turn", END)])
    assert R["your_turn"] not in page and R["your_turn"] not in route
    assert_agree(page, toasts, route, count)


def test_a_newer_turn_end_brings_the_row_back(store):
    newer = [da.status(R["your_turn"], fx.at(60), "working"), da.usage(R["your_turn"], fx.at(50), 1),
             da.turn_ended(R["your_turn"], fx.at(40)), da.status(R["your_turn"], fx.at(38), "idle")]
    page, toasts, route, count, attention, _p = judged(store, [focus("your_turn", END - 30), *newer])
    assert R["your_turn"] in page and R["your_turn"] in route and R["your_turn"] in toasts
    row = next(t for t in attention["your_turn"] if t["run_id"] == R["your_turn"])
    assert row["ended_at"] == fx.at(40)  # the newer end is the one listed (a new toast id)
    assert_agree(page, toasts, route, count)


def test_a_focus_on_the_newer_turn_clears_it_again(store):
    newer = [da.status(R["your_turn"], fx.at(60), "working"), da.usage(R["your_turn"], fx.at(50), 1),
             da.turn_ended(R["your_turn"], fx.at(40)), da.status(R["your_turn"], fx.at(38), "idle")]
    page, _t, route, _c, _a, _p = judged(store, [focus("your_turn", END - 30), *newer, focus("your_turn", 10)])
    assert R["your_turn"] not in page and R["your_turn"] not in route


def seen_at(seconds_ago):
    base = fx.settings()
    return dataclasses.replace(base, seen=(*base.seen, (R["your_turn"], fx.at(seconds_ago))))


@pytest.mark.parametrize("seen_s,focus_s,listed", [
    (END - 10, END + 10, False),  # the seen mark is newer and at or after the end: seen
    (END + 10, END - 10, False),  # the focus is newer and after the end: seen
    (END + 20, END + 10, True),   # both before the end (focus the newer): listed
    (END + 10, END + 20, True),   # both before the end (seen the newer): listed
    (END, END, False),            # both exactly at the end
])
def test_a_seen_mark_and_a_focus_together(store, seen_s, focus_s, listed):
    page, toasts, route, count, _a, _p = judged(store, [focus("your_turn", focus_s)], seen_at(seen_s))
    assert (R["your_turn"] in page) is listed and (R["your_turn"] in route) is listed
    assert_agree(page, toasts, route, count)


def test_an_old_event_without_the_key_changes_nothing(store):
    page0, _t0, route0, count0, _a0, _p0 = judged(store)
    store2 = Store(store.path.parent / "second.sqlite3", Salt.fixed())
    try:
        page1, toasts1, route1, count1, _a1, _p1 = judged(store2, [focus("your_turn", None)])
    finally:
        store2.close()
    assert (page1, route1, count1) == (page0, route0, count0) and R["your_turn"] in page1


def test_a_newer_run_info_without_the_key_keeps_the_focus(store):
    events = [focus("your_turn", END - 30, info_ts=3500), focus("your_turn", None, info_ts=10)]
    page, _t, route, _c, _a, _p = judged(store, events)
    assert R["your_turn"] not in page and R["your_turn"] not in route


def test_a_focus_mark_on_another_run_changes_nothing_for_a_run_with_no_desktop_file(store):
    """R["your_turn"] has no desktop-index entry at all; a focus on a different run never clears it."""
    page, toasts, route, count, _a, _p = judged(store, [focus("working", 1)])
    assert R["your_turn"] in page and R["your_turn"] in route
    assert_agree(page, toasts, route, count)


def test_stuck_and_needs_you_rows_are_untouched(store):
    extra = [focus("stuck", 1), focus("tools", 1), focus("approval", 1), focus("input", 1), focus("failed", 1)]
    page0, _t0, route0, _c0, a0, p0 = judged(store)
    store2 = Store(store.path.parent / "second.sqlite3", Salt.fixed())
    try:
        page1, _t1, route1, _c1, a1, p1 = judged(store2, extra)
    finally:
        store2.close()
    assert {s["run_id"] for s in a1["stuck"]} == {s["run_id"] for s in a0["stuck"]} >= {R["stuck"], R["tools"]}
    assert {i["run_id"] for i in a1["items"]} == {i["run_id"] for i in a0["items"]} >= {R["approval"], R["input"],
                                                                                          R["failed"]}
    rows0, rows1 = dict(sr.ranked_rows(p0, [])), dict(sr.ranked_rows(p1, []))
    for name in ("stuck", "tools", "approval", "input", "failed"):
        assert rows1[R[name]]["status"] == rows0[R[name]]["status"] in ("stuck", "needs_you")
    assert {k: p1[k] for k in ("approval", "input", "failed", "stuck_ids")} == \
        {k: p0[k] for k in ("approval", "input", "failed", "stuck_ids")}


def test_the_side_session_switch_still_applies(store):
    on = dataclasses.replace(fx.settings(), side_sessions=True)
    page, _t, route, _c, _a, _p = judged(store, [], on)
    assert R["side"] in page and R["side"] in route  # the switch lists it
    store2 = Store(store.path.parent / "second.sqlite3", Salt.fixed())
    store3 = Store(store.path.parent / "third.sqlite3", Salt.fixed())
    try:
        page, toasts, route, count, _a, _p = judged(store2, [focus("side", 30)], on)
        assert R["side"] not in page and R["side"] not in route  # opened after its end: seen, switch or not
        assert_agree(page, toasts, route, count)
        page, _t, route, _c, _a, _p = judged(store3, [focus("side", 200)])
        assert R["side"] not in page and R["side"] not in route  # switch off: still quiet (its parent is live)
    finally:
        store2.close()
        store3.close()


def test_the_focus_time_is_never_served(store):
    mark = 47.321  # a time no other event of the mixed store has
    _page, _t, _r, _c, attention, parts = judged(store, [focus("your_turn", mark), focus("idle", mark)])
    value = fx.at(mark)
    live = api.live(view_of(store), "full", fx.NOW)
    service = sr.StatusService(store_path=None, launcher=lambda: None, counts=lambda: parts,
                               wall=lambda: fx.NOW.timestamp())
    for served in (attention, live, service.answer([], listing=True)):
        # (5.2 CM: the list's `capabilities` names the desk's command words, "focus" mode among them: a fixed word, never
        # the window-focus time or a field about it, so it is left out of this check)
        text = json.dumps({k: v for k, v in served.items() if k != "capabilities"})
        assert value not in text and "focus" not in text


# --- the tracker keeps the newest focus ------------------------------------------------------------------------------------
def test_the_tracker_keeps_the_newest_focus_whatever_the_order():
    run = R["your_turn"]
    newest_activity_old_focus = focus("your_turn", 300, info_ts=20)
    older_activity_new_focus = focus("your_turn", 50, info_ts=400)
    late_old = focus("your_turn", 900, info_ts=10)
    without = focus("your_turn", None, info_ts=5)
    rows = projections.current_status([newest_activity_old_focus, older_activity_new_focus, late_old, without], fx.NOW)
    assert rows[run].last_focused == fx.at(50)
    assert projections.current_status([without], fx.NOW)[run].last_focused is None


# --- the adapter ---------------------------------------------------------------------------------------------------------------
NOW = datetime(2026, 11, 15, 12, 30, tzinfo=timezone.utc)  # the A2 fixtures' clock
CLI = "11111111-1111-4111-8111-111111111111"


def adapter(tmp_path):
    return di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", Salt.fixed(), clock=lambda: NOW,
                                        wall=lambda: time.time() + 10)


def stored(tmp_path, **over):
    ad = adapter(tmp_path)
    with Store(":memory:", Salt.fixed()) as s:
        a2.write_desktop(tmp_path / "cdata", 1, CLI, **over)
        ingest_once(ad, s)
        events = [e for e in s.iter_events() if e["type"] == "run.info"]
    return ad, events


def test_the_adapter_keeps_the_focus_time_as_a_timestamp_and_no_other_new_key(tmp_path):
    ad, (event,) = stored(tmp_path, lastFocusedAt=a2.T0_MS + 5000)
    assert event["data"]["last_focused_ts"] == "2026-11-15T12:00:05.000Z"
    assert set(event["data"]) == {"desktop_id", "model", "effort", "permission_mode", "archived", "completed_turns",
                                  "created_ts", "last_activity_ts", "last_focused_ts"}
    assert event["source"]["adapter_version"] == di.ADAPTER_VERSION == "1.4.0"  # (5.2 SY: 1.4.0)
    assert event["ts"] == event["data"]["last_activity_ts"]  # the event's time is still lastActivityAt
    assert ad.stats.bad_focus == 0 and "lastFocusedAt" in di.ALLOWED
    schema.validate_event(event)


def test_a_focus_exactly_60_s_ahead_is_kept(tmp_path):
    assert di.FOCUS_AHEAD_S == 60  # fix round F1: the app and the collector share one clock
    ahead = int((NOW + timedelta(seconds=60)).timestamp() * 1000)
    ad, (event,) = stored(tmp_path, lastFocusedAt=ahead)
    assert event["data"]["last_focused_ts"] == to_ts(NOW + timedelta(seconds=60)) and ad.stats.bad_focus == 0


@pytest.mark.parametrize("value", [
    "1763208005000", -1, int((NOW + timedelta(seconds=61)).timestamp() * 1000),
    int((NOW + timedelta(hours=3)).timestamp() * 1000), float(a2.T0_MS), True,
    10 ** 15, [a2.T0_MS], {"ms": a2.T0_MS}])
def test_a_bad_focus_value_is_dropped_and_counted(tmp_path, value):
    ad, (event,) = stored(tmp_path, lastFocusedAt=value)
    assert "last_focused_ts" not in event["data"] and ad.stats.bad_focus == 1
    assert ad.stats.as_counts()["bad_focus"] == 1
    assert set(event["data"]) == {"desktop_id", "model", "effort", "permission_mode", "archived", "completed_turns",
                                  "created_ts", "last_activity_ts"}


@pytest.mark.parametrize("over", [{}, {"lastFocusedAt": None}])
def test_a_missing_or_null_focus_is_absent_and_not_counted(tmp_path, over):
    ad, (event,) = stored(tmp_path, **over)
    assert "last_focused_ts" not in event["data"] and ad.stats.bad_focus == 0


def test_a_focus_change_alone_is_a_new_run_info_and_reaches_the_row(tmp_path):
    ad = adapter(tmp_path)
    with Store(":memory:", Salt.fixed()) as s:
        a2.write_desktop(tmp_path / "cdata", 1, CLI)
        ingest_once(ad, s)
        assert projections.current_status(list(s.iter_events()), NOW)[schema.make_run_id("claude-code", CLI)] \
            .last_focused is None
        a2.write_desktop(tmp_path / "cdata", 1, CLI, lastFocusedAt=a2.T0_MS + 7000)  # lastActivityAt unchanged
        ingest_once(ad, s)
        events = list(s.iter_events())
    assert len([e for e in events if e["type"] == "run.info"]) == 2
    row = projections.current_status(events, NOW)[schema.make_run_id("claude-code", CLI)]
    assert row.last_focused == "2026-11-15T12:00:07.000Z"


def test_your_turn_reads_the_focus_only_against_the_listed_end():
    """The pure rule: a row's last_focused at or after the end it would list hides it; before it, it stays."""
    base = projections.current_status(fx.adapter_events(), fx.NOW)
    row = base[R["your_turn"]]
    listed = {t.run_id for t in your_turn.your_turn(base, fx.NOW)}
    assert R["your_turn"] in listed
    for ts, hidden in ((fx.at(END - 1), True), (fx.at(END), True), (fx.at(END + 1), False)):
        rows = {**base, R["your_turn"]: dataclasses.replace(row, last_focused=ts)}
        assert (R["your_turn"] in {t.run_id for t in your_turn.your_turn(rows, fx.NOW)}) is not hidden


def test_a_focus_in_the_future_hides_nothing():
    """Review finding 1: the tracker keeps the newest focus for good, so one from a clock that jumped ahead (or a planted
    one) must not hide the run's rows until the wall clock passes it. Within FOCUS_SKEW_S it still counts."""
    base = projections.current_status(fx.adapter_events(), fx.NOW)
    row = base[R["your_turn"]]
    ahead = lambda s: to_ts(fx.NOW + timedelta(seconds=s))  # noqa: E731
    for ts, hidden in ((ahead(your_turn.FOCUS_SKEW_S), True), (ahead(your_turn.FOCUS_SKEW_S + 1), False),
                       (ahead(3600), False)):
        rows = {**base, R["your_turn"]: dataclasses.replace(row, last_focused=ts)}
        assert (R["your_turn"] in {t.run_id for t in your_turn.your_turn(rows, fx.NOW)}) is not hidden


def test_a_focus_stored_after_a_first_judgement_clears_the_row_on_both_callers(store):
    """Review finding 5: the incremental path. The collector's tracker and an open view have judged the store once;
    then the focus arrives (the collector's feed, the view's next read) and both drop the row."""
    made = build(store)
    view = view_of(store)
    assert R["your_turn"] in {t["run_id"] for t in api.attention(view, "full", fx.NOW)["your_turn"]}
    parts = sr.collector_counts(made, made.tracker.snapshot(fx.NOW, relevant_only=True), fx.NOW)
    assert dict(sr.ranked_rows(parts, []))[R["your_turn"]]["status"] == "your_turn"
    made._store_batch(hook_ingest._Batch([focus("your_turn", END - 30)]))
    parts = sr.collector_counts(made, made.tracker.snapshot(fx.NOW, relevant_only=True), fx.NOW)
    view.refresh(force=True)  # (the view's next read: two refreshes within REFRESH_MIN_S share the first one's work)
    attention = api.attention(view, "full", fx.NOW)
    assert R["your_turn"] not in {t["run_id"] for t in attention["your_turn"]}
    assert R["your_turn"] not in {a["run_id"] for a in attention["alerts"] if a["kind"] == "finished"}
    assert dict(sr.ranked_rows(parts, []))[R["your_turn"]]["status"] == "idle"
    assert parts["your_turn"] == len(attention["your_turn"])


def test_a_focus_hours_ahead_never_blocks_the_real_focus_that_follows(tmp_path):
    """Fix round F1: a clock jump writes a focus hours ahead; it is dropped, so the next real focus still counts."""
    ad = adapter(tmp_path)
    run = schema.make_run_id("claude-code", CLI)
    with Store(":memory:", Salt.fixed()) as s:
        a2.write_desktop(tmp_path / "cdata", 1, CLI, lastFocusedAt=int((NOW + timedelta(hours=3)).timestamp() * 1000))
        ingest_once(ad, s)
        assert projections.current_status(list(s.iter_events()), NOW)[run].last_focused is None
        a2.write_desktop(tmp_path / "cdata", 1, CLI, lastFocusedAt=a2.T0_MS + 7000, completedTurns=4)
        ingest_once(ad, s)
        events = list(s.iter_events())
    assert projections.current_status(events, NOW)[run].last_focused == "2026-11-15T12:00:07.000Z"
    assert ad.stats.bad_focus == 1


def test_the_focus_survives_a_rebuild(store):
    """Fix round F3: a fresh collector on the same store, and a rebuild of the first, still leave the row cleared."""
    made = build(store, [focus("your_turn", END - 30)])
    made.rebuild()
    again = collector.Collector(store, {}, settings=fx.settings())
    again.rebuild()
    for c in (made, again):
        parts = sr.collector_counts(c, c.tracker.snapshot(fx.NOW, relevant_only=True), fx.NOW)
        rows = dict(sr.ranked_rows(parts, []))
        assert rows[R["your_turn"]]["status"] == "idle"
        assert R["your_turn"] not in {r for r, row in rows.items() if row["status"] == "your_turn"}
        assert c.tracker.snapshot(fx.NOW)[R["your_turn"]].last_focused == fx.at(END - 30)


def test_a_focus_only_run_info_for_an_unknown_run_changes_nothing(store):
    """Fix round F4: a run.info with a focus for a run id with no other events: counts and Your turn are unchanged."""
    lone_run = da.run_id("claude-code", 999)
    lone = da._event("run.info", kind="claude-code", key="lone:focus", ts=fx.at(30), run=lone_run,
                     data={"desktop_id": da.demo_desktop_id(999), "last_focused_ts": fx.at(5)},
                     source="claude.desktop-index")
    page0, toasts0, route0, count0, a0, p0 = judged(store)
    store2 = Store(store.path.parent / "second.sqlite3", Salt.fixed())
    try:
        page1, toasts1, route1, count1, a1, p1 = judged(store2, [lone])
    finally:
        store2.close()
    assert (page1, toasts1, route1, count1) == (page0, toasts0, route0, count0)
    keys = ("approval", "input", "failed", "stuck_ids", "decision", "your_turn")
    assert {k: p1[k] for k in keys} == {k: p0[k] for k in keys}
    assert (a1["count"], len(a1["items"]), len(a1["stuck"])) == (a0["count"], len(a0["items"]), len(a0["stuck"]))
    assert lone_run not in page1 | route1
