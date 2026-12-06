"""Stage 3 A6: the Antigravity adapter on synthetic trees: allowlist and planted canaries, usage dedupe and the CHECKPOINT
rule, subagent links, status mapping, tailing, the summaries DB (busy, locked, drift), and source absent."""

import contextlib
import json
import logging
import sqlite3
import time
import tempfile
from collections import Counter
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agents_antigravity_fixtures as ag
import pytest

from core.agents import projections, schema
from core.agents.adapters import antigravity as agm
from core.agents.adapters.antigravity import AntigravitySummariesAdapter, AntigravityTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

NOW = datetime(2026, 11, 16, 10, 5, tzinfo=timezone.utc)  # after the DB grace period, before any quiet end


def clock():
    return NOW


def at(**delta):
    """A clock fixed at NOW + delta (timedelta keywords)."""
    return lambda: NOW + timedelta(**delta)


@pytest.fixture(autouse=True)
def private_temp(tmp_path, monkeypatch):
    """The DB copies go to a temp folder of this test's own, so a check that they are deleted sees only this test's."""
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


def adapters(root, salt, **kw):
    return AntigravityTranscriptAdapter(root, salt, clock=clock, **kw), AntigravitySummariesAdapter(root, salt, clock=clock)


def ingest(root, salt, store, pair=None):
    t, s = pair or adapters(root, salt)
    first = ingest_once(t, store)
    second = ingest_once(s, store)
    return t, s, first, second


def events(store, etype=None, conv=None):
    out = list(store.iter_events())
    if etype:
        out = [e for e in out if e["type"] == etype]
    if conv:
        out = [e for e in out if e["run_id"] == agm.run_id_of(conv)]
    return out


def dump(store) -> str:
    conn = store._conn
    parts = []
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        for row in conn.execute(f"SELECT * FROM {table}").fetchall():
            parts += [str(v) for v in row]
    return "\n".join(parts)


@pytest.fixture
def tree(tmp_path):
    return ag.build_tree(tmp_path / "antigravity")


# --- allowlist and canaries --------------------------------------------------------------------------------------------
def test_no_content_reaches_the_store_or_the_logs(tree, salt, store, caplog):
    caplog.set_level(logging.DEBUG)
    t, s, _, _ = ingest(tree, salt, store)
    text = dump(store)
    for marker in ag.MARKERS:
        assert marker not in text, marker
        assert marker not in caplog.text, marker
    assert "@" not in text and "\\" not in text
    for e in store.iter_events():
        schema.validate_event(e)
        assert not schema.c_fields(e["type"]) & set(e["data"])
        assert e["content_level"] == "none" and e["agent"]["kind"] == "antigravity"
    # content, thinking, error, every tool call's args and the subagent's workspaceUris/role were dropped AND counted
    assert t.stats.dropped_fields >= 8 + 4 + 2 and t.stats.unknown_fields == 0


def test_only_allowlisted_step_keys_are_read(tree, salt, store, monkeypatch):
    seen = []
    real = agm.AntigravityTranscriptAdapter._step

    def spy(self, rec, conv, state):
        seen.append(set(rec))
        return real(self, rec, conv, state)
    monkeypatch.setattr(agm.AntigravityTranscriptAdapter, "_step", spy)
    ingest(tree, salt, store)
    assert seen and any("content" in keys for keys in seen)  # the record has content in memory, it is just never kept
    data_keys = set().union(*(set(e["data"]) for e in store.iter_events()))
    assert data_keys <= {"session_id", "controllable", "agent_type", "spawn_depth", "status", "model", "input", "output",
                         "cache_read", "cache_write", "cost_basis", "billing", "tool_use_id", "tool", "kind", "outcome",
                         "subagent_type", "model_tier", "project_label"}  # enums (A6 add-on); a salted hash (A3b)


def test_unknown_step_keys_and_types_are_counted_not_stored(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(1, 0, 1), new_field="CANARY new"),
                                    ag.step(1, "BRAND_NEW_TYPE", tokens=(5, 0, 5)),
                                    ag.step(2, "a sentence, not a type")])
    t, s = adapters(root, salt)
    ingest_once(t, store)
    assert t.stats.unknown_fields == 1 and t.stats.unknown_types == Counter({"BRAND_NEW_TYPE": 1, "unnamed": 1})
    assert t.stats.tokens_on_other_types == 1  # an unknown type's tokens are not usage
    assert len(events(store, "usage")) == 1 and "CANARY" not in dump(store)


def test_tool_names_are_salted_hashes(tree, salt, store):
    ingest(tree, salt, store)
    tools = events(store, "tool.started", ag.CONV1)
    assert [e["data"]["tool"] for e in tools] == [salt.hash("run_command"), salt.hash("view_file"),
                                                  salt.hash("invoke_subagent")]
    assert [e["data"]["tool_use_id"] for e in tools] == [f"{ag.CONV1}:1:0", f"{ag.CONV1}:1:1", f"{ag.CONV1}:1:2"]


def test_a_secret_shaped_or_odd_value_never_becomes_metadata(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", status=ag.CANARIES["openai"], source=ag.CANARIES["email"],
                                            tokens=("12", 0.5, True), tools=(ag.CANARIES["github"], "", None))])
    t, _ = adapters(root, salt)
    ingest_once(t, store)
    text = dump(store)
    assert "CANARY" not in text and "canary" not in text
    assert t.sanitizer.other_by_field["step_status"] == 1 and t.sanitizer.other_by_field["step_source"] == 1
    assert t.stats.usage_unreadable == 1  # no usable count: no usage event with invented numbers
    assert [e["data"]["tool"] for e in events(store, "tool.started")] == [salt.hash(ag.CANARIES["github"])]


# --- usage: dedupe and the CHECKPOINT rule --------------------------------------------------------------------------------
def test_usage_per_planner_and_checkpoint_step_with_its_own_counts(tree, salt, store):
    ingest(tree, salt, store)
    usage = {e["source"]["native_id"]: e["data"] for e in events(store, "usage", ag.CONV1)}
    assert usage == {f"{ag.CONV1}:{i}": {"model": "other", "input": a, "cache_read": b, "output": c, "cache_write": 0,
                                         "cost_basis": "unknown", "billing": "api"}
                     for i, (a, b, c) in ag.CONV1_USAGE.items()}
    assert len(events(store, "usage")) == 7 and not any("thinking" in e["data"] for e in events(store, "usage"))


