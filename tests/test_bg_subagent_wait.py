"""Stage 5.2 BW: a subagent waiting on its own background work stays visible (docs/briefs/s5-2-bg-subagent-wait.md).

Synthetic transcripts and events only (the shapes of tests/agents_fixtures.py and tests/test_background_work.py); no
real transcript, store or settings is opened. Covers:
  * the agent-end rule: a parent-side COMPLETION of a background agent item no longer closes the subagent's own items;
    a stop (TaskStop, or a notice whose status is not "completed"), a start that never ran, or an older end without
    `how` still does; its own notice, staleness, the cap and the session's exit still close them;
  * wake-ups (ScheduleWakeup) and monitors (Monitor) as background items: the adapter's starts and ends, their own time
    limit plus the margin in the projection, a subagent's holding its parent, the privacy line;
  * Your turn's work_ended_at (and its label) on the page and in the status route;
  * the open-call rule: a run in a tool call with no result is working over an idle that is no turn end.
Every case is checked against a restart and a refold where the brief asks, and the page and the status route agree.
"""

import json
from datetime import timedelta

import agents_fixtures as fx
import pytest
import test_background_work as bw
import wi_n_fixtures as wn

from core.agents import api, collector, hook_ingest, schema, your_turn
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.adapters import claude_transcript as ct
from core.agents.ingest import ingest_once
from core.agents.store import Store, to_ts
from tools import agents_status as tool
from tools import demo_agents as da

T, RUN, SUB, ago = bw.T, bw.RUN, bw.SUB, bw.ago
TESTS_ITEM, WAKE_ITEM, MON_ITEM = "h:5555555555555555", "h:abababababababab", "h:cdcdcdcdcdcdcdcd"
AGENT_ITEM = "h:8888888888888888"


def agent_end(seconds, how="notice", sub=SUB):
    """The parent's end of its background agent item for `sub` (`how` None: an older end without the field)."""
    data = {"item": AGENT_ITEM, "label": "agent", "agent_run": sub}
    if how is not None:
        data["how"] = how
    return da._event("bg.ended", kind="claude-code", key=AGENT_ITEM, ts=ago(seconds), run=RUN, data=data,
                     source="claude.transcript")


def waiting_sub(how="notice"):
    """A parent idle after its turn, a subagent that started a background test run and ended its turn, then the parent's
    item for the subagent ended (its completion notice, by default) while the test run goes on."""
    return bw.sub_events() + [agent_end(270, how)]


def snap(events, now=T, **kw):
    return pj.StatusTracker(**kw).feed(events).snapshot(now)


def state_of(rows):
    return {r: (row.status, row.background, row.since, row.bg_closed, row.open_call) for r, row in rows.items()}


def same_everywhere(events, now=T):
    """The rows from one feed, from a feed in reverse order, in chunks, and from a refold after a drop, are the same."""
    whole = state_of(snap(events, now))
    assert state_of(snap(list(reversed(events)), now)) == whole
    chunked = pj.StatusTracker()
    for i in range(0, len(events), 2):
        chunked.feed(events[i:i + 2])
    assert state_of(chunked.snapshot(now)) == whole
    chunked.drop(SUB)
    chunked.feed([e for e in events if e["run_id"] == SUB])
    assert state_of(chunked.snapshot(now)) == whole
    return whole


# --- the agent-end rule -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("how, want", [("notice", ("idle", "tests")), ("stop", ("ended", None)),
                                       ("error", ("ended", None)), (None, ("ended", None))])
def test_only_a_stop_of_the_agent_item_closes_the_subagent_s_own_work(how, want):
    """A completion closes nothing (the subagent waits on its own test run); a stop, a start that never ran, and an
    older end without `how` close it as before."""
    rows = snap(waiting_sub(how))
    assert (rows[SUB].status, rows[SUB].background) == want
    assert same_everywhere(waiting_sub(how))[SUB][:2] == want


def test_the_waiting_subagent_is_idle_with_tests_under_its_parent_on_the_board():
    rows = snap(waiting_sub())
    parent = next(n for g in pj.live_board(rows) for n in g["runs"] if n["run_id"] == RUN)
    assert [(c["run_id"], c["status"], c["background"]) for c in parent["children"]] == [(SUB, "idle", "tests")]
    assert your_turn.your_turn(rows, T) == []  # its parent waits on it
    relevant = pj.StatusTracker(turns=False).feed(waiting_sub()).snapshot(T, relevant_only=True)
    assert relevant[SUB].background == "tests"  # the collector's own tracker sees it too


def test_its_own_notice_later_ends_it_or_it_goes_on_working_if_it_resumed():
    done = waiting_sub() + [bw.bg("bg.ended", TESTS_ITEM, 30, run=SUB, parent=RUN)]
    rows = snap(done)
    assert (rows[SUB].status, rows[SUB].background) == ("ended", None)
    assert [t.run_id for t in your_turn.your_turn(rows, T)] == [RUN]  # the parent is listed once the work ends
    resumed = done + [da._event("run.status", kind="claude-code", key=f"{SUB}:w", ts=ago(50), run=SUB,
                                data={"status": "working"}, source="claude.hook", parent=RUN, link="subagent")]
    assert snap(resumed)[SUB].status == "working"


@pytest.mark.parametrize("closer", ["stale", "cap", "exit"])
def test_staleness_the_cap_and_the_session_s_exit_still_close_it(closer):
    events, now = waiting_sub(), T
    if closer == "stale":
        now = T + timedelta(seconds=pj.STALE_IDLE_S)
    elif closer == "cap":
        now = T + timedelta(seconds=pj.BG_CAP_S)
        events = events + [da.usage(RUN, to_ts(now - timedelta(seconds=30)), 77)]  # (the parent stays fresh)
    else:
        events = events + [da.ended(RUN, ago(30))]
    rows = snap(events, now)
    assert rows[SUB].background is None and pj.background_of(rows[SUB]) is None


def stopped_tree(root, status):
    """bw.stopped_tree without the stop, plus the parent's notice for its background agent (`status`)."""
    rows = [bw.call(2, 2, bw.AGENT_ID, "Agent"), bw.launched(3, 3, bw.AGENT_ID, fx.AGENT, agent=True),
            bw.notice(4, 30, fx.AGENT, status=status)]
    bw.write_main(root, rows)
    sub = dict(isSidechain=True, agentId=fx.AGENT)
    fx.write_jsonl(fx.sub_path(root), [bw.call(101, 20, bw.SUB_BASH, **sub),
                                       bw.launched(102, 21, bw.SUB_BASH, bw.SUB_TASK, **sub),
                                       bw.end_turn(103, 22, **sub)])
    fx.write_meta(root)


@pytest.mark.parametrize("status, how, want", [("completed", "notice", "tests"), ("failed", "stop", None),
                                               ("killed", "stop", None), ("stopped", "stop", None)])
def test_the_adapter_tells_an_agent_s_completion_from_a_stop(tmp_path, status, how, want):
    """The case seen live: the subagent ends its turn waiting on its test run, and the parent's transcript gets a
    notice for the agent item. "completed" is a completion; any other status is a stop (the subagent's work goes with
    it). Read through the adapter and the store, in either feed order."""
    stopped_tree(tmp_path, status)
    s = Store(":memory:", bw.salt())
    ingest_once(bw.adapter(tmp_path), s, force_flush=True)
    events = list(s.iter_events())
    s.close()
    end = next(e for e in events if e["type"] == "bg.ended" and e["run_id"] == bw.main_run())
    assert (end["data"]["how"], end["data"]["agent_run"]) == (how, bw.sub_run())
    for feed in (events, list(reversed(events))):
        assert pj.StatusTracker().feed(feed).snapshot(bw.NOW)[bw.sub_run()].background == want


# --- the page and the status route agree ------------------------------------------------------------------------------------
@pytest.fixture
def store_with(tmp_path):
    """make(events) -> (store, collector) holding those events; every store is closed at teardown (even when the
    test fails)."""
    opened = []

    def make(events):
        s = Store(tmp_path / "events.sqlite3", bw.salt())
        opened.append(s)
        made = collector.Collector(s, {}, settings=wn.settings())
        made._store_batch(hook_ingest._Batch(events))
        return s, made

    yield make
    for s in opened:
        s.close()


