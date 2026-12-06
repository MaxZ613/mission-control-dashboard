"""Stage 5.2 FN: a helper's "finished" notice clears its rings at once (docs/briefs/s5-2-finished-notice.md).

Synthetic transcripts and events only (the shapes of tests/agents_fixtures.py, tests/test_background_work.py and
tests/test_bg_subagent_wait.py); no real transcript, store or settings is opened. Covers:
  * the adapter: every completion notice of a background agent (the first and each later one, in a later poll too)
    gives a bg.notice with a fixed state read from the harness's summary wording only; a delivered copy of an enqueued
    notice adds none; an unknown wording, a failed agent and a command's notice give none; the first notice's bg.ended
    is as before; nothing of the notice's text, description or ids is kept; a re-read adds no duplicates;
  * the schema and the cursor: a fixed enum, an opaque item and a run id only; a planted cursor value is dropped;
  * the projection: a "finished" notice closes the helper's items begun by then, at that notice (ring, background, the
    estimate, bg_closed and Your turn agree); "waiting" closes nothing (5.2 WN: and voids the grace anchor just before
    it: tests/test_waiting_notice.py); a resume after
    "finished" opens new work by the usual rules; any order, a refold and a restart give the same answer; old stores
    without bg.notice load as before; the page and the status route agree.
"""

import json
from datetime import timedelta

import agents_fixtures as fx
import pytest
import test_background_work as bw
import test_bg_subagent_wait as bsw
from test_bg_subagent_wait import store_with  # noqa: F401  (the fixture, shared)

from core.agents import schema, your_turn
from core.agents import projections as pj
from core.agents.adapters import claude_transcript as ct
from core.agents.ingest import ingest_once
from core.agents.store import Store, to_ts
from tools import demo_agents as da

T, RUN, SUB, ago, at = bw.T, bw.RUN, bw.SUB, bw.ago, bsw.at
AGENT_ITEM, TESTS_ITEM, MON_ITEM = bsw.AGENT_ITEM, bsw.TESTS_ITEM, bsw.MON_ITEM
FINISHED, WAITING = "finished", "is waiting on its own background work"


# --- builders ------------------------------------------------------------------------------------------------------------
def agent_notice_text(task, phrase=FINISHED, tool_id=None, status="completed", quote='"'):
    """A background agent's completion notice in the harness's shape (ids, status, then the summary: `Agent "<its
    description>" <phrase>`), with canaries in the description, the result and the output path."""
    tool_line = f"<tool-use-id>{tool_id}</tool-use-id>\n" if tool_id else ""
    return (f"<task-notification>\n<task-id>{task}</task-id>\n{tool_line}"
            f"<output-file>C:\\Users\\someone\\CANARY-OUT\\{task}.output</output-file>\n<status>{status}</status>\n"
            f"<summary>Agent {quote}{bw.CANARY_DESC}{quote} {phrase}</summary>\n"
            f"<note>A task-notification fires each time this agent stops.</note>\n"
            f"<result>CANARY-RESULT the review found two bugs</result>\n</task-notification>")


def delivered(n, t, task=fx.AGENT, phrase=FINISHED, **kw):
    """The notice as the parent's user record (its delivered copy, or a notice that was never queued)."""
    return fx.envelope("user", n, t, fx.SESSION, message={"role": "user", "content": agent_notice_text(task, phrase, **kw)})


def enqueued(t, task=fx.AGENT, phrase=FINISHED, **kw):
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": fx.at(t), "sessionId": fx.SESSION,
            "content": agent_notice_text(task, phrase, **kw)}


def attached(t, task=fx.AGENT, phrase=FINISHED, **kw):
    """The notice delivered mid-turn (a queued_command attachment)."""
    return {"type": "attachment", "timestamp": fx.at(t), "sessionId": fx.SESSION, "uuid": f"att-{t:04d}",
            "attachment": {"type": "queued_command", "prompt": agent_notice_text(task, phrase, **kw),
                           "commandMode": "task-notification"}}