def test_the_checkpoint_is_counted_once_and_never_as_a_running_total(tree, salt, store):
    ingest(tree, salt, store)
    totals = projections.usage_by_run(list(store.iter_events()))
    row = totals[agm.run_id_of(ag.CONV1)]
    assert row["input"] == sum(v[0] for v in ag.CONV1_USAGE.values()) == 53010
    assert row["cache_read"] == 9000 and row["output"] == 3505
    checkpoint = [e for e in events(store, "usage", ag.CONV1) if e["source"]["native_id"].endswith(":4")]
    assert len(checkpoint) == 1 and checkpoint[0]["data"]["input"] == 50000


def test_rereads_rewrites_repeated_steps_and_chunk_copies_add_no_usage(tree, salt, store):
    t, s, _, _ = ingest(tree, salt, store)
    before = Counter(e["type"] for e in store.iter_events())
    ingest(tree, salt, store, (t, s))  # a second pass: unchanged files are not even opened
    path = ag.transcript_path(tree, ag.CONV1)
    raw = path.read_bytes()
    path.unlink()
    path.write_bytes(raw + json.dumps(ag.CONV1_STEPS[1]).encode() + b"\n")  # a new file (rewrite) + a repeated step_index
    t2, s2, first, _ = ingest(tree, salt, store, adapters(tree, salt))
    assert t2.stats.files_read == 1 and first.inserted == 0
    assert Counter(e["type"] for e in store.iter_events()) == before
    # the chunk copy of step 1 sits in logs/chunks/ and is never read (the read-scope test proves it): still 4 usage rows
    assert len(events(store, "usage", ag.CONV1)) == 4


def test_a_repeated_step_with_other_tokens_keeps_the_first_and_is_counted(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(1, "PLANNER_RESPONSE", tokens=(10, 0, 1), second=1),
                                    ag.step(1, "PLANNER_RESPONSE", tokens=(10, 0, 1), second=1),  # an exact repeat
                                    ag.step(1, "PLANNER_RESPONSE", tokens=(99, 0, 9), second=1)])  # the same step, other counts
    t, _, _, _ = ingest(root, salt, store)
    usage = events(store, "usage", ag.CONV1)
    assert len(usage) == 1 and usage[0]["data"]["input"] == 10  # never a double count
    assert t.stats.usage_changed == 1


def test_a_rewrite_with_other_content_resets_the_cursor(tree, salt, store):
    t, s, _, _ = ingest(tree, salt, store)
    path = ag.transcript_path(tree, ag.CONV2)
    steps = [ag.step(0, "PLANNER_RESPONSE", tokens=(9, 9, 9), second=50)] + ag.CONV2_STEPS[1:]
    path.write_bytes(b"".join(json.dumps(x).encode() + b"\n" for x in steps))  # same file, other first bytes
    ingest_once(t, store)
    assert t.stats.cursor_resets == 1
    assert {e["source"]["native_id"] for e in events(store, "usage", ag.CONV2)} == {f"{ag.CONV2}:0", f"{ag.CONV2}:1"}


def test_a_partial_last_line_waits_until_it_is_complete(tmp_path, salt, store):
    root = tmp_path / "ag"
    done = json.dumps(ag.step(1, "PLANNER_RESPONSE", tokens=(3, 0, 3))).encode()
    path = ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT")], tail=done[:25])
    t, _ = adapters(root, salt)
    ingest_once(t, store)
    assert events(store, "usage") == [] and t.stats.malformed_lines == 0
    with open(path, "ab") as handle:
        handle.write(done[25:] + b"\n")
    ingest_once(t, store)
    assert len(events(store, "usage")) == 1


def test_an_oversized_line_is_skipped_and_counted(tmp_path, salt, store):
    root = tmp_path / "ag"
    big = ag.step(0, "PLANNER_RESPONSE", tokens=(1, 0, 1), content="x" * 5000)
    ag.write_steps(root, ag.CONV1, [big, ag.step(1, "PLANNER_RESPONSE", tokens=(2, 0, 2))])
    t, _ = adapters(root, salt, max_line_bytes=1000, chunk_size=256)
    ingest_once(t, store)
    assert t.stats.oversized_lines == 1
    assert [e["data"]["input"] for e in events(store, "usage")] == [2]


def test_a_line_split_only_on_newline_keeps_u2028_inside_a_string(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(1, 0, 1), content="a b c\rd")])
    t, _ = adapters(root, salt)
    ingest_once(t, store)
    assert t.stats.malformed_lines == 0 and len(events(store, "usage")) == 1


# --- runs and links -----------------------------------------------------------------------------------------------------------
def test_runs_parents_and_roots_from_subagent_files(tree, salt, store):
    t, _, _, _ = ingest(tree, salt, store)
    starts = {e["run_id"]: e for e in events(store, "run.started")}
    r1, r2, r3, r4 = (agm.run_id_of(c) for c in (ag.CONV1, ag.CONV2, ag.CONV3, ag.CONV4))
    assert set(starts) == {r1, r2, r3, r4, agm.run_id_of(ag.CONV5)}
    assert r1 == schema.make_run_id("antigravity", ag.CONV1)
    assert starts[r1]["parent_run_id"] is None and starts[r1]["root_run_id"] == r1 and starts[r1]["ts"] == ag.stored_ts(0)
    assert (starts[r2]["parent_run_id"], starts[r2]["root_run_id"], starts[r2]["link"]) == (r1, r1, "subagent")
    assert (starts[r3]["parent_run_id"], starts[r3]["root_run_id"], starts[r3]["link"]) == (r2, r1, "subagent")
    assert starts[r2]["data"]["agent_type"] == salt.hash("browser_subagent")
    assert starts[r2]["data"]["spawn_depth"] == 1 and starts[r3]["data"]["spawn_depth"] == 2  # filled in from the DB
    assert starts[r1]["data"]["session_id"] == ag.CONV1
    assert t.stats.subagent_links == 2
    snap = projections.StatusTracker().feed(store.iter_events()).snapshot(NOW)
    assert snap[r3].root_run_id == r1 and snap[r3].parent_run_id == r2