def route_rows(made, now=T):
    parts = sr.collector_counts(made, made.tracker.snapshot(now, relevant_only=True), now)
    return dict(sr.ranked_rows(parts, []))


def page_turns(store, now=T):
    view = api.AgentsView(store.path, clock=lambda: now, local_tz=bw.timezone.utc, load_agents_settings=wn.settings,
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)
    return {t["run_id"]: t for t in api.attention(view, "full", now)["your_turn"]}, bw.page_backgrounds(
        api.live(view, "full", now))


def test_the_page_and_the_status_route_both_show_the_waiting_subagent(store_with):
    store, made = store_with(waiting_sub())
    turns, page = page_turns(store)
    route = route_rows(made)
    assert page[SUB] == ("idle", "tests") and (route[SUB]["status"], route[SUB]["background"]) == ("idle", "tests")
    assert RUN not in turns and route[RUN]["status"] == "idle"  # held, on both
    live = state_of(made.tracker.snapshot(T))
    made.rebuild()  # the collector's restart path
    assert state_of(made.tracker.snapshot(T)) == live


# --- wake-ups and monitors: the adapter ------------------------------------------------------------------------------------
WAKE_ID, WAKE_ID2, MON_ID = "toolu_01WakeEeeeeeeeeeeeeeeeeee", "toolu_01WakeFfffffffffffffffff", "toolu_01MonGgggggggggggggggggg"
MON_TASK = "bMONtask0099"
CANARY_REASON = "CANARY-REASON checking the deploy"
CANARY_MON_CMD = "tail -f CANARYPATH/app.log | grep CANARYKEYWORD"


def wake_call(n, t, tool_id=WAKE_ID, **args):
    data = {"delaySeconds": 1200, "prompt": bw.CANARY_PROMPT, "reason": CANARY_REASON}
    data.update(args)
    return fx.assistant(n, t, f"msg_01Wk{n:06d}", [{"type": "tool_use", "id": tool_id, "name": "ScheduleWakeup",
                                                     "input": data}], stop="tool_use")


def mon_call(n, t, **args):
    data = {"command": CANARY_MON_CMD, "description": bw.CANARY_DESC, "timeout_ms": 600_000}
    data.update(args)
    return fx.assistant(n, t, f"msg_01Mn{n:06d}", [{"type": "tool_use", "id": MON_ID, "name": "Monitor",
                                                     "input": data}], stop="tool_use")


def mon_started(n, t):
    rec = fx.tool_result(n, t, MON_ID)
    rec["toolUseResult"] = {"taskId": MON_TASK}
    return rec


def wait_events(root, records):
    bw.write_main(root, records)
    return bw.bg_events(bw.events_of(root))


def test_a_wake_up_starts_at_its_call_and_ends_at_the_session_s_next_prompt(tmp_path):
    meta = fx.envelope("user", 7, 7, message={"role": "user", "content": "a meta line"}, isMeta=True)
    found = wait_events(tmp_path, [wake_call(2, 2), fx.tool_result(3, 3, WAKE_ID), bw.end_turn(4, 4),
                                   bw.notice(5, 5, "bOTHERtask01"), meta, fx.user_prompt(8, 600)])
    assert [(e["type"], e["ts"]) for e in found] == [("bg.started", fx.at(2)), ("bg.ended", fx.at(600))]
    start, end = found
    assert start["data"] == {"item": start["data"]["item"], "label": "other", "wait": "wakeup", "limit_s": 1200}
    assert end["data"]["how"] == "notice"  # (its own result, a notice and a meta record are no next turn)


def test_another_call_s_result_with_text_beside_it_is_no_next_turn(tmp_path):
    both = fx.envelope("user", 5, 300, message={"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_01OtherResultLllllllllllll", "content": "ok"},
        {"type": "text", "text": "context a hook added"}]})
    found = wait_events(tmp_path, [wake_call(2, 2), fx.tool_result(3, 3, WAKE_ID), bw.end_turn(4, 4), both])
    assert [e["type"] for e in found] == ["bg.started"]


def test_a_late_result_of_a_replaced_wake_up_starts_nothing_again(tmp_path):
    found = wait_events(tmp_path, [wake_call(2, 2), wake_call(3, 40, WAKE_ID2, delaySeconds=90),
                                   fx.tool_result(4, 41, WAKE_ID2), fx.tool_result(5, 42, WAKE_ID)])
    assert [(e["type"], e["ts"]) for e in found] == [("bg.started", fx.at(2)), ("bg.ended", fx.at(40)),
                                                     ("bg.started", fx.at(40))]


@pytest.mark.parametrize("record", ["local command output", "local command caveat", "interrupt marker",
                                    "compaction summary"])
def test_a_record_that_starts_no_turn_does_not_end_a_wake_up(tmp_path, record):
    text = {"local command output": "<local-command-stdout>Total cost: $0.10</local-command-stdout>",
            "local command caveat": "<local-command-caveat>Caveat: the messages below</local-command-caveat>",
            "interrupt marker": "[Request interrupted by user]",
            "compaction summary": "This session is being continued from a previous conversation."}[record]
    extra = {"isCompactSummary": True} if record == "compaction summary" else {}
    rec = fx.envelope("user", 5, 300, message={"role": "user", "content": text}, **extra)
    found = wait_events(tmp_path, [wake_call(2, 2), fx.tool_result(3, 3, WAKE_ID), bw.end_turn(4, 4), rec])
    assert [e["type"] for e in found] == ["bg.started"]
    found = wait_events(tmp_path, [wake_call(2, 2), fx.tool_result(3, 3, WAKE_ID), bw.end_turn(4, 4), rec,
                                   fx.user_prompt(6, 600)])
    assert [(e["type"], e["ts"]) for e in found] == [("bg.started", fx.at(2)), ("bg.ended", fx.at(600))]


def test_an_open_wake_up_survives_a_poll_boundary_and_the_next_prompt_ends_it(tmp_path):
    """A wake-up in one poll, the next prompt in a later one, read by a NEW adapter: only the cursor knows the wait."""
    s = Store(":memory:", bw.salt())
    try:
        bw.write_main(tmp_path, [wake_call(2, 2), fx.tool_result(3, 3, WAKE_ID), bw.end_turn(4, 4)])
        ingest_once(bw.adapter(tmp_path), s, force_flush=True)
        fx.append_jsonl(fx.main_path(tmp_path), [fx.user_prompt(5, 600)])
        ingest_once(bw.adapter(tmp_path), s, force_flush=True)
        found = [(e["type"], e["ts"]) for e in s.iter_events() if e["type"] in pj.BG_TYPES]
        assert found == [("bg.started", fx.at(2)), ("bg.ended", fx.at(600))]
    finally:
        s.close()


def test_stop_ends_the_wake_up_and_a_new_one_replaces_the_old(tmp_path):
    found = wait_events(tmp_path, [wake_call(2, 2), fx.tool_result(3, 3, WAKE_ID),
                                   wake_call(4, 40, WAKE_ID2, delaySeconds=90), fx.tool_result(5, 41, WAKE_ID2),
                                   wake_call(6, 80, "toolu_01WakeHhhhhhhhhhhhhhhhhh", stop=True)])
    kinds = [(e["type"], e["ts"], e["data"].get("how"), e["data"].get("limit_s")) for e in found]
    assert kinds == [("bg.started", fx.at(2), None, 1200), ("bg.ended", fx.at(40), "notice", None),
                     ("bg.started", fx.at(40), None, 90), ("bg.ended", fx.at(80), "stop", None)]


def test_a_failed_wake_up_or_monitor_call_ends_at_its_result(tmp_path):
    found = wait_events(tmp_path, [wake_call(2, 2), fx.tool_result(3, 3, WAKE_ID, is_error=True),
                                   mon_call(4, 4), fx.tool_result(5, 5, MON_ID, is_error=True)])
    assert [(e["type"], e["data"].get("how")) for e in found] == [("bg.started", None), ("bg.ended", "error")] * 2