def tree(root, notices, *, sub_end=22):
    """The parent launches a background agent (agentId = the subagent's id) and ends its turn; the subagent starts its
    own background test run (20 s) and ends its turn (`sub_end`); then the parent's `notices` records."""
    bw.write_main(root, [bw.call(2, 2, bw.AGENT_ID, "Agent"), bw.launched(3, 3, bw.AGENT_ID, fx.AGENT, agent=True),
                         bw.end_turn(4, 4), *notices])
    sub = dict(isSidechain=True, agentId=fx.AGENT)
    fx.write_jsonl(fx.sub_path(root), [bw.call(101, 20, bw.SUB_BASH, **sub),
                                       bw.launched(102, 21, bw.SUB_BASH, bw.SUB_TASK, **sub),
                                       bw.end_turn(103, sub_end, **sub)])
    fx.write_meta(root)


def stored(root):
    s = Store(":memory:", bw.salt())
    ingest_once(bw.adapter(root), s, force_flush=True)
    events = list(s.iter_events())
    s.close()
    return events


def notices_of(events):
    return [e for e in events if e["type"] == "bg.notice"]


def notice_event(seconds, state="finished", sub=SUB, item=AGENT_ITEM):
    """The parent's bg.notice for its background agent `sub` (as the adapter stores it)."""
    key = f"{item}:notice:{ago(seconds)}"
    return da._event("bg.notice", kind="claude-code", key=key, ts=ago(seconds), run=RUN, source="claude.transcript",
                     data={"item": item, "agent_run": sub, "state": state})


def resumed_twice(*last):
    """The measured shape, resumed twice: the first completion (2000 s ago, its bg.ended and a "finished" notice), a
    resume, a second completion (1600 s ago, "finished"), a second resume in which the helper starts a test run (1000 s
    ago) and ends its turn (300 s ago); then `last` (its last notice, say)."""
    events = bsw.resumed_sub() + [notice_event(2000), notice_event(1600)]
    return events + list(last)


def fn_state(rows):
    return {r: (row.status, row.background, row.since, row.bg_closed, row.open_call, row.bg_tests_since)
            for r, row in rows.items()}


def everywhere(events, now=T):
    """One feed, the reverse order, chunks, and a refold of the subagent AND of its parent after a drop: the same."""
    whole = fn_state(bsw.snap(events, now))
    assert fn_state(bsw.snap(list(reversed(events)), now)) == whole
    chunked = pj.StatusTracker()
    for i in range(0, len(events), 3):
        chunked.feed(events[i:i + 3])
    assert fn_state(chunked.snapshot(now)) == whole
    for run in (SUB, RUN):
        chunked.drop(run)
        chunked.feed([e for e in events if e["run_id"] == run])
        assert fn_state(chunked.snapshot(now)) == whole
    return whole


# --- the harness's fixed phrases -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("summary, want", [
    ('Agent "fix the bug" finished', "finished"),
    ('Agent "fix the bug" is waiting on its own background work', "waiting"),
    ('Agent &quot;fix the bug&quot; finished', "finished"),  # (an escaped quote)
    ('  Agent "x" finished  ', "finished"),
    ('Agent "says \\" finished" is waiting on its own background work', "waiting"),  # only the fixed tail counts
    ('Agent "is waiting on its own background work" finished', "finished"),
    ('Agent "x" completed', None),  # an older wording
    ('Agent "x" stopped at its 40-turn limit (partial result)', None),
    ('Agent "x" failed: boom', None),
    ('Agent "x" was stopped by user', None),
    ('Background command "pytest" finished', None),  # not an agent's
    ('Agent "x" finished.', None),
    ('Agent "x"finished', None),
    ("finished", None),
    ("", None),
])
def test_the_state_is_read_from_the_summary_s_fixed_tail_only(summary, want):
    assert ct.notice_state(f"<task-notification><status>completed</status><summary>{summary}</summary>") == want


@pytest.mark.parametrize("part", ["<summary>Agent \"x\" finished", "Agent \"x\" finished</summary>",
                                  "<status>completed</status>", ""])
def test_a_notice_without_a_whole_summary_has_no_state(part):
    assert ct.notice_state(part) is None


def test_the_phrases_and_the_states_are_fixed():
    assert {state for _phrase, state in ct.NOTICE_PHRASES} == schema.NOTICE_STATE == {"finished", "waiting"}
    assert dict(ct.NOTICE_PHRASES) == {"finished": "finished", "is waiting on its own background work": "waiting"}