def test_a_forged_subagent_cycle_is_dropped(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT")])
    ag.write_steps(root, ag.CONV2, [ag.step(0, "USER_INPUT")])
    ag.write_subagent(root, ag.CONV1, ag.CONV2)
    ag.write_subagent(root, ag.CONV2, ag.CONV1)  # each claims the other as its child
    ag.write_subagent(root, ag.CONV1, ag.CONV1)  # and one claims itself
    t, _ = adapters(root, salt)
    ingest_once(t, store)
    for e in store.iter_events():
        assert e["parent_run_id"] != e["run_id"]
    assert not all(e["parent_run_id"] for e in events(store, "run.started"))


def test_a_db_only_row_becomes_a_run_after_the_grace_period(tree, salt, store):
    ingest(tree, salt, store)
    only = events(store, "run.started", ag.CONV4)
    assert len(only) == 1 and only[0]["source"]["kind"] == "antigravity.summaries"
    assert only[0]["ts"] == "2026-11-15T09:00:00.000Z"
    fresh = ag.summary_row(ag.conv_id(9), modified="2026-11-16 11:59:30+00:00")  # 30 s old: the transcript may still come
    ag.write_db(tree, ag.DEFAULT_ROWS + [fresh])
    ingest(tree, salt, store)
    assert events(store, "run.started", ag.conv_id(9)) == []


# --- status mapping ---------------------------------------------------------------------------------------------------------
def test_status_observations_and_the_killed_end(tree, salt, store):
    ingest(tree, salt, store)
    status = {(e["run_id"], e["ts"], e["data"]["status"]) for e in events(store, "run.status")}
    r1, r2 = agm.run_id_of(ag.CONV1), agm.run_id_of(ag.CONV2)
    assert (r1, ag.stored_ts(2), "working") in status  # the RUNNING step
    assert (r1, ag.stored_ts(7), "idle") in status  # the last step DONE + the DB's IDLE
    assert (r2, ag.stored_ts(21), "idle") in status
    assert not [s for s in status if s[2].startswith("waiting")]  # no approval signal exists: none is invented
    ended = events(store, "run.ended", ag.CONV3)
    assert len(ended) == 1 and ended[0]["data"] == {"outcome": "cancelled"}
    snap = projections.StatusTracker().feed(store.iter_events()).snapshot(NOW)
    assert snap[r1].status == "idle" and snap[agm.run_id_of(ag.CONV3)].status == "ended"
    assert snap[r2].status == "idle" and snap[r2].outcome == "unknown"  # an ALIVE subagent is not ended
    assert snap[agm.run_id_of(ag.CONV3)].outcome == "cancelled"


def test_an_error_end_records_an_error_and_no_invented_outcome(tree, salt, store):
    _, s, _, _ = ingest(tree, salt, store)
    r5 = agm.run_id_of(ag.CONV5)
    assert [e["data"] for e in events(store, "error", ag.CONV5)] == [{"kind": "tool"}]
    assert [e["data"] for e in events(store, "error", ag.CONV1)] == [{"kind": "harness"}]
    assert events(store, "run.ended", ag.CONV5) == []  # the files never state a failure: outcome stays unknown
    assert not [e for e in events(store, "run.status", ag.CONV5) if e["data"]["status"] == "idle"]  # last step not DONE
    assert s.stats.idle_last_step_not_done == 1
    snap = projections.StatusTracker().feed(store.iter_events()).snapshot(NOW)
    assert snap[r5].outcome == "unknown"


def test_idle_needs_both_the_done_step_and_the_db_idle(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(1, 0, 1))])
    ag.write_db(root, [ag.summary_row(ag.CONV1, status="CASCADE_RUN_STATUS_RUNNING")])
    t, s, _, _ = ingest(root, salt, store)
    assert events(store, "run.status") == [] and s.sanitizer.other_by_field["summary_status"] == 1
    ag.write_db(root, [ag.summary_row(ag.CONV1)])
    s.clock = at(minutes=1)  # past the minimum interval between two copies of a changing DB
    ingest(root, salt, store, (t, s))
    assert [e["data"]["status"] for e in events(store, "run.status")] == ["idle"]


def test_not_fully_idle_is_counted_and_left_unmapped(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(1, 0, 1))])
    ag.write_db(root, [ag.summary_row(ag.CONV1, not_fully_idle=1)])
    _, s, _, _ = ingest(root, salt, store)
    assert s.stats.not_fully_idle == 1
    assert [e["data"]["status"] for e in events(store, "run.status")] == ["idle"]


def test_an_unchanged_source_writes_nothing_and_a_wipe_or_a_restart_keeps_history_wiped(tree, salt, store):
    t, s, _, _ = ingest(tree, salt, store)
    assert list(s.poll(store.get_cursor)) == [] and list(t.poll(store.get_cursor)) == []  # nothing changed: no write
    store.wipe()  # the collector's /wipe: events go, cursors (and so the state cursors) stay
    for adapter in (t, s):
        adapter.forget_emitted()  # what the collector calls after a wipe
    assert ingest_once(t, store).inserted == 0 and ingest_once(s, store).inserted == 0 and store.count() == 0
    t2, s2 = adapters(tree, salt)  # a collector restart: nothing in memory
    assert ingest_once(t2, store).inserted == 0 and ingest_once(s2, store).inserted == 0 and store.count() == 0
    # new activity after the wipe comes in as usual: a new step of CONV1, then the DB's idle for it
    with ag.transcript_path(tree, ag.CONV1).open("ab") as fh:
        fh.write(json.dumps(ag.step(8, "PLANNER_RESPONSE", tokens=(3, 0, 1), second=50)).encode() + b"\n")
    s2.clock = at(minutes=1)
    ag.write_db(tree, ag.DEFAULT_ROWS[:1] + [r for r in ag.DEFAULT_ROWS[1:]])
    ingest(tree, salt, store, (t2, s2))
    got = {(e["type"], e["data"].get("status")) for e in events(store, conv=ag.CONV1)}
    assert got == {("usage", None), ("run.status", "idle")}  # only the new step's events; no history, no run.started
    assert {e["run_id"] for e in events(store)} == {agm.run_id_of(ag.CONV1)}