@pytest.mark.parametrize("ending", ["notice by tool use id", "notice by task id", "stop", "running notice"])
def test_a_monitor_holds_until_its_notice_or_a_stop(tmp_path, ending):
    tail = {"notice by tool use id": [bw.notice(4, 300, "bUNKNOWN0001", MON_ID, status="timeout")],
            "notice by task id": [bw.notice(4, 300, MON_TASK, status="completed")],
            "stop": [fx.assistant(4, 300, "msg_01MonStop04", [{"type": "tool_use", "id": "toolu_01StopMonIiiiiiiiiiiii",
                                                              "name": "TaskStop", "input": {"task_id": MON_TASK}}],
                                  stop="tool_use")],
            "running notice": [bw.notice(4, 300, MON_TASK, status="running")]}[ending]
    found = wait_events(tmp_path, [mon_call(2, 2), mon_started(3, 3)] + tail)
    assert found[0]["data"]["wait"] == "monitor" and found[0]["data"]["limit_s"] == 600
    if ending == "running notice":
        assert [e["type"] for e in found] == ["bg.started"]  # an event line of a running monitor ends nothing
    else:
        assert [(e["type"], e["ts"]) for e in found] == [("bg.started", fx.at(2)), ("bg.ended", fx.at(300))]
        assert found[1]["data"]["how"] == ("stop" if ending == "stop" else "notice")


@pytest.mark.parametrize("name, args, want", [
    ("ScheduleWakeup", {"delaySeconds": 1200}, 1200), ("ScheduleWakeup", {"delaySeconds": 5}, 60),
    ("ScheduleWakeup", {"delaySeconds": 99999}, 3600), ("ScheduleWakeup", {}, 3600),
    ("ScheduleWakeup", {"delaySeconds": "600"}, 3600), ("ScheduleWakeup", {"delaySeconds": True}, 3600),
    ("ScheduleWakeup", {"delaySeconds": float("nan")}, 3600), ("ScheduleWakeup", {"delaySeconds": 90.6}, 90),
    ("Monitor", {"timeout_ms": 600_000}, 600), ("Monitor", {}, 300), ("Monitor", {"timeout_ms": 3_600_000}, 1800),
    ("Monitor", {"timeout_ms": 10}, 1), ("Monitor", {"timeout_ms": 1500}, 2), ("Monitor", {"timeout_ms": None}, 300),
    ("Monitor", {"timeout_ms": float("inf")}, 300),
    ("Monitor", {"persistent": True, "timeout_ms": 600_000}, 6 * 3600), ("Monitor", {"persistent": "yes"}, 300),
    ("Monitor", {"persistent": 1, "timeout_ms": 600_000}, 600), ("ScheduleWakeup", {"persistent": True}, 3600),
])
def test_the_own_limit_is_read_as_a_number_only_and_clamped(name, args, want):
    assert ct.wait_limit_s(name, args) == want


def test_no_prompt_reason_command_or_id_of_a_wait_reaches_the_store_or_any_answer(tmp_path):
    """BG's privacy marker test, for the new path: the wake-up's prompt and reason, the monitor's command and
    description, and every id stay out of the store (events, cursors) and the answers."""
    root = tmp_path / "claude"
    bw.write_main(root, [wake_call(2, 2), fx.tool_result(3, 3, WAKE_ID), mon_call(4, 4), mon_started(5, 5),
                         bw.end_turn(6, 6)])
    s = Store(tmp_path / "events.sqlite3", bw.salt())
    ingest_once(bw.adapter(root), s, force_flush=True)
    stored = [e for e in s.iter_events() if e["type"] in pj.BG_TYPES]
    assert {e["data"].get("wait") for e in stored if e["type"] == "bg.started"} == {"wakeup", "monitor"}
    s.close()
    text = bw.all_store_text(tmp_path / "events.sqlite3")
    assert '"bg_waits"' in text  # the cursor holds the open waits...
    canaries = (bw.CANARY_PROMPT, CANARY_REASON, CANARY_MON_CMD, "CANARYPATH", "CANARYKEYWORD", bw.CANARY_DESC,
                MON_TASK)
    for canary in canaries:  # ...and nothing of what the calls said, nor the monitor's task id
        assert canary not in text, canary
    for raw in (WAKE_ID, MON_ID):  # the calls' ids stay out of the BG events (a tool.started keeps its own, as before)
        assert all(raw not in json.dumps(e) for e in stored)
    with Store(tmp_path / "events.sqlite3", bw.salt()) as again:
        made = collector.Collector(again, {}, settings=wn.settings())
        made.rebuild()
        blob = json.dumps([route_rows(made, bw.NOW), page_turns(again, bw.NOW)[0]])
    for canary in canaries:
        assert canary not in blob, canary


def test_a_planted_wait_in_the_cursor_is_dropped_when_read_back():
    state = ct._FileState.from_extra({"bg_waits": {"h:0123456789abcdef": "wakeup", "h:fedcba9876543210": "sleep 9",
                                                   "toolu_raw": "monitor"}})
    assert state.bg_waits == {"h:0123456789abcdef": "wakeup"}
    assert state.to_extra()["bg_waits"] == {"h:0123456789abcdef": "wakeup"}


def test_the_schema_takes_only_a_fixed_wait_and_a_bounded_limit():
    for bad in ({"wait": "sleep"}, {"limit_s": -1}, {"limit_s": 6 * 3600 + 1}, {"limit_s": "600"}):
        with pytest.raises(schema.SchemaError):
            da._event("bg.started", kind="claude-code", key=WAKE_ITEM, ts=ago(10), run=RUN, source="claude.transcript",
                      data={"item": WAKE_ITEM, "label": "other", **bad})
    assert pj.WAIT_KINDS == schema.BG_WAIT == {ct.WAIT_WAKEUP, ct.WAIT_MONITOR}
    assert pj.MAX_WAIT_LIMIT_S == 6 * 3600
    assert pj.WAIT_MARGIN_S == 300  # (decision: 5 min past the wait's own time)


@pytest.mark.parametrize("field", ["taskId", "backgroundTaskId"])
def test_a_late_monitor_result_after_its_end_starts_nothing_again(tmp_path, field):
    """A monitor that ends (its notice by tool use id) before its result is written: the result, which names its
    task (by either field), does not start it a second time."""
    late = fx.tool_result(4, 4, MON_ID)
    late["toolUseResult"] = {field: MON_TASK}
    found = wait_events(tmp_path, [mon_call(2, 2), bw.notice(3, 3, "bUNKNOWN0002", MON_ID, status="completed"), late])
    assert [e["type"] for e in found] == ["bg.started", "bg.ended"]


# --- wake-ups and monitors: the projection -------------------------------------------------------------------------------
def wait_start(item, seconds, kind="wakeup", limit=600, run=RUN, parent=None):
    return da._event("bg.started", kind="claude-code", key=item, ts=ago(seconds), run=run, source="claude.transcript",
                     data={"item": item, "label": "other", "wait": kind, "limit_s": limit}, parent=parent,
                     link="subagent" if parent else None)


def listed(events, now=T):
    return [t.run_id for t in your_turn.your_turn(snap(events, now), now)]


@pytest.mark.parametrize("kind", ["wakeup", "monitor"])
def test_a_wait_keeps_the_run_out_of_your_turn_until_it_ends(kind):
    events = bw.idle_run() + [wait_start(WAKE_ITEM, 100, kind)]
    row = snap(events)[RUN]
    assert (row.status, row.background) == ("idle", "other") and listed(events) == []
    assert listed(events + [bw.bg("bg.ended", WAKE_ITEM, 20, None)]) == [RUN]


@pytest.mark.parametrize("kind", ["wakeup", "monitor"])
def test_a_wait_closes_by_itself_at_its_own_time_plus_the_margin(kind):
    events = bw.idle_run() + [wait_start(WAKE_ITEM, 100, kind, limit=600)]
    due = T + timedelta(seconds=600 + pj.WAIT_MARGIN_S - 100)
    assert snap(events, due - timedelta(seconds=1))[RUN].background == "other"
    assert snap(events, due)[RUN].background is None
    assert [t.run_id for t in your_turn.your_turn(snap(events, due), due)] == [RUN]


