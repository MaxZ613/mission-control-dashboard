"""Stage 3 A2: status projections: observations -> current status, time in status, needs attention, the live board."""

import random
from datetime import datetime, timedelta, timezone

import agents_fixtures as fx
import pytest

from core.agents import projections as pj
from core.agents import schema
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, to_ts

BASE = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)
R1 = schema.make_run_id("claude-code", fx.SESSION)
R2 = schema.make_run_id("claude-code", fx.SESSION2)
R3 = schema.make_run_id("claude-code", fx.SESSION3)


def t(seconds: float) -> str:
    return to_ts(BASE + timedelta(seconds=seconds))


def status(run, sec, value, waiting=None, source="claude.registry"):
    key = f"{run}:{t(sec)}:{value}:{waiting or ''}".replace(" ", "_")
    return schema.build_event("run.status", agent_kind="claude-code", native_key=key, ts=t(sec), observed_ts=t(sec),
                              run_id=run, data={k: v for k, v in {"status": value, "waiting_for": waiting}.items() if v},
                              source_kind=source, adapter_version="1.0.0")


def ended(run, sec, outcome="unknown", parent=None):
    return schema.build_event("run.ended", agent_kind="claude-code", native_key=f"{run}:{sec}", ts=t(sec), observed_ts=t(sec),
                              run_id=run, data={"outcome": outcome}, source_kind="claude.transcript",
                              adapter_version="1.0.0", parent_run_id=parent, root_run_id=parent or run,
                              link="subagent" if parent else None)


def usage(run, sec, n, parent=None):
    return schema.build_event("usage", agent_kind="claude-code", native_key=f"m{run}{n}", ts=t(sec), observed_ts=t(sec),
                              run_id=run, data={"model": "claude-sonnet-5-5", "input": 1, "output": 1, "cache_read": 0,
                                                "cache_write": 0, "cost_basis": "unknown", "billing": "subscription"},
                              source_kind="claude.transcript", adapter_version="1.0.0", parent_run_id=parent,
                              root_run_id=parent or run, link="subagent" if parent else None)


def turn_end(run, sec):
    return schema.build_event("turn.ended", agent_kind="claude-code", native_key=f"te{run}{sec}", ts=t(sec),
                              observed_ts=t(sec), run_id=run, data={"stop_reason": "end_turn"},
                              source_kind="claude.transcript", adapter_version="1.0.0")


def info(run, sec, desktop, parent_desktop=None, parent_run=None, link=None):
    data = {"desktop_id": desktop}
    if parent_desktop:
        data.update(parent_desktop_id=parent_desktop, parent_link=link)
    return schema.build_event("run.info", agent_kind="claude-code", native_key=f"{run}:{sec}:{parent_run}", ts=t(sec),
                              observed_ts=t(sec), run_id=run, data=data, source_kind="claude.desktop-index",
                              adapter_version="1.0.0", parent_run_id=parent_run, link=link if parent_run else None)


def now(sec):
    return BASE + timedelta(seconds=sec)


# --- ordering ------------------------------------------------------------------------------------------------------------------
def test_out_of_order_observations_are_ordered_by_source_time():
    events = [status(R1, 30, "idle"), status(R1, 10, "working"), status(R1, 20, "waiting_approval", "permission prompt")]
    row = pj.current_status(events, now(40))[R1]
    assert (row.status, row.since) == ("idle", t(30))
    assert [s for _, s, _ in row.transitions] == ["working", "waiting_approval", "idle"]


def test_ties_are_broken_by_store_order_and_repeated_observations_collapse():
    events = [status(R1, 10, "working"), status(R1, 10, "idle"), status(R1, 15, "idle"), status(R1, 15, "idle")]
    row = pj.current_status(events, now(20))[R1]
    assert row.status == "idle" and row.since == t(10)  # entered idle at 10: the 15 s observation is not a transition
    assert [s for _, s, _ in row.transitions] == ["working", "idle"]