# --- the adapter ---------------------------------------------------------------------------------------------------------
def test_every_notice_of_a_resumed_helper_is_stored_once_with_its_state(tmp_path):
    """The first notice (waiting: its test run goes on) and a later one after a resume (finished), each read from the
    queue first and then delivered (a user record, an attachment): one bg.notice per notice, at the queue time; the
    first notice's bg.ended is as before."""
    tree(tmp_path, [enqueued(25, phrase=WAITING), delivered(5, 26, phrase=WAITING),
                    enqueued(50), attached(51)])
    events = stored(tmp_path)
    end = [e for e in events if e["type"] == "bg.ended" and e["run_id"] == bw.main_run()]
    assert len(end) == 1 and end[0]["ts"] == fx.at(25)
    assert end[0]["data"] == {"item": end[0]["data"]["item"], "label": "agent", "how": "notice",
                              "agent_run": bw.sub_run()}
    found = notices_of(events)
    assert [(e["ts"], e["data"]["state"]) for e in found] == [(fx.at(25), "waiting"), (fx.at(50), "finished")]
    for e in found:
        assert set(e["data"]) == {"item", "agent_run", "state"} and e["content_level"] == "none"
        assert e["data"]["item"] == end[0]["data"]["item"] and e["data"]["agent_run"] == bw.sub_run()
        assert e["run_id"] == bw.main_run() and e["source"]["adapter_version"] == ct.ADAPTER_VERSION == "1.17.0"
    assert len({e["event_id"] for e in found}) == 2


def test_a_notice_that_was_never_queued_counts_each_time(tmp_path):
    tree(tmp_path, [delivered(5, 30, phrase=WAITING), delivered(6, 40), delivered(7, 60)])
    assert [(e["ts"], e["data"]["state"]) for e in notices_of(stored(tmp_path))] == [
        (fx.at(30), "waiting"), (fx.at(40), "finished"), (fx.at(60), "finished")]


def test_two_queued_notices_before_either_is_delivered_give_two_and_their_copies_none(tmp_path):
    tree(tmp_path, [enqueued(30, phrase=WAITING), enqueued(40), delivered(5, 41, phrase=WAITING), attached(42),
                    delivered(6, 70)])  # (the last one: a new notice, never queued)
    assert [(e["ts"], e["data"]["state"]) for e in notices_of(stored(tmp_path))] == [
        (fx.at(30), "waiting"), (fx.at(40), "finished"), (fx.at(70), "finished")]


def test_a_later_notice_in_a_later_poll_still_names_the_helper_and_its_copy_adds_none(tmp_path):
    """The cursor keeps the agent item's run and the count of queued copies still to come: a NEW adapter reading the
    rest of the file (only the stored cursor knows them) gives the same events as one read."""
    tree(tmp_path, [enqueued(25, phrase=WAITING), delivered(5, 26, phrase=WAITING), enqueued(50)])
    s = Store(":memory:", bw.salt())
    ingest_once(bw.adapter(tmp_path), s, force_flush=True)
    fx.append_jsonl(fx.main_path(tmp_path), [attached(51), enqueued(70), delivered(8, 71)])
    ingest_once(bw.adapter(tmp_path), s, force_flush=True)
    found = [(e["ts"], e["data"]["state"]) for e in s.iter_events() if e["type"] == "bg.notice"]
    s.close()
    assert found == [(fx.at(25), "waiting"), (fx.at(50), "finished"), (fx.at(70), "finished")]


def test_a_notice_naming_only_the_call_finds_the_ended_agent_item(tmp_path):
    """A later notice that names the Agent call's tool_use_id (and an unknown task id) still finds the item."""
    tree(tmp_path, [delivered(5, 30, phrase=WAITING),
                    delivered(6, 40, task="aUnknownTask9", tool_id=bw.AGENT_ID)])
    assert [e["data"]["state"] for e in notices_of(stored(tmp_path))] == ["waiting", "finished"]