def test_a_failed_store_re_yields_exactly_what_is_missing(tree, salt, store):
    t, s = adapters(tree, salt)
    ingest_once(t, store)
    first = list(s.poll(store.get_cursor))  # yielded, but the store "fails": nothing (not even the state) is committed
    assert first and first[0].events
    s.forget_emitted()  # the collector's failure path
    again = list(s.poll(store.get_cursor))
    assert [e["event_id"] for b in again for e in b.events] == [e["event_id"] for b in first for e in b.events]
    for batch in again:
        store.append(batch.events, batch.cursor)
    s.forget_emitted()
    assert list(s.poll(store.get_cursor)) == []  # stored now: nothing is yielded twice


# --- S1: quiet ends -----------------------------------------------------------------------------------------------------
def _live(store, conv, now):
    snap = projections.StatusTracker().feed(store.iter_events()).snapshot(now)
    return snap[agm.run_id_of(conv)]


def test_a_quiet_run_ends_unknown_and_a_later_step_reopens_it(tree, salt, store):
    t, s, _, _ = ingest(tree, salt, store)
    last = ag.stored_ts(7)  # CONV1's last step: DONE, and the DB says IDLE
    assert _live(store, ag.CONV1, NOW).status == "idle"
    s.clock = at(minutes=24)  # 10:29: 28 min after the last step (10:00:07) is not yet quiet (30 min)
    assert [e for b in s.poll(store.get_cursor) for e in b.events if e["type"] == "run.ended"] == []
    s.clock = at(minutes=26)  # 10:31: quiet
    ingest_once(s, store)
    ended = [e for e in events(store, "run.ended", ag.CONV1)]
    assert len(ended) == 1 and ended[0]["data"] == {"outcome": "unknown"}
    assert s.stats.quiet_ends == len([e for e in events(store, "run.ended") if e["data"]["outcome"] == "unknown"]) > 1
    assert ended[0]["ts"] == agm._plus_ms(last) and ended[0]["ts"] > last
    row = _live(store, ag.CONV1, NOW + timedelta(minutes=26))
    assert row.status == "ended" and row.outcome == "unknown" and row.status not in projections.LIVE_STATUSES
    # a new step at 10:50, then the DB's IDLE again: the newer observation reopens the run
    with ag.transcript_path(tree, ag.CONV1).open("ab") as fh:
        fh.write(json.dumps(ag.step(8, "PLANNER_RESPONSE", tokens=(3, 0, 1), created_at="2026-11-16T10:50:00Z"))
                 .encode() + b"\n")
    s.clock = at(minutes=46)  # 10:51
    ingest(tree, salt, store, (t, s))
    assert _live(store, ag.CONV1, NOW + timedelta(minutes=46)).status == "idle"
    s.clock = at(minutes=81)  # 11:26: quiet again, with a new end (the key names the step it follows)
    ingest_once(s, store)
    ended = sorted(e["ts"] for e in events(store, "run.ended", ag.CONV1))
    assert ended == [agm._plus_ms(last), "2026-11-16T10:50:00.001Z"]
    assert _live(store, ag.CONV1, NOW + timedelta(minutes=81)).status == "ended"


def test_a_last_step_still_running_ends_after_the_longer_bound(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT"), ag.step(1, "PLANNER_RESPONSE", status="RUNNING")])
    ag.write_db(root, [ag.summary_row(ag.CONV1)])
    t, s, _, _ = ingest(root, salt, store)
    s.clock = at(hours=1)  # 11:05: an hour after a RUNNING step is not quiet yet
    ingest_once(s, store)
    assert _live(store, ag.CONV1, NOW + timedelta(hours=1)).status == "working"
    s.clock = at(hours=2)  # 12:05: past the 2 h bound for a step left RUNNING (the IDE crashed or was killed)
    ingest_once(s, store)
    row = _live(store, ag.CONV1, NOW + timedelta(hours=2))
    assert row.status == "ended" and row.outcome == "unknown"


def test_a_killed_run_gets_no_quiet_end_and_a_db_only_run_does(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(1, 0, 1))])
    ag.write_db(root, [ag.summary_row(ag.CONV1, killed=1), ag.summary_row(ag.CONV4)])  # CONV4: no transcript at all
    t, s = adapters(root, salt)
    s.clock = at(hours=3)
    ingest_once(t, store)
    ingest_once(s, store)
    assert [e["data"] for e in events(store, "run.ended", ag.CONV1)] == [{"outcome": "cancelled"}]
    ended = events(store, "run.ended", ag.CONV4)
    assert [e["data"] for e in ended] == [{"outcome": "unknown"}]
    assert ended[0]["ts"] == agm._plus_ms(agm.parse_seconds("2026-11-16 10:01:00.1234567+00:00"))


# --- the summaries DB -----------------------------------------------------------------------------------------------------
def test_a_busy_or_locked_db_is_try_next_poll(tree, salt, store):
    t, s = adapters(tree, salt)
    ingest_once(t, store)
    db = tree / "conversation_summaries.db"
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("UPDATE conversation_summaries SET step_count = step_count + 1")  # a rollback journal now exists
        try:
            assert (tree / agm.SUMMARIES_JOURNAL).exists()
            assert list(s.poll(store.get_cursor)) == []
        finally:
            writer.execute("ROLLBACK")
    assert s.stats.db_busy == 1 and s.stats.db_copies == 0 and sum(s.stats.db_errors.values()) == 0
    assert ingest_once(s, store).inserted > 0  # the next poll reads it


def test_a_db_written_during_the_copy_is_try_next_poll(tree, salt, store, monkeypatch):
    t, s = adapters(tree, salt)
    ingest_once(t, store)
    real, calls = s._sig, []

    def changing(path):  # the second look (after the copy) sees a newer file
        calls.append(path)
        sig = real(path)
        return (sig[0], sig[1] + 1) if sig and len(calls) > 2 else sig
    monkeypatch.setattr(s, "_sig", changing)
    assert list(s.poll(store.get_cursor)) == [] and s.stats.db_busy == 1 and s.stats.db_copies == 0
    monkeypatch.setattr(s, "_sig", real)
    assert ingest_once(s, store).inserted > 0 and s.stats.db_copies == 1
    assert list(tmp_copies()) == []  # every private copy is deleted


