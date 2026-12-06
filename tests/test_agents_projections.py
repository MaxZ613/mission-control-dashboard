"""Projections v0: runs and usage totals per run, root and UTC day, rebuilt from the event log."""

import agents_fixtures as fx
import pytest

from core.agents import projections
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.schema import build_event, make_run_id
from core.agents.store import Store

KIND = "claude-code"


def ev(etype, run, key, ts, data, *, root=None, parent=None, link=None):
    return build_event(etype, agent_kind=KIND, native_key=key, ts=ts, observed_ts=ts, run_id=make_run_id(KIND, run),
                       root_run_id=make_run_id(KIND, root or run), parent_run_id=make_run_id(KIND, parent) if parent else None,
                       link=link, data=data, source_kind="claude.transcript", adapter_version="1.0.0")


def usage(run, key, ts, i=1, o=1, model="claude-sonnet-5-5", **kw):
    return ev("usage", run, key, ts, {"model": model, "input": i, "output": o, "cache_read": 10, "cache_write": 20,
                                      "cost_basis": "unknown", "billing": "subscription"}, **kw)


def rid(name):
    return make_run_id(KIND, name)


def test_runs_have_ids_parent_root_start_last_seen_outcome_and_model():
    events = [
        ev("run.started", "s", "s", "2026-11-15T10:00:00.000Z", {"model": "claude-haiku-5-5"}),
        usage("s", "m1", "2026-11-15T10:05:00.000Z", model="claude-sonnet-5-5"),
        usage("s", "m2", "2026-11-15T10:09:00.000Z", model="claude-opus-5-5"),
        ev("run.ended", "s", "s", "2026-11-15T10:10:00.000Z", {"outcome": "success"}),
        usage("sub", "m3", "2026-11-15T10:06:00.000Z", root="s", parent="s", link="subagent"),
        ev("error", "other", "e1", "2026-11-15T09:00:00.000Z", {"kind": "api"}),
    ]
    rows = projections.runs(events)
    s = rows[rid("s")]
    assert (s.parent_run_id, s.root_run_id, s.link, s.start, s.last_seen, s.outcome, s.model, s.events) == \
        (None, rid("s"), None, "2026-11-15T10:00:00.000Z", "2026-11-15T10:10:00.000Z", "success", "claude-opus-5-5", 4)
    sub = rows[rid("sub")]
    assert (sub.parent_run_id, sub.root_run_id, sub.link, sub.outcome) == (rid("s"), rid("s"), "subagent", "unknown")
    assert rows[rid("other")].start == rows[rid("other")].last_seen and rows[rid("other")].model is None
    assert rows[rid("s")].agent_kind == KIND


def test_run_started_model_only_fills_a_gap_and_never_beats_usage():
    only_started = [ev("run.started", "a", "a", "2026-11-15T10:00:00.000Z", {"model": "claude-haiku-5-5"})]
    assert projections.runs(only_started)[rid("a")].model == "claude-haiku-5-5"
    later_started = [usage("a", "m1", "2026-11-15T10:00:00.000Z"),
                     ev("run.started", "a", "a", "2026-11-15T11:00:00.000Z", {"model": "claude-haiku-5-5"})]
    assert projections.runs(later_started)[rid("a")].model == "claude-sonnet-5-5"


def test_the_latest_run_ended_wins_when_a_run_reopens():
    events = [ev("run.ended", "a", "k1", "2026-11-15T10:00:00.000Z", {"outcome": "fail"}),
              ev("run.ended", "a", "k2", "2026-11-15T09:00:00.000Z", {"outcome": "success"})]
    assert projections.runs(events)[rid("a")].outcome == "fail"


def test_usage_totals_per_run_per_root_and_per_utc_day():
    events = [
        usage("a", "m1", "2026-11-15T23:59:59.999Z", i=1, o=2),
        usage("a", "m2", "2026-11-16T00:00:00.000Z", i=10, o=20),
        usage("b", "m3", "2026-11-16T12:00:00.000Z", i=100, o=200),
        usage("a-sub", "m4", "2026-11-16T13:00:00.000Z", i=1000, o=2000, root="a", parent="a", link="subagent"),
    ]
    by_run = projections.usage_by_run(events)
    assert by_run[rid("a")] == {"input": 11, "output": 22, "cache_read": 20, "cache_write": 40, "requests": 2}
    assert by_run[rid("a-sub")]["input"] == 1000
    by_root = projections.usage_by_root(events)
    assert by_root[rid("a")]["input"] == 1011 and by_root[rid("b")]["input"] == 100 and len(by_root) == 2
    by_day = projections.usage_by_day(events)
    assert by_day["2026-11-15"]["input"] == 1 and by_day["2026-11-16"]["input"] == 1110
    assert by_day["2026-11-16"]["requests"] == 3 and sorted(by_day) == ["2026-11-15", "2026-11-16"]