@pytest.mark.parametrize("record", [
    delivered(5, 40, phrase="completed"),  # an older wording
    delivered(5, 40, phrase="stopped at its 40-turn limit (partial result)"),
    delivered(5, 40, status="failed"),  # a failed agent: no state (its end, if first, is a stop as before)
    delivered(5, 40, status="running"),
    delivered(5, 40, task="aSomeoneElse01"),  # another session's agent
])
def test_an_unknown_wording_a_failed_agent_or_a_stranger_gives_no_notice(tmp_path, record):
    tree(tmp_path, [delivered(4, 30, phrase=WAITING), record])
    assert [e["ts"] for e in notices_of(stored(tmp_path))] == [fx.at(30)]


def test_a_command_s_notice_gives_no_bg_notice(tmp_path):
    """Only a background agent this file launched has a run to name: a background command's notice (even one whose
    summary happened to read "finished") ends its item as before and gives no bg.notice."""
    text = bw.notice_text(bw.TASK).replace('completed (exit code 0)', 'finished')
    bw.write_main(tmp_path, [bw.call(2, 2, bw.BASH_ID), bw.launched(3, 3, bw.BASH_ID, bw.TASK), bw.end_turn(4, 4),
                             fx.envelope("user", 5, 30, fx.SESSION, message={"role": "user", "content": text})])
    events = stored(tmp_path)
    assert notices_of(events) == [] and [e["type"] for e in bw.bg_events(events)] == ["bg.started", "bg.ended"]


def test_a_reread_from_the_start_adds_no_duplicates(tmp_path):
    tree(tmp_path, [enqueued(25, phrase=WAITING), delivered(5, 26, phrase=WAITING), enqueued(50), attached(51)])
    s = Store(":memory:", bw.salt())
    ingest_once(bw.adapter(tmp_path), s, force_flush=True)
    before = s.count()
    again = bw.events_of(tmp_path)  # a read with no cursor at all (a reset): the same keys
    assert len(notices_of(again)) == 2
    s.append(again, None)
    assert s.count() == before
    s.close()


def test_nothing_of_the_notice_s_text_description_or_ids_reaches_the_store_or_its_cursors(tmp_path):
    root = tmp_path / "claude"
    tree(root, [enqueued(25, phrase=WAITING), delivered(5, 26, phrase=WAITING), enqueued(50), attached(51)])
    s = Store(tmp_path / "events.sqlite3", bw.salt())
    ingest_once(bw.adapter(root), s, force_flush=True)
    assert len([e for e in s.iter_events() if e["type"] == "bg.notice"]) == 2
    s.close()
    text = bw.all_store_text(tmp_path / "events.sqlite3")  # every table: events, cursors, meta
    assert "bg.notice" in text and '"bg_runs"' in text
    # (the task id is the subagent's own agent id, which its run's events carry anyway: not a canary here)
    for canary in bw.CANARIES + ("CANARY-RESULT", "waiting on its own", "Agent \\\"", "task-notification"):
        assert canary not in text, canary
    with Store(tmp_path / "events.sqlite3", bw.salt()) as again:  # nor the agent's ids inside the notices themselves
        notes = json.dumps([e for e in again.iter_events() if e["type"] == "bg.notice"])
    assert fx.AGENT not in notes and bw.AGENT_ID not in notes and "CANARY" not in notes


def test_the_cursor_keeps_only_opaque_keys_and_fixed_state_letters():
    state = ct._FileState.from_extra({"bg_queued": {"h:0123456789abcdef": "wf", "h:fedcba9876543210": "",
                                                    "h:1111111111111111": "w" * (ct.MAX_QUEUED + 1), "toolu_raw": "f",
                                                    "h:2222222222222222": 2, "h:3333333333333333": "finished",
                                                    "h:4444444444444444": "fx"}})
    assert state.bg_queued == {"h:0123456789abcdef": "wf"}
    assert state.to_extra()["bg_queued"] == {"h:0123456789abcdef": "wf"}
    assert "bg_queued" not in ct._FileState().to_extra()  # an older cursor's shape when there is none
    assert ct._FileState.from_extra({"bg_queued": "junk"}).bg_queued == {}