def test_the_earliest_start_sets_the_own_time_whatever_the_order():
    later = da._event("bg.started", kind="claude-code", key=WAKE_ITEM, ts=ago(50), run=RUN, source="claude.transcript",
                      data={"item": WAKE_ITEM, "label": "other", "wait": "wakeup", "limit_s": 3600})
    twin = da._event("bg.started", kind="claude-code", key=WAKE_ITEM + "x", ts=ago(100), run=RUN,
                     source="claude.transcript", data={"item": WAKE_ITEM, "label": "other", "wait": "wakeup",
                                                       "limit_s": 900})
    events = bw.idle_run() + [later, wait_start(WAKE_ITEM, 100, limit=600), twin]
    due = T + timedelta(seconds=600 + pj.WAIT_MARGIN_S - 100)  # the earliest start, and the smaller limit on its tie
    for feed in (events, list(reversed(events))):
        assert snap(feed, due - timedelta(seconds=1))[RUN].background == "other"
        assert snap(feed, due)[RUN].background is None


def test_a_command_or_agent_item_has_no_own_time():
    events = bw.idle_run() + [bw.bg("bg.started", TESTS_ITEM, 100)]
    assert pj.StatusTracker().feed(events)._runs[RUN].bg_due == {TESTS_ITEM: [ago(100), "", False]}
    fresh = events + [da.status(RUN, to_ts(T + timedelta(seconds=7200)), "idle")]  # (kept fresh, not stale)
    assert snap(fresh, T + timedelta(seconds=7200 + 60))[RUN].background == "tests"  # only the cap closes it


@pytest.mark.parametrize("kind", ["wakeup", "monitor"])
def test_a_subagent_s_wait_holds_its_parent(kind):
    events = bw.idle_run() + [da.started(SUB, ago(500), parent=RUN, link="subagent"), da.usage(SUB, ago(400), 3, parent=RUN),
                              wait_start(WAKE_ITEM, 300, kind, run=SUB, parent=RUN), da.ended(SUB, ago(280), parent=RUN)]
    rows = snap(events)
    assert (rows[SUB].status, rows[SUB].background) == ("idle", "other") and listed(events) == []
    due = T + timedelta(seconds=600 + pj.WAIT_MARGIN_S - 300)
    assert listed(events, due) == [RUN]  # its own time closed it


def test_a_session_s_exit_closes_a_subagent_s_wait():
    events = bw.idle_run() + [da.started(SUB, ago(500), parent=RUN, link="subagent"),
                              wait_start(WAKE_ITEM, 300, run=SUB, parent=RUN), da.ended(SUB, ago(280), parent=RUN),
                              da.ended(RUN, ago(30))]
    assert snap(events)[SUB].background is None



def test_a_session_s_exit_closes_a_subagent_s_work_with_a_wait_started_later_that_is_past_its_own_time():
    """A test run from before the session's exit and a wake-up from after it (a resumed session) that is past its own
    time: both closed, so the subagent is not held idle."""
    events = bw.idle_run() + [da.started(SUB, ago(5000), parent=RUN, link="subagent"),
                              bw.bg("bg.started", TESTS_ITEM, 3000, run=SUB, parent=RUN), da.ended(SUB, ago(2900), parent=RUN),
                              da.ended(RUN, ago(2500)), wait_start(WAKE_ITEM, 2000, limit=60, run=SUB, parent=RUN)]
    assert snap(events)[SUB].background is None


# --- Your turn: when the held-back work ended -----------------------------------------------------------------------------
def turn_of(events, now=T):
    found = your_turn.your_turn(snap(events, now), now)
    return next(((t.work_ended_at, t.work_label) for t in found if t.run_id == RUN), "not listed")


def test_a_held_back_turn_gets_the_work_s_end_and_a_turn_with_nothing_open_gets_none():
    assert turn_of(bw.idle_run()) == (None, None)
    held = bw.idle_run() + [bw.bg("bg.started", bw.H1, 100), bw.bg("bg.ended", bw.H1, 20)]
    assert turn_of(held) == (ago(20), "tests")
    before = bw.idle_run() + [bw.bg("bg.started", bw.H1, 300), bw.bg("bg.ended", bw.H1, 200)]  # done before the end
    assert turn_of(before) == (None, None)


def test_with_several_items_the_newest_end_is_used_and_tests_win_a_tie():
    events = bw.idle_run() + [bw.bg("bg.started", bw.H1, 100), bw.bg("bg.ended", bw.H1, 40),
                              bw.bg("bg.started", bw.H2, 100, "other"), bw.bg("bg.ended", bw.H2, 20)]
    assert turn_of(events) == (ago(20), "other")
    tie = bw.idle_run() + [bw.bg("bg.started", bw.H1, 100, "other"), bw.bg("bg.ended", bw.H1, 20),
                           bw.bg("bg.started", bw.H2, 100), bw.bg("bg.ended", bw.H2, 20)]
    assert turn_of(tie) == (ago(20), "tests")


def test_a_close_by_the_cap_or_the_own_time_counts_at_that_time():
    events = bw.idle_run(end=600) + [wait_start(WAKE_ITEM, 700, limit=60)]
    assert turn_of(events) == (ago(700 - 60 - pj.WAIT_MARGIN_S), "other")  # its own time
    capped = bw.idle_run(end=600) + [bw.bg("bg.started", bw.H1, pj.BG_CAP_S + 100)]
    fresh = capped + [da.status(RUN, ago(30), "idle")]  # (a fresh idle observation keeps it from going stale)
    assert turn_of(fresh) == (ago(100), "tests")  # its cap
    fired = bw.idle_run(end=600) + [wait_start(MON_ITEM, 1000, "monitor", limit=600),
                                    bw.bg("bg.ended", MON_ITEM, 400, None)]
    assert turn_of(fired) == (ago(400), "other")  # the earliest of its own end (400 s ago) and its own time (100 s ago)


def test_a_stopped_subagent_s_work_counts_at_the_stop():
    """The parent stops the subagent (TaskStop): its test run closed then, so that is when the held-back work ended."""
    assert turn_of(bw.sub_events() + [agent_end(30, "stop")]) == (ago(30), "tests")


def test_a_subagent_s_item_counts_for_its_parent():
    done = waiting_sub() + [bw.bg("bg.ended", TESTS_ITEM, 30, run=SUB, parent=RUN)]
    assert turn_of(done) == (ago(30), "tests")  # the subagent's test run, not the agent item's earlier close


def test_restart_and_refold_give_the_same_work_end(store_with):
    done = waiting_sub() + [bw.bg("bg.ended", TESTS_ITEM, 30, run=SUB, parent=RUN)]
    want = turn_of(done)
    assert turn_of(list(reversed(done))) == want
    store, made = store_with(done)
    made.rebuild()
    turns, _page = page_turns(store)
    assert (turns[RUN]["work_ended_at"], turns[RUN]["work_label"]) == want


def test_the_page_and_the_status_route_serve_the_same_work_end_and_the_alert_keys_on_the_turn_end(store_with):
    done = waiting_sub() + [bw.bg("bg.ended", TESTS_ITEM, 30, run=SUB, parent=RUN)]
    store, made = store_with(done + bw.idle_run(bw.OTHER_RUN, 40))
    turns, _page = page_turns(store)
    route = route_rows(made)
    assert (turns[RUN]["work_ended_at"], turns[RUN]["work_label"]) == (ago(30), "tests")
    assert (route[RUN]["status"], route[RUN]["work_ended_at"], route[RUN]["work_label"]) == ("your_turn", ago(30),
                                                                                             "tests")
    assert (turns[bw.OTHER_RUN]["work_ended_at"], route[bw.OTHER_RUN]["work_ended_at"]) == (None, None)
    assert all((row["work_ended_at"], row["work_label"]) == (None, None) for r, row in route.items()
               if row["status"] != "your_turn")
    assert turns[RUN]["ended_at"] == ago(60)  # the turn end, unchanged
    alert = next(a for a in api.attention(api.AgentsView(store.path, clock=lambda: T, local_tz=bw.timezone.utc,
                                                         load_agents_settings=wn.settings,
                                                         catch_up_runner=api.run_inline,
                                                         shadow_runner=api.run_inline), "full", T)["alerts"]
                 if a.get("run_id") == RUN)
    from core.agents import alerts
    want = alerts.alert_id(RUN, turns[RUN]["ended_at"], "finished")  # keyed on ended_at as before
    assert (alert["alert_id"], alert["raised_at"]) == (want, turns[RUN]["ended_at"])