def test_a_same_size_write_with_the_old_mtime_is_still_seen(tmp_path, salt, store):
    root = tmp_path / "ag"  # (size, mtime_ns) alone would reuse the old rows: the DB header's change counter moved
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(1, 0, 1))])
    db = ag.write_db(root, [ag.summary_row(ag.CONV1)])
    t, s, _, _ = ingest(root, salt, store)
    before = os.stat(db)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE conversation_summaries SET killed = 1")
        conn.commit()
    os.utime(db, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert os.stat(db).st_size == before.st_size and os.stat(db).st_mtime_ns == before.st_mtime_ns
    s.clock = at(minutes=1)
    ingest_once(s, store)
    assert [e["data"] for e in events(store, "run.ended", ag.CONV1)] == [{"outcome": "cancelled"}]


def test_a_torn_copy_fails_the_quick_check_and_is_try_next_poll(tree, salt, store, monkeypatch):
    import io
    t, s = adapters(tree, salt)
    ingest_once(t, store)
    real = agm._fileio.open_shared_read

    def torn(path):
        with real(path) as fh:
            data = fh.read()
        if str(path).endswith(agm.SUMMARIES_DB) and len(data) > 4096:
            data = data[:4096] + bytes(b ^ 0x5A for b in data[4096:8192]) + data[8192:]  # page 2 half-written
        return io.BytesIO(data)
    monkeypatch.setattr(agm._fileio, "open_shared_read", torn)
    assert list(s.poll(store.get_cursor)) == [] and s.stats.db_torn == 1 and sum(s.stats.db_errors.values()) == 0
    monkeypatch.setattr(agm._fileio, "open_shared_read", real)
    assert ingest_once(s, store).inserted > 0


def test_a_db_that_keeps_changing_is_copied_at_most_every_30_s(tree, salt, store):
    t, s, _, _ = ingest(tree, salt, store)
    assert s.stats.db_copies == 1
    for seconds, copies in ((10, 1), (20, 1), (31, 2), (40, 2)):
        ag.write_db(tree, ag.DEFAULT_ROWS + [ag.summary_row(ag.conv_id(10 + seconds))])
        s.clock = at(seconds=seconds)
        ingest_once(s, store)
        assert s.stats.db_copies == copies, seconds
    assert s.stats.db_deferred == 3  # at 10, 20 and 40 s (9 s after the copy at 31 s)


def test_the_copy_folder_is_swept_at_start_and_a_failed_cleanup_is_counted(tree, salt, store, monkeypatch):
    copies = tree.parent / "copies"
    (copies / (agm.COPY_PREFIX + "left-by-a-crash")).mkdir(parents=True)
    (copies / (agm.COPY_PREFIX + "left-by-a-crash") / "summaries.db").write_bytes(b"x")
    (copies / "unrelated").mkdir()
    t = AntigravityTranscriptAdapter(tree, salt, clock=clock)
    s = AntigravitySummariesAdapter(tree, salt, clock=clock, copy_dir=copies)
    assert sorted(p.name for p in copies.iterdir()) == ["unrelated"] and s.stats.copies_swept == 1
    ingest_once(t, store)
    assert ingest_once(s, store).inserted > 0 and sorted(p.name for p in copies.iterdir()) == ["unrelated"]
    assert list(tmp_copies()) == []  # copy_dir is used, not the system temp folder
    monkeypatch.setattr(agm.shutil, "rmtree", lambda *a, **k: None)
    s.forget_emitted()
    s._copy_sig = None  # force a new copy
    s.clock = at(minutes=1)
    list(s.poll(store.get_cursor))
    assert s.stats.copy_cleanup_failed == 1


def tmp_copies():
    copies = list(Path(tempfile.gettempdir()).glob("mc-antigravity-db-*"))
    assert "temp" == Path(tempfile.gettempdir()).name  # the private_temp fixture is in force
    return copies


def _wal_db(root: Path, rows) -> sqlite3.Connection:
    """The IDE's case: a WAL database whose newest rows live only in -wal (no checkpoint yet)."""
    ag.write_db(root, rows[:1])
    conn = sqlite3.connect(root / "conversation_summaries.db", isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    cols = ", ".join(rows[1])
    conn.execute(f"INSERT INTO conversation_summaries ({cols}) VALUES ({', '.join('?' * len(rows[1]))})",
                 tuple(rows[1].values()))
    return conn


def _listing(root: Path) -> list:
    return sorted((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in root.iterdir() if p.is_file())


def test_a_live_wal_db_is_read_from_a_copy_and_nothing_beside_it_changes(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT"), ag.step(1, "PLANNER_RESPONSE", tokens=(5, 0, 1))])
    ide = _wal_db(root, [ag.summary_row(ag.CONV2), ag.summary_row(ag.CONV1, killed=1)])  # CONV1's row is only in -wal
    try:
        assert (root / agm.SUMMARIES_WAL).stat().st_size > 0
        before = _listing(root)
        t, s = adapters(root, salt)
        ingest_once(t, store)
        ingest_once(s, store)
        assert _listing(root) == before  # no -shm, -wal or journal written, resized or touched by the adapter
        assert len(events(store, "run.ended", ag.CONV1)) == 1  # the WAL-only row was read
        assert s.stats.db_copies == 1 and s.stats.db_busy == 0 and sum(s.stats.db_errors.values()) == 0
        ingest_once(s, store)
        assert s.stats.db_copies == 1  # unchanged files: the rows are reused, nothing is copied again
    finally:
        ide.close()
    assert list(tmp_copies()) == []


def test_a_closed_wal_db_gets_no_side_files(tmp_path, salt, store):
    root = tmp_path / "ag"  # the review's repro: a WAL database with the IDE closed (no -wal or -shm on disk)
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT")])
    _wal_db(root, [ag.summary_row(ag.CONV2), ag.summary_row(ag.CONV1)]).close()
    assert sorted(p.name for p in root.iterdir() if p.is_file()) == ["conversation_summaries.db"]
    before = _listing(root)
    _, s = adapters(root, salt)
    ingest_once(s, store)
    assert _listing(root) == before and s.stats.db_rows == 2 and s.stats.db_copies == 1


def test_a_db_that_is_not_a_db_is_counted(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT")])
    (root / "conversation_summaries.db").write_bytes(b"not a database " * 100)
    _, s = adapters(root, salt)
    assert list(s.poll(store.get_cursor)) == [] and sum(s.stats.db_errors.values()) == 1


def test_a_killed_top_level_conversation_is_cancelled_by_the_db_alone(tmp_path, salt, store):
    root = tmp_path / "ag"  # no subagent file names it, so only the summaries DB can end it
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT"), ag.step(1, "PLANNER_RESPONSE", tokens=(5, 0, 1))])
    ag.write_db(root, [ag.summary_row(ag.CONV1, killed=1)])
    ingest(root, salt, store)
    ended = events(store, "run.ended", ag.CONV1)
    assert len(ended) == 1 and ended[0]["data"] == {"outcome": "cancelled"}
    assert projections.StatusTracker().feed(store.iter_events()).snapshot(NOW)[agm.run_id_of(ag.CONV1)].outcome == "cancelled"


ENDLESS = "WITH RECURSIVE r(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM r) SELECT 'c' || x AS conversation_id FROM r WHERE x < 0"


@pytest.mark.parametrize("variant", ["endless_view", "generated", "virtual", "virtual_no_hidden"])
def test_a_summaries_object_that_is_not_a_plain_table_is_refused_without_being_queried(tmp_path, salt, store, variant):
    """A8 (security review H1): a view over an endless recursive query never yields the row LIMIT counts; it wedged the
    collector's one writer thread, at every restart. Only an ordinary table without generated columns is read."""
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV3, ag.CONV3_STEPS)
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(root / "conversation_summaries.db")) as conn:
        if variant == "endless_view":
            conn.execute(f"CREATE VIEW conversation_summaries AS {ENDLESS}")
        elif variant == "generated":
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, "
                         "big BLOB GENERATED ALWAYS AS (zeroblob(100000000)) VIRTUAL)")
            conn.execute("INSERT INTO conversation_summaries (conversation_id) VALUES (?)", (ag.CONV3,))
        elif variant == "virtual":  # fts5: also has hidden columns
            conn.execute("CREATE VIRTUAL TABLE conversation_summaries USING fts5(conversation_id)")
        else:  # rtree: a virtual table with no hidden column, so only the VIRTUAL check refuses it
            conn.execute("CREATE VIRTUAL TABLE conversation_summaries USING rtree(conversation_id, a, b)")
            conn.execute("INSERT INTO conversation_summaries VALUES (1, 0, 1)")
        conn.commit()
    started = time.monotonic()
    t, s, _, _ = ingest(root, salt, store)
    assert time.monotonic() - started < 30
    assert s.stats.db_refused >= 1 and s.stats.db_timeouts == 0 and events(store, "run.ended", ag.CONV3) == []
    assert len(events(store, "run.started")) >= 1  # the transcripts are still read


def test_a_summaries_statement_past_the_deadline_is_interrupted_and_counted(tmp_path, salt, store, monkeypatch):
    """A8 (H1): the wall-clock deadline on every statement, here on a plain table whose read is made slow on purpose."""
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV3, ag.CONV3_STEPS)
    ag.write_db(root, [ag.summary_row(ag.CONV3, killed=1)])
    monkeypatch.setattr(agm, "DB_QUERY_DEADLINE_S", 0.0)  # every statement is already past it
    monkeypatch.setattr(agm, "DB_DEADLINE_BYTES_PER_S", float("inf"))  # (fix round) and the size adds nothing
    monkeypatch.setattr(agm, "DB_PROGRESS_STEPS", 1)  # and the handler is asked at every step
    t, s, _, _ = ingest(root, salt, store)
    assert s.stats.db_timeouts >= 1 and events(store, "run.ended", ag.CONV3) == []
    assert s.stats.as_counts()["db_timeouts"] == s.stats.db_timeouts  # the collector's health drift carries it


def test_the_summaries_deadline_grows_with_the_copy_so_a_big_file_is_not_cut_off(tmp_path, salt, store, monkeypatch):
    """(fix round, review 7) the floor plus 1 s per 16 MB of the copy and its -wal: the cap (256 MB) gets 21 s."""
    copy = tmp_path / "summaries.db"
    assert agm.db_deadline_s(copy) == agm.DB_QUERY_DEADLINE_S  # nothing there: the floor
    copy.write_bytes(b"x" * (2 * 1024 * 1024))
    (tmp_path / "summaries.db-wal").write_bytes(b"x" * (2 * 1024 * 1024))
    assert agm.db_deadline_s(copy) == agm.DB_QUERY_DEADLINE_S + 0.25
    assert agm.DB_QUERY_DEADLINE_S + agm.MAX_DB_BYTES / agm.DB_DEADLINE_BYTES_PER_S == 21.0
    # a floor that alone would cut the query off is lifted by the file's own size
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV3, ag.CONV3_STEPS)
    ag.write_db(root, [ag.summary_row(ag.CONV3, killed=1)])
    monkeypatch.setattr(agm, "DB_QUERY_DEADLINE_S", 0.0)
    monkeypatch.setattr(agm, "DB_DEADLINE_BYTES_PER_S", 1.0)  # 1 s per byte: thousands of seconds for this file
    monkeypatch.setattr(agm, "DB_PROGRESS_STEPS", 1)
    t, s, _, _ = ingest(root, salt, store)
    assert s.stats.db_timeouts == 0 and s.stats.db_rows >= 1