def test_a_shuffled_feed_with_distinct_times_gives_the_same_status():
    events = [status(R1, i, random.Random(i).choice(["working", "idle", "waiting_input"]),
                     "input needed" if i % 3 == 0 else None) for i in range(1, 40)]
    expected = pj.current_status(events, now(50))[R1]
    for seed in range(5):
        shuffled = events[:]
        random.Random(seed).shuffle(shuffled)
        got = pj.current_status(shuffled, now(50))[R1]
        assert (got.status, got.since, got.waiting_for) == (expected.status, expected.since, expected.waiting_for)


def test_rebuild_equals_incremental_in_any_chunking():
    events = [status(R1, 5, "working"), usage(R1, 6, 1), status(R2, 7, "idle"), ended(R2, 9), status(R1, 8, "idle"),
              status(R2, 12, "working"), info(R1, 1, "local_" + "0" * 8 + "-0000-4000-8000-" + "0" * 12)]
    full = pj.current_status(events, now(20))
    for size in (1, 2, 3):
        tracker = pj.StatusTracker()
        for i in range(0, len(events), size):
            tracker.feed(events[i:i + size])
        assert tracker.snapshot(now(20)) == full
    tracker = pj.StatusTracker().feed(events).feed(events)  # feeding twice changes nothing
    assert tracker.snapshot(now(20)) == full


def test_drop_then_refeed_restores_a_run():
    events = [status(R1, 5, "working"), status(R1, 8, "idle")]
    tracker = pj.StatusTracker().feed(events)
    tracker.drop(R1)
    assert R1 not in tracker.snapshot(now(9))
    assert tracker.feed(events).snapshot(now(9))[R1].status == "idle"


# --- ended, reopened, transcript activity --------------------------------------------------------------------------------------
def test_a_run_reopens_after_ended_when_observed_again():
    events = [status(R1, 5, "working"), status(R1, 10, "ended"), ended(R1, 10), status(R1, 20, "working")]
    row = pj.current_status(events, now(25))[R1]
    assert (row.status, row.since, row.outcome) == ("working", t(20), "unknown")


def test_activity_after_an_end_does_not_reopen_a_run():
    events = [status(R1, 5, "working"), ended(R1, 10), usage(R1, 12, 1)]
    assert pj.current_status(events, now(13))[R1].status == "ended"


def test_without_registry_observations_status_comes_from_transcript_activity():
    events = [usage(R1, 100, 1)]
    assert pj.current_status(events, now(110))[R1].status == "working"
    assert pj.current_status(events + [turn_end(R1, 105)], now(110))[R1].status == "idle"
    stale = pj.current_status(events, now(100 + pj.ACTIVE_WINDOW_S + 1))[R1]
    assert (stale.status, stale.source) == ("unknown", "transcript")


def test_registry_status_is_authoritative_over_transcript_activity():
    # A3b: except an observed "idle" that newer transcript activity overtakes (the "Idle while working" fix, see
    # test_agents_a3b); a waiting or working observation is never overridden, and older activity changes nothing
    for value in ("working", "waiting_approval", "waiting_input"):
        row = pj.current_status([status(R1, 10, value), usage(R1, 20, 1)], now(21))[R1]
        assert (row.status, row.source) == (value, "observed")
    row = pj.current_status([usage(R1, 5, 1), status(R1, 10, "idle")], now(21))[R1]
    assert (row.status, row.source) == ("idle", "observed")


def test_time_in_status():
    row = pj.current_status([status(R1, 10, "waiting_input", "input needed")], now(70))[R1]
    assert row.seconds_in_status(now(70)) == 60.0


def test_the_registry_and_the_transcript_join_on_one_run(tmp_path):
    salt = Salt.fixed()
    fx.build_tree(tmp_path / "claude")
    with Store(":memory:", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(tmp_path / "claude", salt), store, force_flush=True)
        store.append([status(R1, 10, "waiting_approval", "permission prompt")])
        rows = pj.current_status(list(store.iter_events()), now(30))
    assert rows[R1].status == "waiting_approval" and rows[R1].model == "claude-sonnet-5-5"