@pytest.mark.parametrize("at, label, want", [
    (ago(5), "tests", (ago(5), "tests")), (ago(5), "other", (ago(5), "other")), (ago(5), "agent", (None, None)),
    (ago(5), None, (None, None)), ("yesterday", "tests", (None, None)), (None, "tests", (None, None)),
    (12, "tests", (None, None)),
])
def test_a_planted_work_end_is_served_as_null_by_both_answers(at, label, want):
    assert tuple(your_turn.served_work(at, label).values()) == want
    c = sr.Candidate("r", "x", "claude", "your_turn", None, 1.0, work=(at, label))
    assert tuple(sr.served_work(c).values()) == want
    assert tuple(sr.served_work(c._replace(status="idle")).values()) == (None, None)


# --- the JSON row the editor panel mod sees (tools/agents_status.py --list --json) -------------------------------------------
def tool_row(**over):
    base = {"label": "Atlas", "kind": "claude", "status": "your_turn", "minutes": 1, "reason": None, "ref": 0,
            "parent": None, "background": None, "eta": None, "work_ended_at": ago(30), "work_label": "tests", "family": None}
    return {**base, **over}


def test_the_tool_keeps_the_work_end_the_route_serves(store_with):
    store, made = store_with(waiting_sub() + [bw.bg("bg.ended", TESTS_ITEM, 30, run=SUB, parent=RUN)])
    rows = [dict(row, ref=i, parent=None) for i, row in enumerate(route_rows(made).values())]
    assert rows and all(tool.clean_agent(row, i) == row for i, row in enumerate(rows))
    assert {(r["work_ended_at"], r["work_label"]) for r in rows if r["status"] == "your_turn"} == {(ago(30), "tests")}
    assert tool.clean_agent(tool_row(), 0) == tool_row()
    assert tool.clean_agent(tool_row(work_label="other"), 0) == tool_row(work_label="other")
    none = tool_row(work_ended_at=None, work_label=None)
    assert tool.clean_agent(none, 0) == none
    old = dict(none)
    del old["work_ended_at"], old["work_label"]  # a collector from before the fields
    assert tool.clean_agent(old, 0) == none
    assert tool.WORK_LABELS == pj.BG_LABELS and "work_ended_at" in tool.ROW_KEYS


@pytest.mark.parametrize("over", [
    {"work_label": None, "family": None}, {"work_ended_at": None}, {"work_label": "agent"}, {"work_ended_at": "10:08"},
    {"work_ended_at": 12}, {"status": "idle"}, {"status": "working"}])
def test_the_tool_drops_a_row_with_a_bad_work_end(over):
    assert tool.clean_agent(tool_row(**over), 0) is None
    half = tool_row()
    del half["work_label"]  # one key without the other: not an older collector
    assert tool.clean_agent(half, 0) is None


# --- the open-call rule ------------------------------------------------------------------------------------------------------
CALL = "toolu_01OpenCallJjjjjjjjjjjjjjj"


def hook_status(run, seconds, value, reason=None, waiting=None):
    data = {"status": value}
    if reason:
        data["reason"] = reason
    if waiting:
        data["waiting_for"] = waiting
    return schema.build_event("run.status", agent_kind="claude-code", native_key=f"{run}:{seconds}:{value}",
                              ts=ago(seconds), observed_ts=ago(seconds), run_id=run, data=data,
                              source_kind=hook_ingest.SOURCE_KIND, adapter_version=hook_ingest.ADAPTER_VERSION,
                              attribution="path", auth=hook_ingest.AUTH)


def in_a_call(call_at=400, *, observed=True):
    """A session that worked, then started a foreground tool call `call_at` s ago (its newest record)."""
    out = [da.started(RUN, ago(3600), project=wn.ATLAS)]
    if observed:
        out.append(da.status(RUN, ago(900), "working"))
    return out + [da.prompted(RUN, ago(880)), da.usage(RUN, ago(call_at), 1),
                  da.tool_started(RUN, ago(call_at), "Bash", CALL)]


@pytest.mark.parametrize("idle", ["session start", "registry"])
def test_an_idle_that_is_no_turn_end_after_the_call_still_shows_working_until_the_result(idle):
    late = hook_status(RUN, 300, "idle", reason="resume") if idle == "session start" else da.status(RUN, ago(300), "idle")
    events = in_a_call() + [late]
    row = snap(events)[RUN]
    assert (row.status, row.open_call, row.since) == ("working", ago(400), ago(400))
    assert listed(events) == []  # in a tool call: not finished
    back = snap(events + [da.tool_ended(RUN, ago(10), CALL)])[RUN]
    # today's rules again: the result is newer, recent activity, which outranks the registry's idle (A3b) but never a
    # hook's
    assert (back.status, back.open_call) == ("idle" if idle == "session start" else "working", None)


def test_a_stop_before_the_call_does_not_turn_it_idle_and_a_stop_after_it_does():
    before = in_a_call()[:-2] + [hook_status(RUN, 500, "idle")] + in_a_call()[-2:]
    assert snap(before)[RUN].status == "working"
    after = in_a_call() + [hook_status(RUN, 300, "idle")]
    assert (snap(after)[RUN].status, snap(after)[RUN].open_call) == ("idle", None)
    ended = in_a_call() + [da.turn_ended(RUN, ago(300))]  # a transcript turn end after the call
    assert snap(ended)[RUN].open_call is None
    quiet = in_a_call(observed=False) + [da.turn_ended(RUN, ago(300))]  # transcript only: no observation decides it
    assert (snap(quiet)[RUN].status, snap(quiet)[RUN].open_call) == ("unknown", None)


def test_past_the_cap_it_falls_back_to_today_s_rules():
    events = in_a_call() + [hook_status(RUN, 300, "idle", reason="resume")]
    later = T + timedelta(seconds=pj.OPEN_CALL_CAP_S - 400 + 1)
    assert (snap(events, later)[RUN].status, snap(events, later)[RUN].open_call) == ("idle", None)
    assert pj.OPEN_CALL_CAP_S == 12 * 60  # Bash's 10 min foreground limit plus 2 min


def test_a_permission_prompt_mid_call_shows_waiting():
    events = in_a_call() + [hook_status(RUN, 390, "waiting_approval", waiting="permission prompt")]
    row = snap(events)[RUN]
    assert (row.status, row.open_call) == ("waiting_approval", None)
    assert [i["run_id"] for i in pj.needs_attention({RUN: row}, T)] == [RUN]


@pytest.mark.parametrize("tool", sorted(pj.USER_WAIT_TOOLS))
def test_a_call_that_waits_on_the_user_is_no_work(tool):
    """A question or the plan's approval waits on the user: the run is not "working" because of it."""
    events = in_a_call()[:-1] + [da.tool_started(RUN, ago(400), tool, CALL), da.status(RUN, ago(300), "idle")]
    assert (snap(events)[RUN].status, snap(events)[RUN].open_call) == ("idle", None)
    assert pj.USER_WAIT_TOOLS <= schema.BUILTIN_TOOLS


@pytest.mark.parametrize("how, working", [("stop", False), ("error", False), (None, False), ("notice", True)])
def test_a_subagent_stopped_by_its_parent_mid_call_is_not_working(how, working):
    """A subagent's transcript ends on a call with no result when its parent stops it (TaskStop): the parent's stop of
    its item after the call ends the rule; a completion is no stop (the rule holds, as for any run)."""
    events = [da.started(SUB, ago(3600), parent=RUN, link="subagent"), da.usage(SUB, ago(400), 1, parent=RUN),
              da.tool_started(SUB, ago(400), "Bash", CALL, parent=RUN), agent_end(300, how)]
    for feed in (events, list(reversed(events))):
        row = snap(feed)[SUB]
        assert (row.status == "working", row.open_call is not None) == (working, working)
    before = events[:-1] + [agent_end(500, how)]  # a stop BEFORE the call (its own earlier run): the rule holds
    assert snap(before)[SUB].status == "working"