def test_an_over_long_value_in_the_summaries_table_is_refused_not_read(tmp_path, salt, store, monkeypatch):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV3, ag.CONV3_STEPS)
    ag.write_db(root, [ag.summary_row(ag.CONV3, killed=1)])
    monkeypatch.setattr(agm, "DB_MAX_VALUE_BYTES", 8)  # shorter than any conversation id
    t, s, _, _ = ingest(root, salt, store)
    assert sum(s.stats.db_errors.values()) >= 1 and events(store, "run.ended", ag.CONV3) == []


@pytest.mark.parametrize("variant", ["extra", "missing", "renamed", "no_table", "no_id"])
def test_db_column_drift_reads_named_columns_only_and_is_counted(tmp_path, salt, store, variant):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV3, ag.CONV3_STEPS)
    rows = [ag.summary_row(ag.CONV3, killed=1)]
    if variant == "extra":
        ag.write_db(root, [r | {"brand_new": "CANARY"} for r in rows], columns=ag.FULL_COLUMNS + ("brand_new",))
    elif variant == "missing":
        ag.write_db(root, rows, columns=tuple(c for c in ag.FULL_COLUMNS if c != "killed"))
    elif variant == "renamed":
        ag.write_db(root, rows, rename={"status": "run_status"})
    elif variant == "no_id":
        ag.write_db(root, rows, rename={"conversation_id": "conv_id"})
    else:
        with contextlib.closing(sqlite3.connect(root / "conversation_summaries.db")) as conn:
            conn.execute("CREATE TABLE other (x)")
            conn.commit()
    t, s, _, _ = ingest(root, salt, store)
    ended = events(store, "run.ended", ag.CONV3)
    idle = [e for e in events(store, "run.status") if e["data"]["status"] == "idle"]
    if variant == "extra":
        assert s.stats.db_extra_columns == 1 and len(ended) == 1 and len(idle) == 1
    elif variant == "missing":
        assert s.stats.db_missing_columns == 1 and ended == [] and len(idle) == 1
    elif variant == "renamed":
        assert s.stats.db_missing_columns == 1 and s.stats.db_extra_columns == 1 and len(ended) == 1 and idle == []
    elif variant == "no_id":
        assert s.stats.db_missing_columns == 1 and ended == [] and idle == []
    else:
        assert s.stats.db_no_table == 1 and ended == []
    assert "CANARY" not in dump(store) and sum(s.stats.db_errors.values()) == 0