def test_many_queued_notices_are_remembered_up_to_the_bound(tmp_path):
    many = [enqueued(30 + i, phrase=WAITING) for i in range(ct.MAX_QUEUED + 3)]
    tree(tmp_path, many)
    got = []
    for batch in bw.adapter(tmp_path).poll(lambda _c: None, force_flush=True):
        if batch.cursor is not None and "bg_queued" in batch.cursor.extra:
            got.append(batch.cursor.extra["bg_queued"])
    assert got and all(1 <= len(v) <= ct.MAX_QUEUED and set(v) == {"w"} for q in got for v in q.values())
    assert max(len(v) for q in got for v in q.values()) == ct.MAX_QUEUED


def test_a_delivered_notice_of_another_state_than_the_queued_one_is_a_notice_of_its_own(tmp_path):
    """(review 1b) A waiting notice is queued; before its copy arrives, a finished one is delivered straight away: that
    one is new (its state differs), and the waiting copy after it adds none."""
    tree(tmp_path, [enqueued(30, phrase=WAITING), delivered(5, 40), delivered(6, 41, phrase=WAITING)])
    assert [(e["ts"], e["data"]["state"]) for e in notices_of(stored(tmp_path))] == [
        (fx.at(30), "waiting"), (fx.at(40), "finished")]


def test_an_attachment_that_was_never_queued_counts(tmp_path):
    tree(tmp_path, [attached(30, phrase=WAITING), attached(40)])
    assert [(e["ts"], e["data"]["state"]) for e in notices_of(stored(tmp_path))] == [
        (fx.at(30), "waiting"), (fx.at(40), "finished")]


def test_a_cursor_from_1_12_0_whose_agent_link_was_dropped_gives_no_notice_and_no_error(tmp_path):
    """A 1.12.0 cursor popped the agent's run at its first end: a later notice then has no run to name (no bg.notice,
    nothing else changes). A cursor that still holds it (an open agent) gives the notice."""
    tree(tmp_path, [enqueued(25, phrase=WAITING), delivered(5, 26, phrase=WAITING)])
    s = Store(":memory:", bw.salt())
    ingest_once(bw.adapter(tmp_path), s, force_flush=True)
    s.close()
    state = ct._FileState()
    item = bw.adapter(tmp_path)._bg_key("call", bw.AGENT_ID)
    state.bg_ids = {bw.adapter(tmp_path)._bg_key("task", fx.AGENT): item}  # (the old cursor: ids kept, run popped)
    out = []
    bw.adapter(tmp_path)._bg_notices([agent_notice_text(fx.AGENT)], state, (None, fx.at(60), None, None), out)
    assert out == []
    state.bg_runs = {item: bw.sub_run()}
    bw.adapter(tmp_path)._bg_notices([agent_notice_text(fx.AGENT)], state, (None, fx.at(60), None, None), out)
    assert [(o[0], o[4]["state"], o[4]["agent_run"]) for o in out] == [("bg.notice", "finished", bw.sub_run())]


def test_an_open_agent_keeps_its_run_link_when_many_ended_ones_come_after_it(tmp_path):
    """(review 2) Ended agents keep their links (for their later notices), but at the bound an ended one goes first:
    a long-running helper launched before many short ones still names its run when it is stopped."""
    rows = [bw.call(2, 2, bw.AGENT_ID, "Agent"), bw.launched(3, 3, bw.AGENT_ID, fx.AGENT, agent=True)]
    for i in range(ct.MAX_BG + 4):
        tool, task = f"toolu_01Short{i:016d}", f"aShort{i:010d}"
        rows += [bw.call(10 + 3 * i, 10 + i, tool, "Agent"),
                 bw.launched(11 + 3 * i, 10 + i, tool, task, agent=True),
                 delivered(12 + 3 * i, 10 + i, task=task)]
    # (its stop: a killed notice naming its call; the task-id map is bounded the same way as before FN, so the call
    # id is what still finds it)
    rows.append(delivered(500, 80, task="aGoneTask00001", tool_id=bw.AGENT_ID, status="killed"))
    bw.write_main(tmp_path, rows)
    ends = [e for e in bw.events_of(tmp_path) if e["type"] == "bg.ended" and e["data"].get("how") == "stop"]
    assert len(ends) == 1 and ends[0]["data"]["agent_run"] == bw.sub_run()