def test_a_run_s_end_is_unchanged():
    events = in_a_call() + [da.ended(RUN, ago(300))]
    assert snap(events)[RUN].status == "ended"


def test_a_transcript_only_run_in_a_long_call_is_working_and_on_the_relevant_rows():
    events = in_a_call(observed=False)
    assert snap(events)[RUN].status == "working"
    assert pj.StatusTracker(turns=False).feed(events).snapshot(T, relevant_only=True)[RUN].status == "working"


def test_one_of_several_parallel_calls_still_open_counts_and_the_last_result_ends_it():
    other = "toolu_01OpenCallKkkkkkkkkkkkkk"
    events = in_a_call() + [da.tool_started(RUN, ago(400), "Read", other), da.tool_ended(RUN, ago(398), other),
                            hook_status(RUN, 300, "idle", reason="startup")]
    assert snap(events)[RUN].status == "working"
    assert snap(events + [da.tool_ended(RUN, ago(10), CALL)])[RUN].open_call is None


def test_a_hook_s_copy_of_the_call_keeps_the_earliest_start_in_any_order():
    hook_copy = schema.build_event("tool.started", agent_kind="claude-code", native_key="hook-copy", ts=ago(395),
                                   observed_ts=ago(395), run_id=RUN, data={"tool_use_id": CALL, "tool": "Bash"},
                                   source_kind=hook_ingest.SOURCE_KIND, adapter_version=hook_ingest.ADAPTER_VERSION,
                                   attribution="path", auth=hook_ingest.AUTH)
    events = in_a_call() + [hook_copy, hook_status(RUN, 300, "idle", reason="resume")]
    for feed in (events, list(reversed(events))):
        assert (snap(feed)[RUN].open_call, snap(feed)[RUN].since) == (ago(400), ago(400))


def test_many_finished_calls_never_push_out_the_open_one():
    events = in_a_call()[:-1]
    for i in range(pj.MAX_CALLS * 3):
        use = f"toolu_01Many{i:016d}"
        events += [da.tool_started(RUN, ago(500 - i), "Read", use), da.tool_ended(RUN, ago(500 - i), use)]
    events += [da.tool_started(RUN, ago(300), "Bash", CALL), hook_status(RUN, 200, "idle", reason="resume")]
    tracker = pj.StatusTracker().feed(events)
    assert len(tracker._runs[RUN].calls) <= pj.MAX_CALLS and len(tracker._runs[RUN].call_ends) <= 2 * pj.MAX_CALLS
    assert tracker.snapshot(T)[RUN].open_call == ago(300)


def test_restart_refold_and_order_give_the_same_answer_and_the_board_and_the_route_agree(store_with):
    events = in_a_call() + [hook_status(RUN, 300, "idle", reason="resume")]
    want = state_of(snap(events))
    assert state_of(snap(list(reversed(events)))) == want
    store, made = store_with(events)
    _turns, page = page_turns(store)
    assert page[RUN] == ("working", None) and route_rows(made)[RUN]["status"] == "working"
    made.rebuild()
    assert state_of(made.tracker.snapshot(T))[RUN] == want[RUN]


def test_the_soft_idle_reasons_are_the_session_start_hook_s():
    assert pj.SOFT_IDLE_REASONS == hook_ingest.SESSION_START_STATUS


# --- fix round: a completion's grace (review finding 1), 1.9.0 ends (finding 2), a wake-up's next turn (finding 4) ----------
def finished_sub(label="tests", done=270, extra=(), parent_end=60):
    """A parent idle after its turn (60 s ago); a subagent that started a background item, ended, and got its parent's
    completion `done` s ago, with nothing of its own after it (unless `extra`)."""
    return bw.idle_run(end=parent_end) + [da.started(SUB, ago(500), parent=RUN, link="subagent"),
                            da.usage(SUB, ago(400), 3, parent=RUN),
                            bw.bg("bg.started", TESTS_ITEM, 300, label, run=SUB, parent=RUN),
                            da.ended(SUB, ago(280), parent=RUN), agent_end(done), *extra]


def at(seconds):
    return T + timedelta(seconds=seconds)


@pytest.mark.parametrize("label, served", [("tests", "tests"), ("other", "other"), ("agent", "other")])
def test_a_finished_subagent_s_open_item_holds_its_parent_only_within_the_grace(label, served):
    events = finished_sub(label)
    grace = pj.COMPLETION_GRACE_S[label]
    end = grace - 270  # seconds from T to the grace's end
    for feed in (events, list(reversed(events))):
        assert snap(feed, at(end - 1))[SUB].background == served and listed(feed, at(end - 1)) == []
        assert snap(feed, at(end))[SUB].background is None
        assert turn_of(feed, at(end)) == (to_ts(at(end)), served)  # the grace's end is when the work ended
    assert pj.COMPLETION_GRACE_S == {"tests": 3600.0, "other": 600.0, "agent": 600.0}


def test_a_resumed_subagent_has_no_grace_until_its_next_completion():
    resumed = finished_sub(extra=[da.usage(SUB, ago(150), 4, parent=RUN), da.turn_ended(SUB, ago(140))])
    first_end = pj.COMPLETION_GRACE_S["tests"] - 270
    assert snap(resumed, at(first_end))[SUB].bg_grace == ""  # it did something after the completion: resumed
    again = resumed + [agent_end(50)]  # its next completion starts a new grace
    row = snap(again, at(first_end))[SUB]
    assert row.bg_grace == ago(50) and row.background == "tests"
    second_end = pj.COMPLETION_GRACE_S["tests"] - 50
    assert snap(again, at(second_end))[SUB].background is None
    assert turn_of(again, at(second_end)) == (to_ts(at(second_end)), "tests")


def test_the_parent_s_later_turns_are_held_only_within_the_grace():
    """A finished subagent's leftover item (a server, say) holds the parent's LATER turns too, but only until the grace
    ends: then the parent's newest turn is Your turn."""
    later = [da.prompted(RUN, ago(250)), da.status(RUN, ago(240), "working"), da.usage(RUN, ago(200), 2),
             da.turn_ended(RUN, ago(100)), da.status(RUN, ago(98), "idle")]
    events = finished_sub("other", parent_end=600) + later  # (completed 270 s ago, before the later turn)
    end = pj.COMPLETION_GRACE_S["other"] - 270
    assert listed(events) == [] and listed(events, at(end - 1)) == []
    found = your_turn.your_turn(snap(events, at(end)), at(end))
    assert [(t.run_id, t.ended_at, t.work_ended_at) for t in found] == [(RUN, ago(100), to_ts(at(end)))]


def test_a_stop_still_closes_at_once_and_wins_over_the_grace():
    events = finished_sub() + [agent_end(30, "stop")]
    assert snap(events)[SUB].background is None and snap(events)[SUB].bg_grace == ""
    assert turn_of(events) == (ago(30), "tests")


def test_a_wait_keeps_its_own_time_not_the_grace():
    events = bw.idle_run() + [da.started(SUB, ago(500), parent=RUN, link="subagent"),
                              wait_start(MON_ITEM, 300, "monitor", limit=1800, run=SUB, parent=RUN),
                              da.ended(SUB, ago(280), parent=RUN), agent_end(270)]
    past_grace = at(pj.COMPLETION_GRACE_S["other"])
    assert snap(events, past_grace)[SUB].background == "other"  # its own time (1800 + 300 s) is later
    own = at(1800 + pj.WAIT_MARGIN_S - 300)
    assert snap(events, own)[SUB].background is None