def test_bad_db_rows_are_counted_and_skipped(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "PLANNER_RESPONSE", tokens=(1, 0, 1))])
    rows = [ag.summary_row("../../etc/passwd"), ag.summary_row(None), ag.summary_row(ag.CONV1, parent="a/b", killed=7,
                                                                                       modified="yesterday")]
    ag.write_db(root, rows)
    _, s, _, _ = ingest(root, salt, store)
    assert s.stats.db_bad_rows == 2 and s.stats.bad_ts == 1
    assert s.sanitizer.other_by_field["parent_conversation_id"] == 1 and s.sanitizer.other_by_field["killed"] == 1
    assert events(store, "run.ended") == [] and "passwd" not in dump(store)


# --- source absent and odd trees ----------------------------------------------------------------------------------------------
def test_a_missing_antigravity_folder_is_source_absent_not_an_error(tmp_path, salt, store):
    t, s = adapters(tmp_path / "nowhere", salt)
    assert ingest_once(t, store).events == 0 and ingest_once(s, store).events == 0
    assert t.stats.source_absent == 1 and s.stats.source_absent == 1
    assert t.stats.read_errors == 0 and sum(t.stats.record_errors.values()) == 0


def test_a_tree_without_a_db_or_without_transcripts(tmp_path, salt, store):
    root = ag.build_tree(tmp_path / "ag", db=False)
    t, s, first, second = ingest(root, salt, store)
    assert first.inserted > 0 and second.events == 0 and s.stats.db_absent == 1
    empty = tmp_path / "empty"
    ag.write_db(empty)
    (empty / "brain").mkdir()
    with Store(":memory:", salt) as other:  # a fresh store: cursor ids depend on the relative path only
        t2, s2, first2, second2 = ingest(empty, salt, other)
    assert first2.events == 0 and s2.stats.idle_without_transcript == 5


def test_timestamps_are_seconds_and_bad_ones_are_counted():
    assert agm.parse_seconds("2026-11-16T10:11:12Z") == "2026-11-16T10:11:12.000Z"
    assert agm.parse_seconds("2026-11-16 10:11:12.1234567+01:00") == "2026-11-16T09:11:12.000Z"
    assert agm.parse_seconds("2026-11-16 10:11:12.999+00:00") == "2026-11-16T10:11:12.000Z"
    for bad in ("2026-11-16T10:11:12", "2026-13-01T00:00:00Z", "1999-01-01T00:00:00Z", 12, None, "x" * 50,
                "2026-11-16T10:11:12Z\n"):
        assert agm.parse_seconds(bad) is None


def test_a_step_with_a_bad_time_uses_the_last_good_one_and_one_with_no_index_is_skipped(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT"), ag.step(1, "PLANNER_RESPONSE", tokens=(1, 0, 1)) | {"created_at": "soon"},
                                    ag.step(2, "PLANNER_RESPONSE", tokens=(2, 0, 2)) | {"step_index": "two"}])
    t, _ = adapters(root, salt)
    ingest_once(t, store)
    assert [(e["ts"], e["data"]["input"]) for e in events(store, "usage")] == [(ag.stored_ts(0), 1)]
    assert t.stats.bad_ts == 1 and t.stats.no_native_key == 1


def test_malformed_lines_carrying_canaries_leave_no_trace(tmp_path, salt, store, caplog):
    caplog.set_level(logging.DEBUG)
    root = tmp_path / "ag"
    path = ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT")])
    with open(path, "ab") as handle:
        handle.write(b'{"content": "CANARY ' + ag.CANARIES["openai"].encode() + b'"\n[1, "CANARY"]\n{"step_index": NaN}\n')
    t, _ = adapters(root, salt)
    ingest_once(t, store)
    assert t.stats.malformed_lines == 3 and "CANARY" not in caplog.text and "CANARY" not in dump(store)