# --- the schema ------------------------------------------------------------------------------------------------------------
def test_the_schema_takes_only_a_fixed_state_an_opaque_item_and_a_run_id():
    schema.validate_event(notice_event(10))
    assert schema.tags_table()["bg.notice"] == {"item": "M_ID", "agent_run": "M", "state": "M"}
    assert "bg.notice" in schema.EVENT_TYPES and "bg.notice" in schema.NATIVE_KEY
    good = {"item": AGENT_ITEM, "agent_run": SUB, "state": "finished"}
    for bad in ({**good, "state": "completed"}, {**good, "state": 'Agent "x" finished'}, {**good, "item": "toolu_01raw"},
                {**good, "agent_run": "agent-x"}, {k: v for k, v in good.items() if k != "agent_run"},
                {k: v for k, v in good.items() if k != "state"}, {**good, "summary": "x"}):
        with pytest.raises(schema.SchemaError):
            da._event("bg.notice", kind="claude-code", key="k", ts=ago(1), run=RUN, data=bad,
                      source="claude.transcript")


# --- the projection: finished closes at once -------------------------------------------------------------------------------
LAST = 290  # the last notice, s before T (after the helper's own turn end at bsw.BC_END = 300)


@pytest.mark.parametrize("last, turn", [(LAST, (None, None)), (30, (ago(30), "tests"))])
def test_a_helper_resumed_twice_whose_last_notice_says_finished_loses_its_ring_at_that_notice(last, turn):
    """Its open test run (started after both earlier notices) closes at the last notice, not an hour later: the ring,
    `background`, the estimate, bg_closed and Your turn agree, in any order and after a refold. The parent's turn
    ended 60 s ago: a notice before that is no held-back work (None); one after it is the work's end."""
    events = resumed_twice(notice_event(last))
    for feed in (events, list(reversed(events))):
        row = bsw.snap(feed)[SUB]
        assert (row.status, row.background, pj.background_of(row), row.bg_tests_since) == ("ended", None, None, None)
        assert row.bg_closed == ((ago(1000), ago(last), "tests"),)
        assert bsw.turn_of(feed) == turn  # the parent is Your turn
        assert RUN in bsw.listed(feed)
    everywhere(events)


def test_without_that_notice_the_same_helper_still_shows_its_ring():
    """The control: before FN only BC's grace (an hour after its turn end) closed it."""
    events = resumed_twice()
    row = bsw.snap(events)[SUB]
    assert (row.status, row.background, row.bg_tests_since, row.bg_closed) == ("idle", "tests", ago(1000), ())
    assert bsw.listed(events) == []


def test_before_the_notice_the_ring_is_open_and_at_it_it_closes():
    events = bsw.resumed_sub() + [notice_event(LAST)]
    before = to_ts(T - timedelta(seconds=LAST + 1))
    row = pj.StatusTracker().feed(events).snapshot(T - timedelta(seconds=LAST + 1))[SUB]
    assert (row.background, row.bg_closed) == ("tests", ()) and before < ago(LAST)
    row = pj.StatusTracker().feed(events).snapshot(T - timedelta(seconds=LAST))[SUB]
    assert (row.background, row.bg_closed) == (None, ((ago(1000), ago(LAST), "tests"),))


def test_a_waiting_notice_keeps_it_open_until_its_own_end_and_past_bc_s_grace():
    """5.2 WN changed the second half: a "waiting" notice right after the helper's own turn end (nothing of its own in
    between) voids that turn end's grace, so the item stays open past BC's grace until its own end."""
    waiting = resumed_twice(notice_event(LAST, "waiting"))
    for feed in (waiting, list(reversed(waiting))):
        assert fn_state(bsw.snap(feed, at(bsw.BC_CLOSE - 1))) == fn_state(bsw.snap(resumed_twice(),
                                                                                at(bsw.BC_CLOSE - 1)))
        assert bsw.bc_row(feed, bsw.BC_CLOSE - 1).background == "tests"
        row = bsw.bc_row(feed, bsw.BC_CLOSE)
        assert (row.background, row.bg_grace, row.bg_closed) == ("tests", "", ())  # (5.2 WN: was BC's grace)
        assert bsw.bc_row(resumed_twice(), bsw.BC_CLOSE).background is None  # without the notice: BC's grace
    own_end = waiting + [bw.bg("bg.ended", TESTS_ITEM, 100, run=SUB, parent=RUN)]
    row = bsw.snap(own_end)[SUB]
    assert (row.background, row.bg_closed) == (None, ((ago(1000), ago(100), "tests"),))