def test_the_same_event_passed_twice_counts_once():
    event = usage("a", "m1", "2026-11-15T10:00:00.000Z", i=5)
    assert projections.usage_by_run([event, event, dict(event)])[rid("a")]["input"] == 5
    assert projections.runs([event, event])[rid("a")].events == 1


def test_summaries_add_to_live_events_per_run_root_and_day():
    summary = ev("run.summary", "a", "a:0", "2026-11-10T10:00:00.000Z", {
        "first_ts": "2026-11-09T10:00:00.000Z", "events": 7, "replaces_through_seq": 7, "input": 30, "output": 3, "cache_read": 0, "cache_write": 0,
        "tool_calls": 0, "errors": 0, "outcome": "success", "model": "claude-opus-5-5",
        "days": [["2026-11-09", 10, 1, 0, 0], ["2026-11-10", 20, 2, 0, 0]]})
    events = [summary, usage("a", "m9", "2026-11-15T10:00:00.000Z", i=5, o=5)]
    assert projections.usage_by_run(events)[rid("a")]["input"] == 35
    assert projections.usage_by_root(events)[rid("a")]["output"] == 8
    by_day = projections.usage_by_day(events)
    assert by_day["2026-11-09"]["input"] == 10 and by_day["2026-11-10"]["input"] == 20 and by_day["2026-11-15"]["input"] == 5
    row = projections.runs(events)[rid("a")]
    assert (row.start, row.last_seen, row.outcome, row.events, row.model) == \
        ("2026-11-09T10:00:00.000Z", "2026-11-15T10:00:00.000Z", "success", 8, "claude-sonnet-5-5")


def test_a_summary_alone_gives_a_run_with_its_outcome_and_model():
    summary = ev("run.summary", "a", "a:0", "2026-11-10T10:00:00.000Z", {
        "first_ts": "2026-11-09T10:00:00.000Z", "events": 7, "replaces_through_seq": 7, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0,
        "tool_calls": 0, "errors": 0, "outcome": "fail", "model": "claude-opus-5-5", "days": []})
    row = projections.runs([summary])[rid("a")]
    assert (row.outcome, row.model, row.events) == ("fail", "claude-opus-5-5", 7)
    unknown = dict(summary)
    unknown["data"] = {**summary["data"], "outcome": "unknown"}
    assert projections.runs([unknown])[rid("a")].outcome == "unknown"


def test_projections_rebuild_identically_from_the_store(tmp_path):
    root = tmp_path / "claude"
    fx.build_tree(root)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(root, salt), store, force_flush=True)
        first = (projections.runs(store.iter_events()), projections.usage_by_run(store.iter_events()),
                 projections.usage_by_root(store.iter_events()), projections.usage_by_day(store.iter_events()))
        again = (projections.runs(store.iter_events()), projections.usage_by_run(store.iter_events()),
                 projections.usage_by_root(store.iter_events()), projections.usage_by_day(store.iter_events()))
    assert first == again
    runs, by_run, by_root, by_day = first
    main, sub = rid_for(fx.SESSION), make_run_id(KIND, fx.SESSION, fx.AGENT)
    assert runs[sub].parent_run_id == main and runs[sub].link == "subagent" and runs[main].model == "claude-sonnet-5-5"
    # the standard tree holds the same two messages in two sessions: they are counted once, for ONE owner, whichever file was
    # read first (the lowest run id here, since both claim with their own sessionId at the same time)
    owner = min(main, rid_for(fx.SESSION2))
    assert by_run[owner]["input"] == 40 and by_run[sub]["input"] == 17 and by_run[owner]["requests"] == 2
    assert sum(t["input"] for t in by_root.values()) == 57 and by_root[main]["input"] == 17 + (40 if owner == main else 0)
    assert by_day["2026-11-15"]["requests"] == 4


def rid_for(session):
    return make_run_id(KIND, session)


@pytest.mark.parametrize("fn", [projections.runs, projections.usage_by_run, projections.usage_by_root, projections.usage_by_day])
def test_an_empty_log_gives_empty_projections(fn):
    assert fn([]) == {}