def test_a_bug_in_one_step_is_logged_by_type_only(tmp_path, salt, store, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    root = ag.build_tree(tmp_path / "ag")

    def explode(self, rec, conv, state):
        raise KeyError("CANARY " + json.dumps(rec))
    monkeypatch.setattr(agm.AntigravityTranscriptAdapter, "_step", explode)
    t, _ = adapters(root, salt)
    ingest_once(t, store)
    assert t.stats.record_errors["KeyError"] > 0
    assert "KeyError" in caplog.text and "CANARY" not in caplog.text and "canary" not in caplog.text


def test_cursor_extra_holds_reduced_values_only(tree, salt, store):
    ingest(tree, salt, store)
    kinds = set()
    for (extra,) in store._conn.execute("SELECT extra FROM cursors"):
        doc = json.loads(extra)
        if set(doc) == {"emitted"}:  # a state cursor: run ids -> short event ids (+ a data digest, A3b), nothing else
            kinds.add("state")
            assert all(schema.UUID_RX.fullmatch(run) and all(re.fullmatch(r"[0-9a-f]{20}(:[0-9a-f]{8})?", i) for i in ids)
                       for run, ids in doc["emitted"].items())
            continue
        kinds.add("file")
        assert set(doc) - {"spawns"} == {"started", "skipping", "last_status", "last_ts", "last_index", "first_ts"}
        for calls in doc.get("spawns", {}).values():  # invoke_subagent calls: enums and a ts only (A6 add-on)
            for kind, tier, ts in calls.values():
                assert kind in schema.SUBAGENT_TYPES | {None} and tier in schema.MODEL_TIERS | {None}
                assert schema.TS_RX.fullmatch(ts)
        assert doc["last_status"] in agm.STEP_STATUSES | {None}
    assert kinds == {"state", "file"}
    assert "CANARY" not in dump(store)


def test_health_counts_hold_numbers_only(tree, salt, store):
    t, s, _, _ = ingest(tree, salt, store)
    for adapter in (t, s):
        counts = adapter.stats.as_counts(adapter.sanitizer)
        assert all(type(v) is int for v in counts.values())
        assert not [k for k in counts if "CANARY" in k or "canary" in k or "/" in k]


def test_the_db_is_read_with_named_columns_only_never_the_fts_or_parents_tables(tree, salt, store, monkeypatch):
    statements, uris = [], []
    real_connect = sqlite3.connect

    class Spy:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            statements.append(sql)
            return self._conn.execute(sql, *args)

        def close(self):
            self._conn.close()

        def __getattr__(self, name):  # A8 (H1): the deadline and the length limit are set on the real connection
            return getattr(self._conn, name)

    def connect(database, *args, **kwargs):
        if "mc-antigravity-db-" not in str(database):  # e.g. coverage's own data file
            return real_connect(database, *args, **kwargs)
        uris.append(database)
        return Spy(real_connect(database, *args, **kwargs))
    monkeypatch.setattr(agm.sqlite3, "connect", connect)
    t, s = adapters(tree, salt)
    ingest_once(t, store)
    ingest_once(s, store)
    assert uris and all(Path(u).name == "summaries.db" and Path(tree) not in Path(u).parents for u in uris)
    selects = [x for x in statements if x.upper().startswith("SELECT") and "sqlite_master" not in x]
    assert len(selects) == 1  # (A8: plus one look at sqlite_master, which names the objects and reads no row)
    selected = selects[0][len("SELECT "):selects[0].index(" FROM ")].replace('"', "").split(", ")
    assert set(selected) <= set(agm.SUMMARY_COLUMNS) and "conversation_id" in selected
    for sql in statements:
        assert "*" not in sql and "fts" not in sql.lower() and "conversation_parents" not in sql
        # A3b: workspace_uris is read (hashed at once, never stored); title only while the titles opt-in is on (off here)
        assert not any(c in sql for c in ("title", "preview", "agent_name", "raw_summary"))
        assert sql.split()[0].upper() in ("SELECT", "PRAGMA")


def test_the_db_fill_in_run_started_carries_the_first_step_time(tree, salt):
    with Store(":memory:", salt) as transcripts, Store(":memory:", salt) as db_only:
        t, s = adapters(tree, salt)
        ingest_once(t, transcripts)  # the transcript cursors (first_ts) live here
        events = [e for b in s.poll(transcripts.get_cursor) for e in b.events
                  if e["type"] == "run.started" and e["run_id"] == agm.run_id_of(ag.CONV1)]
        assert [e["ts"] for e in events] == [ag.stored_ts(0)]  # the real start, not the last step (S2)
        assert db_only.count() == 0


def test_a_failed_quick_check_is_try_next_poll(tree, salt, store, monkeypatch):
    t, s = adapters(tree, salt)
    ingest_once(t, store)
    real = sqlite3.connect

    class Rows(list):
        def fetchall(self):
            return list(self)

    class Checked:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if sql == "PRAGMA quick_check":
                return Rows([("*** in database main *** page 7: btreeInitPage() error",)])
            return self._conn.execute(sql, *args)

        def close(self):
            self._conn.close()

        def __getattr__(self, name):  # A8 (H1): the deadline and the length limit are set on the real connection
            return getattr(self._conn, name)

    monkeypatch.setattr(agm.sqlite3, "connect",
                        lambda db, *a, **k: Checked(real(db, *a, **k)) if "mc-antigravity-db-" in str(db) else real(db, *a, **k))
    assert list(s.poll(store.get_cursor)) == [] and s.stats.db_torn == 1 and sum(s.stats.db_errors.values()) == 0


def test_unchanged_files_are_not_copied_again_however_long_it_waits(tree, salt, store):
    t, s, _, _ = ingest(tree, salt, store)
    assert s.stats.db_copies == 1
    for minutes in (1, 10, 60):
        s.clock = at(minutes=minutes)
        ingest_once(s, store)
    assert s.stats.db_copies == 1 and s.stats.db_deferred == 0


def test_the_copy_goes_to_the_given_folder_not_the_system_temp(tree, salt, store, tmp_path, private_temp, monkeypatch):
    copies = tmp_path / "copies"
    copies.mkdir()
    s = AntigravitySummariesAdapter(tree, salt, clock=clock, copy_dir=copies)
    seen = []
    real = s._query
    monkeypatch.setattr(s, "_query", lambda copy: seen.append(copy.parent.parent) or real(copy))
    ingest_once(s, store)
    assert seen == [copies] and s.stats.db_copies == 1
    assert list(private_temp.iterdir()) == [] and list(copies.iterdir()) == []  # nothing in temp, the copy deleted


@pytest.mark.parametrize("name, field", [("SQLITE_BUSY", "db_busy"), ("SQLITE_LOCKED_SHAREDCACHE", "db_busy"),
                                         ("SQLITE_CORRUPT", "db_torn"), ("SQLITE_IOERR", None)])
def test_sqlite_errors_on_the_copy_are_sorted_by_name(tree, salt, name, field):
    s = AntigravitySummariesAdapter(tree, salt, clock=clock)
    error = sqlite3.OperationalError("x")
    error.sqlite_errorname = name
    s._db_error(error)
    counts = {"db_busy": s.stats.db_busy, "db_torn": s.stats.db_torn}
    if field is None:
        assert counts == {"db_busy": 0, "db_torn": 0} and s.stats.db_errors == {"OperationalError": 1}
    else:
        assert counts[field] == 1 and sum(counts.values()) == 1 and sum(s.stats.db_errors.values()) == 0