def test_an_unknown_state_changes_nothing():
    """A notice with no fixed state is never stored (the adapter's part); a reader handed one ignores it."""
    odd = dict(notice_event(LAST))
    odd["data"] = {**odd["data"], "state": "completed"}  # (not a valid event: fed past validation on purpose)
    base = resumed_twice()
    assert fn_state(bsw.snap(base + [odd])) == fn_state(bsw.snap(base))
    no_run = dict(notice_event(LAST))
    no_run["data"] = {"item": AGENT_ITEM, "state": "finished"}
    assert fn_state(bsw.snap(base + [no_run])) == fn_state(bsw.snap(base))


def test_a_resume_after_finished_with_a_new_test_run_shows_the_new_ring():
    later = [da.usage(SUB, ago(250), 7, parent=RUN), bw.bg("bg.started", bw.H2, 200, run=SUB, parent=RUN),
             da.ended(SUB, ago(150), parent=RUN)]
    events = resumed_twice(notice_event(LAST), *later)
    for feed in (events, list(reversed(events))):
        row = bsw.snap(feed)[SUB]
        assert (row.status, row.background, row.bg_tests_since) == ("idle", "tests", ago(200))
        assert row.bg_closed == ((ago(1000), ago(LAST), "tests"),)
        assert bsw.listed(feed) == []  # the parent waits on it again
    everywhere(events)
    done = events + [notice_event(100)]  # its next "finished" notice closes the new one too
    row = bsw.snap(done)[SUB]
    assert (row.background, row.bg_closed) == (None, ((ago(1000), ago(LAST), "tests"), (ago(200), ago(100), "tests")))


def test_the_first_notice_is_as_today_when_it_says_waiting_and_closes_at_once_when_it_says_finished():
    """The BW shape (the subagent ended its turn waiting on its test run; the parent's completion of it): a "waiting"
    first notice changes nothing; a "finished" one closes the item at once instead of after the grace."""
    base = bsw.waiting_sub()
    assert fn_state(bsw.snap(base + [notice_event(270, "waiting")])) == fn_state(bsw.snap(base))
    assert bsw.snap(base)[SUB].background == "tests"
    row = bsw.snap(base + [notice_event(270)])[SUB]
    assert (row.status, row.background, row.bg_closed) == ("ended", None, ((ago(300), ago(270), "tests"),))


def test_it_closes_a_wait_too_as_a_stop_does_and_only_that_helper_s_work():
    other_sub = da.run_id("claude-code", 4100, "agent-two")
    events = bsw.resumed_sub() + [
        bsw.wait_start(MON_ITEM, 900, "monitor", limit=7200, run=SUB, parent=RUN),
        da.started(other_sub, ago(500), parent=RUN, link="subagent"),
        bw.bg("bg.started", "h:7777777777777777", 400, run=other_sub, parent=RUN),
        da.ended(other_sub, ago(350), parent=RUN), notice_event(LAST)]
    rows = bsw.snap(events)
    assert rows[SUB].background is None
    assert rows[SUB].bg_closed == ((ago(1000), ago(LAST), "tests"), (ago(900), ago(LAST), "other"))
    assert (rows[other_sub].status, rows[other_sub].background) == ("idle", "tests")  # not its notice


def test_the_notice_is_no_activity_of_the_parent():
    base = resumed_twice()
    with_notice = bsw.snap(base + [notice_event(LAST), notice_event(5)])[RUN]
    without = bsw.snap(base)[RUN]
    assert (with_notice.last_active, with_notice.status, with_notice.since) == (without.last_active, without.status,
                                                                                without.since)


def test_a_stopped_helper_still_closes_at_the_stop_and_a_finished_notice_after_it_changes_nothing():
    stop = bsw.agent_end(400, "stop")
    events = bsw.resumed_sub(extra=[stop])
    assert fn_state(bsw.snap(events + [notice_event(LAST)])) == fn_state(bsw.snap(events))
    assert bsw.snap(events)[SUB].bg_closed == ((ago(1000), ago(400), "tests"),)