@pytest.mark.parametrize("ago_s, open_", [(7200, False), (600, True)])
def test_a_refold_of_ends_stored_by_1_9_0_reopens_an_item_for_at_most_the_grace(store_with, ago_s, open_):
    """Adapter 1.9.0 already stored ends with how "notice": a refold after the upgrade reads them as completions. An
    item whose completion is older than its grace stays closed; a recent one is held only for the rest of the grace."""
    events = finished_sub()
    now = at(ago_s - 270)  # the same events, seen `ago_s` s after the completion
    store, made = store_with(events)
    made.rebuild()  # the refold: a new tracker from the stored events
    got = made.tracker.snapshot(now)[SUB]
    assert (got.background == "tests") is open_
    assert state_of(snap(events, now)) == state_of(made.tracker.snapshot(now))


@pytest.mark.parametrize("source, ends", [("schedule_wakeup", True), ("user", True), (None, True), ("sdk", True),
                                          ("system", False), ("poll_event", False)])
def test_a_wake_up_ends_at_the_next_turn_start_whatever_the_order(source, ends):
    events = bw.idle_run() + [wait_start(WAKE_ITEM, 50, limit=3600), da.prompted(RUN, ago(20), source)]
    for feed in (events, list(reversed(events))):
        assert (snap(feed)[RUN].background is None) is ends
    if ends:
        assert turn_of(events + [da.turn_ended(RUN, ago(10)), da.status(RUN, ago(9), "idle")]) == (None, None)


def test_a_turn_before_the_wake_up_or_a_monitor_across_turns_is_not_ended():
    before = bw.idle_run() + [da.prompted(RUN, ago(80)), wait_start(WAKE_ITEM, 50, limit=3600)]
    assert snap(before)[RUN].background == "other"
    monitor = bw.idle_run() + [wait_start(MON_ITEM, 50, "monitor", limit=1800), da.prompted(RUN, ago(20))]
    assert snap(monitor)[RUN].background == "other"  # a monitor runs across turns: its notice ends it


def test_a_wake_up_s_next_turn_counts_as_its_end_for_the_work_end():
    events = bw.idle_run(end=600) + [wait_start(WAKE_ITEM, 590, limit=3600),
                                     da.prompted(RUN, ago(300), "schedule_wakeup")]
    rows = snap(events)
    assert (rows[RUN].background, rows[RUN].bg_closed) == (None, ((ago(590), ago(300), "other"),))


def test_an_item_started_after_the_completion_gets_no_grace_and_the_estimate_skips_the_closed_one():
    """Starting an item after its completion is the subagent's own doing: that item gets no grace, and once the older
    test run's grace ends, the open test run the estimate reads is the newer one."""
    events = finished_sub(extra=[bw.bg("bg.started", bw.H2, 100, run=SUB, parent=RUN)])
    past = at(pj.COMPLETION_GRACE_S["tests"] - 270)
    row = snap(events, past)[SUB]
    assert (row.background, row.bg_tests_since) == ("tests", ago(100))
    assert snap(events, past - timedelta(seconds=1))[SUB].bg_tests_since == ago(300)


def test_many_turn_starts_keep_the_newest_so_a_late_wake_up_still_ends():
    events = bw.idle_run()
    events += [da.prompted(RUN, ago(500 - i), "system" if i % 2 else "user") for i in range(pj.MAX_TURN_STARTS * 3)]
    events += [wait_start(WAKE_ITEM, 50, limit=3600), da.prompted(RUN, ago(20))]
    tracker = pj.StatusTracker().feed(events)
    assert len(tracker._runs[RUN].turn_starts) <= pj.MAX_TURN_STARTS
    assert tracker.snapshot(T)[RUN].background is None


def test_the_demo_s_held_kind_is_a_your_turn_row_whose_test_run_just_ended(tmp_path):
    """The e2e spec's demo row (tools/demo_agents.py raise-b4?kind=held), on its own: one Your turn item, held back by a
    test run that ended after the turn did, and not counted on the badge."""
    from datetime import datetime, timezone
    path = da.populate_demo_store(tmp_path / "demo.sqlite3")
    c = da.DemoCollector(path)
    da.b4_raise(c, da.HELD_DEMO_KIND)
    now = datetime.now(timezone.utc)
    body = api.attention(api.AgentsView(path, clock=lambda: now, local_tz=timezone.utc, load_agents_settings=c.load_settings),
                         "off", now)
    [item] = body["your_turn"]
    assert item["work_label"] == "tests" and item["work_ended_at"] > item["ended_at"]
    assert da.HELD_DEMO_KIND not in da.B4_KINDS  # on demand only: the B4 demo's counts stay as they are


# --- 5.2 BC: a resumed subagent's own turn end also starts the grace (docs/briefs/s5-2-bg-close.md) ----------------------
BC_END = 300  # the subagent's newest own turn end, s before T (the measured shape's quiet tail)
BC_CLOSE = pj.COMPLETION_GRACE_S["tests"] - BC_END  # s after T: when its test run closes by that turn end's grace


def sub_obs(seconds, value):
    """A hook's status observation of the subagent (a resume seen before its transcript is read, or a Stop's idle)."""
    return da._event("run.status", kind="claude-code", key=f"{SUB}:{seconds}:{value}", ts=ago(seconds), run=SUB,
                     data={"status": value}, source="claude.hook", parent=RUN, link="subagent")


def resumed_sub(extra=(), item_label="tests"):
    """The measured shape: the parent's completion of the subagent (2000 s ago), a resume (the planner's fix round),
    a test run the resumed subagent started after that completion (1000 s ago), the subagent's own turn end (BC_END s
    ago, outcome unknown), then quiet (unless `extra`). The completion is older than the test run, so only the
    subagent's own turn end can close it before the cap."""
    return bw.idle_run() + [da.started(SUB, ago(3000), parent=RUN, link="subagent"),
                            da.usage(SUB, ago(2900), 3, parent=RUN), da.ended(SUB, ago(2100), parent=RUN),
                            agent_end(2000), da.usage(SUB, ago(1500), 4, parent=RUN),
                            bw.bg("bg.started", TESTS_ITEM, 1000, item_label, run=SUB, parent=RUN),
                            da.usage(SUB, ago(500), 5, parent=RUN), da.ended(SUB, ago(BC_END), parent=RUN), *extra]


def bc_row(events, seconds):
    return snap(events, at(seconds))[SUB]


def test_bc_a_resumed_subagent_s_test_run_closes_a_grace_after_its_own_turn_end():
    """The measured stale ring: open within the grace, closed at its end, with the ring, `background`, the estimate,
    the closed list and Your turn agreeing, in any feed order."""
    events = resumed_sub()
    for feed in (events, list(reversed(events))):
        row = bc_row(feed, BC_CLOSE - 1)
        assert (row.status, row.background, pj.background_of(row)) == ("idle", "tests", "tests")
        assert (row.bg_tests_since, row.bg_grace, row.bg_closed) == (ago(1000), ago(BC_END), ())
        assert listed(feed, at(BC_CLOSE - 1)) == []  # the parent waits on it
        row = bc_row(feed, BC_CLOSE)
        assert (row.background, pj.background_of(row), row.bg_tests_since) == (None, None, None)
        assert row.bg_closed == ((ago(1000), to_ts(at(BC_CLOSE)), "tests"),)
        assert turn_of(feed, at(BC_CLOSE)) == (to_ts(at(BC_CLOSE)), "tests")  # the grace's end is the work's end
    assert same_everywhere(events, at(BC_CLOSE - 1)) and same_everywhere(events, at(BC_CLOSE))


def test_bc_the_completion_s_grace_alone_never_covered_it():
    """The parent's completion is older than the test run, so its grace never covered it: the turn end's does."""
    row = bc_row(resumed_sub(), BC_CLOSE)
    assert row.bg_grace == ago(BC_END) and row.bg_grace > ago(2000)


@pytest.mark.parametrize("after, open_", [(BC_CLOSE + 3600, False), (BC_CLOSE - 600, True)])
def test_bc_a_refold_gives_the_same_answer(store_with, after, open_):
    events = resumed_sub()
    now = at(after)  # the same events, refolded from the store `after` s after T
    store, made = store_with(events)
    made.rebuild()
    got = made.tracker.snapshot(now)[SUB]
    assert (got.background == "tests") is open_
    assert state_of(snap(events, now)) == state_of(made.tracker.snapshot(now))
    assert (got.bg_grace, got.bg_tests_since) == (ago(BC_END), ago(1000) if open_ else None)