# --- needs attention -------------------------------------------------------------------------------------------------------------
def test_needs_attention_lists_waiting_and_failed_runs_oldest_first():
    sub = schema.make_run_id("claude-code", fx.SESSION, fx.AGENT)
    events = [status(R1, 30, "waiting_input", "input needed"), status(R2, 10, "waiting_approval", "permission prompt"),
              status(R3, 5, "working"), usage(sub, 1, 1, parent=R3), ended(sub, 20, "fail", parent=R3)]
    rows = pj.current_status(events, now(60))
    items = pj.needs_attention(rows, now(60))
    assert [(i["run_id"], i["reason"]) for i in items] == [(R2, "waiting_approval"), (sub, "failed"),
                                                           (R1, "waiting_input")]
    assert items[1]["group_key"] == R3  # the failed subagent groups under its session
    assert items[0]["waiting_for"] == "permission prompt" and items[0]["seconds"] == 50.0
    assert items[0]["transitions"] == [(t(10), "waiting_approval", "permission prompt")]
    late = pj.needs_attention(rows, now(20 + pj.FAILED_WINDOW_S + 1))
    assert sub not in [i["run_id"] for i in late]


# --- families and the live board -----------------------------------------------------------------------------------------------
def test_the_live_board_groups_by_root_and_folds_children():
    sub = schema.make_run_id("claude-code", fx.SESSION, fx.AGENT)
    d1, d2 = "local_11111111-0000-4000-8000-000000000001", "local_22222222-0000-4000-8000-000000000002"
    events = [status(R1, 5, "working"), status(R2, 6, "idle"), status(R3, 7, "ended"),
              usage(sub, 8, 1, parent=R1),
              info(R1, 1, d1), info(R2, 2, d2, parent_desktop=d1, link="side-session")]  # R2 is a side session of R1
    rows = pj.current_status(events, now(10))
    assert rows[R2].parent_run_id == R1 and rows[R2].root_run_id == R1 and rows[R2].link == "side-session"
    board = pj.live_board(rows)
    assert len(board) == 1 and board[0]["root_run_id"] == R1
    (top,) = board[0]["runs"]
    assert top["run_id"] == R1 and {c["run_id"] for c in top["children"]} == {sub, R2}
    assert R3 not in str(board)  # ended runs are not on the board


def test_a_live_child_of_an_ended_parent_hangs_at_the_top_of_its_group():
    sub = schema.make_run_id("claude-code", fx.SESSION, fx.AGENT)
    events = [status(R1, 5, "ended"), usage(sub, 8, 1, parent=R1)]
    board = pj.live_board(pj.current_status(events, now(10)))
    assert board == [{"root_run_id": R1, "runs": [board[0]["runs"][0]]}] and board[0]["runs"][0]["run_id"] == sub


def test_family_cycles_and_missing_parents_are_safe():
    d1, d2 = "local_11111111-0000-4000-8000-000000000001", "local_22222222-0000-4000-8000-000000000002"
    events = [info(R1, 1, d1, parent_desktop=d2, link="fork"), info(R2, 2, d2, parent_desktop=d1, link="fork"),
              status(R1, 3, "working"), status(R2, 3, "working")]
    rows = pj.current_status(events, now(5))
    assert {rows[R1].root_run_id, rows[R2].root_run_id} <= {R1, R2}
    assert len(pj.live_board(rows)) >= 1
    orphan = pj.current_status([usage(R3, 1, 1, parent=R1)], now(5))[R3]
    assert orphan.root_run_id == R1  # its parent has no events here: the root its own events claimed


def test_decision_class_maps_real_values_without_rewriting_them():
    assert [pj.decision_class(v) for v in ("accept", "allow", "reject", "deny", "ask", None)] == \
        ["allow", "allow", "deny", "deny", "ask", "other"]


@pytest.mark.parametrize("value", ["accept", "reject", "allow", "deny"])
def test_both_decision_spellings_are_stored_as_given(value):
    schema.build_event("approval.decided", agent_kind="claude-code", native_key="u1", ts=t(1), observed_ts=t(1),
                       run_id=R1, data={"decision": value}, source_kind="claude.transcript", adapter_version="1.0.0")