def test_old_stores_without_notices_load_and_behave_as_before(store_with):  # noqa: F811
    """A store from adapter 1.12.0 (ends with how "notice", no bg.notice): a refold gives the BC grace as before."""
    events = bsw.resumed_sub()
    store, made = store_with(events)
    made.rebuild()
    now = at(bsw.BC_CLOSE - 1)
    assert fn_state(made.tracker.snapshot(now)) == fn_state(bsw.snap(events, now))
    assert made.tracker.snapshot(now)[SUB].background == "tests"
    assert made.tracker.snapshot(at(bsw.BC_CLOSE))[SUB].background is None


def test_a_refold_and_a_restart_give_the_same_answer_and_the_page_and_the_route_agree(store_with):  # noqa: F811
    events = resumed_twice(notice_event(30))  # (after the parent's own turn end, 60 s ago)
    store, made = store_with(events)
    live = fn_state(made.tracker.snapshot(T))
    made.rebuild()  # the collector's restart path: a new tracker from the stored events
    assert fn_state(made.tracker.snapshot(T)) == live == fn_state(bsw.snap(events))
    turns, page = bsw.page_turns(store)
    route = bsw.route_rows(made)
    assert page.get(SUB, (None, None))[1] is None and (route.get(SUB) or {}).get("background") is None
    assert RUN in turns and turns[RUN]["work_ended_at"] == ago(30) and turns[RUN]["work_label"] == "tests"
    assert route[RUN]["status"] == "your_turn"  # the route agrees with the page


def test_without_the_notice_the_page_and_the_route_both_still_hold_the_parent(store_with):  # noqa: F811
    held = resumed_twice()  # the control: without the notice both hold the parent and show the ring
    store, made = store_with(held)
    turns, page = bsw.page_turns(store)
    route = bsw.route_rows(made)
    assert RUN not in turns and page[SUB] == ("idle", "tests") and route[SUB]["background"] == "tests"
    assert route[RUN]["status"] == "idle"


def test_the_finished_notices_kept_are_bounded(monkeypatch):
    monkeypatch.setattr(pj, "MAX_AGENT_ENDS", 3)
    subs = [da.run_id("claude-code", 4100, f"agent-{i}") for i in range(6)]
    tracker = pj.StatusTracker()
    tracker.feed([notice_event(100 - i, sub=s) for i, s in enumerate(subs)])
    assert set(tracker._agent_finished) == set(subs[-3:])  # the subagents whose newest notice is newest stay
    one = pj.StatusTracker().feed([notice_event(3000 - i) for i in range(pj.MAX_FINISHED + 10)] + [notice_event(5)] * 2)
    held = one._agent_finished[SUB]
    assert len(held) == pj.MAX_FINISHED and held == sorted(held) and held[-1] == ago(5)


def test_end_to_end_a_helper_that_finishes_after_a_fix_round_loses_its_ring(tmp_path):
    """Through the adapter and the store: the first notice says waiting (its test run goes on: the ring stays); the
    notice after the fix round says finished: the ring is gone at it, in either feed order."""
    tree(tmp_path, [enqueued(25, phrase=WAITING), delivered(5, 26, phrase=WAITING)])
    waiting = stored(tmp_path)
    for feed in (waiting, list(reversed(waiting))):
        assert pj.StatusTracker().feed(feed).snapshot(bw.NOW)[bw.sub_run()].background == "tests"
    tree(tmp_path, [enqueued(25, phrase=WAITING), delivered(5, 26, phrase=WAITING), enqueued(50), attached(51)])
    finished = stored(tmp_path)
    for feed in (finished, list(reversed(finished))):
        row = pj.StatusTracker().feed(feed).snapshot(bw.NOW)[bw.sub_run()]
        assert (row.background, row.bg_closed) == (None, ((fx.at(20), fx.at(50), "tests"),))
    rows = pj.StatusTracker().feed(finished).snapshot(bw.NOW)
    found = your_turn.your_turn(rows, bw.NOW)
    assert [(t.run_id, t.work_ended_at) for t in found] == [(bw.main_run(), fx.at(50))]
    assert json.dumps([e["data"] for e in notices_of(finished)]).count("finished") == 1