def test_bc_a_resume_inside_the_grace_keeps_it_open_and_the_next_turn_end_restarts_it():
    resumed = resumed_sub(extra=[da.usage(SUB, ago(100), 6, parent=RUN)])
    for feed in (resumed, list(reversed(resumed))):
        row = bc_row(feed, BC_CLOSE)
        assert (row.bg_grace, row.bg_tests_since, row.bg_closed) == ("", ago(1000), ())
    again = resumed + [da.ended(SUB, ago(50), parent=RUN)]  # its next turn end starts a new grace
    second = pj.COMPLETION_GRACE_S["tests"] - 50
    for feed in (again, list(reversed(again))):
        assert (bc_row(feed, BC_CLOSE).background, bc_row(feed, BC_CLOSE).bg_grace) == ("tests", ago(50))
        assert bc_row(feed, second - 1).background == "tests"
        row = bc_row(feed, second)
        assert (row.background, row.bg_closed) == (None, ((ago(1000), to_ts(at(second)), "tests"),))
    assert same_everywhere(again, at(second))


def test_bc_a_subagent_still_working_is_never_closed_by_it():
    """A newer busy observation (a hook saw the resume before its transcript was read) clears the anchor; a newer idle
    (a Stop hook) does not."""
    busy = resumed_sub(extra=[sub_obs(100, "working")])
    for feed in (busy, list(reversed(busy))):
        row = bc_row(feed, BC_CLOSE)
        assert (row.status, row.bg_grace, row.bg_closed) == ("working", "", ())
    idle = resumed_sub(extra=[sub_obs(250, "idle")])
    for feed in (idle, list(reversed(idle))):
        assert bc_row(feed, BC_CLOSE - 1).background == "tests"
        row = bc_row(feed, BC_CLOSE)
        assert (row.bg_grace, row.background, row.bg_closed) == (ago(BC_END), None,
                                                                   ((ago(1000), to_ts(at(BC_CLOSE)), "tests"),))


def test_bc_a_quiet_end_inside_an_open_call_is_no_turn_end():
    """(review 1) The adapter ends a resumed helper's run after a quiet spell even mid-turn (a long Monitor call, say):
    a call with no result at that end means the turn goes on, so it starts no grace; the call's result and a real turn
    end after it do."""
    events = resumed_sub(extra=[da.tool_started(SUB, ago(BC_END), "Monitor", CALL, parent=RUN)])
    for feed in (events, list(reversed(events))):
        row = bc_row(feed, BC_CLOSE)
        assert (row.bg_grace, row.bg_closed) == ("", ())
    done = events + [da.tool_ended(SUB, ago(100), CALL, parent=RUN), da.ended(SUB, ago(90), parent=RUN)]
    assert bc_row(done, BC_CLOSE).bg_grace == ago(90)


def test_bc_an_end_at_the_same_time_as_the_last_activity_still_anchors():
    events = resumed_sub(extra=[da.usage(SUB, ago(BC_END), 9, parent=RUN)])
    for feed in (events, list(reversed(events))):
        assert bc_row(feed, BC_CLOSE).bg_grace == ago(BC_END)
        assert bc_row(feed, BC_CLOSE).background is None


def test_bc_a_closed_item_stays_closed_after_a_later_resume():
    """(fix round 1, the reviewer's shape) Closed by the turn end's grace, then a fix round resumes the helper and it
    ends its turn again: the item stays closed, at the same close time, the estimate stays off and Your turn's work end
    does not move, in any order and after a refold."""
    later = [da.usage(SUB, ago(-(BC_CLOSE + 100)), 7, parent=RUN), da.ended(SUB, ago(-(BC_CLOSE + 200)), parent=RUN)]
    events = resumed_sub(extra=later)
    now = BC_CLOSE + 300
    want = ((ago(1000), to_ts(at(BC_CLOSE)), "tests"),)
    for feed in (events, list(reversed(events))):
        row = bc_row(feed, now)
        assert (row.background, row.bg_tests_since, row.bg_closed) == (None, None, want)
        assert bc_row(feed, now + pj.COMPLETION_GRACE_S["tests"]).bg_closed == want
    assert same_everywhere(events, at(now))


def test_bc_a_resume_in_the_turn_end_s_own_minute_keeps_it_open():
    events = resumed_sub(extra=[da.usage(SUB, ago(BC_END - 20), 8, parent=RUN)])  # (20 s after it, the same minute)
    for feed in (events, list(reversed(events))):
        row = bc_row(feed, BC_CLOSE)
        assert (row.background, row.bg_grace, row.bg_closed) == ("tests", "", ())


def test_bc_a_foreground_subagent_s_leftover_item_closes_by_its_turn_end_too():
    """(fix round 2) A foreground subagent gets no parent-side notice: its own turn end starts the grace (before BC,
    only the cap closed its leftover items)."""
    events = bw.sub_events()  # (a subagent that started a test run 300 s ago and ended 280 s ago; no notice)
    close = pj.COMPLETION_GRACE_S["tests"] - 280
    for feed in (events, list(reversed(events))):
        assert (bc_row(feed, close - 1).background, bc_row(feed, close - 1).bg_grace) == ("tests", ago(280))
        assert bc_row(feed, close).bg_closed == ((ago(300), to_ts(at(close)), "tests"),)


def test_bc_turn_ends_and_active_minutes_stay_bounded():
    events = resumed_sub()
    events += [da.usage(SUB, ago(-60 * i), 100 + i, parent=RUN) for i in range(pj.MAX_ACTIVE_MINUTES + 10)]
    events += [da.ended(SUB, ago(-60 * i - 30), parent=RUN) for i in range(pj.MAX_TURN_ENDS + 10)]
    state = pj.StatusTracker().feed(events)._runs[SUB]
    assert len(state.active_minutes) == pj.MAX_ACTIVE_MINUTES and len(state.turn_ends) == pj.MAX_TURN_ENDS
    assert state.turn_ends == sorted(state.turn_ends) and state.turn_ends[-1] == ago(-60 * (pj.MAX_TURN_ENDS + 9) - 30)


def test_bc_the_newer_anchor_wins():
    """A completion newer than the subagent's own turn end anchors the grace (its first completion, say)."""
    events = resumed_sub(extra=[agent_end(200)])
    for feed in (events, list(reversed(events))):
        assert (bc_row(feed, BC_CLOSE).bg_grace, bc_row(feed, BC_CLOSE).background) == (ago(200), "tests")
        assert bc_row(feed, pj.COMPLETION_GRACE_S["tests"] - 200).background is None


def test_bc_a_wait_keeps_its_own_limit():
    limit = 7200
    events = resumed_sub() + [wait_start(MON_ITEM, 900, "monitor", limit=limit, run=SUB, parent=RUN)]
    row = bc_row(events, pj.COMPLETION_GRACE_S["tests"])  # both graces are over (a test run's and an "other" item's)
    assert (row.background, row.bg_grace) == ("other", ago(BC_END))  # its own time (7200 + 300 s) is later
    own = limit + pj.WAIT_MARGIN_S - 900
    assert bc_row(events, own - 1).background == "other"
    assert bc_row(events, own).background is None


def test_bc_an_other_item_closes_ten_minutes_after_the_turn_end():
    events = resumed_sub(item_label="other")
    close = pj.COMPLETION_GRACE_S["other"] - BC_END
    assert bc_row(events, close - 1).background == "other"
    assert bc_row(events, close).background is None


def test_bc_a_top_level_run_is_unchanged():
    """A top-level run's own end is no grace anchor: work it started after its end stays open until its own end or
    the cap."""
    events = bw.idle_run() + [da.ended(RUN, ago(50)), bw.bg("bg.started", bw.H1, 40),  # (its end is its newest)
                              da.status(RUN, ago(30), "idle")]
    for feed in (events, list(reversed(events))):
        row = snap(feed, at(BC_CLOSE + 60))[RUN]
        assert (row.background, row.bg_grace, row.bg_closed) == ("tests", "", ())

