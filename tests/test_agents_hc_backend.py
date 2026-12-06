"""Stage 4 hand-check fixes, backend (docs/briefs/s4-hc-backend-report.md):
1. a subagent resumed after it finished (SendMessage) ends again at each finish (transcript and hooks), a re-read adds
   nothing, a cursor from before the fix repairs itself, and a busy run silent for SILENT_BUSY_S leaves the live board;
2. subagent names: the task description (titles opt-in) and the agent type;
3. a refold carries project names to the folded key.
Everything here is synthetic: no real transcript, store or settings file is read."""

import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agents_a5_fixtures as a5
import agents_fixtures as fx
import pytest
from helpers import ROOT

from core.agents import agents_settings as st
from core.agents import api, collector, projections as pj, projects, schema, stuck, winsec
from core.agents.adapters import claude_transcript as ct
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

spec = importlib.util.spec_from_file_location("agents_backfill_hc", ROOT / "tools" / "agents_backfill.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

T0 = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)  # fx.BASE
SUB = schema.make_run_id("claude-code", fx.SESSION, fx.AGENT)
MAIN = schema.make_run_id("claude-code", fx.SESSION)
B = "\\"


@pytest.fixture(autouse=True)
def temp_homes(tmp_path, monkeypatch):
    """Every home-like variable points into this test's temp folder (never the real profile)."""
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home" / name.lower()))


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


@pytest.fixture
def root(tmp_path):
    return tmp_path / "claude"


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


def make(root, salt, **kw):
    kw.setdefault("clock", Clock())
    return ClaudeTranscriptAdapter(root, salt, **kw)


def side(**extra):
    return {"isSidechain": True, "agentId": fx.AGENT, **extra}


def resume_work(base=300, t=20):
    """A resumed subagent's work, shaped like the real finished files' tails (counts-only survey): the parent's message (a
    prompt), a tool call and its result. A real subagent transcript ends like this, with no final answer in it."""
    tool = f"toolu_01Hc{base:016d}"
    return [fx.envelope("user", base, t, **side(message={"role": "user", "content": fx.SYNTH_TEXT})),
            fx.assistant(base + 1, t + 1, f"msg_01Hc{base + 1:016d}", [fx.tool_use(tool)], stop="tool_use", **side()),
            fx.tool_result(base + 2, t + 2, tool, extra_top=side())]


def final(base=310, t=25):
    return [fx.assistant(base, t, f"msg_01Hc{base:016d}", stop="end_turn", **side())]


def stamp(path, seconds):
    """Give a synthetic file the mtime fx.at(seconds): the tests' clock is fixed, real mtimes would be days ahead of it."""
    ns = int((T0 + timedelta(seconds=seconds)).timestamp()) * 10**9
    os.utime(path, ns=(ns, ns))


def write_sub(root, records, t):
    stamp(fx.write_jsonl(fx.sub_path(root), records), t)


def append_sub(root, records, t):
    fx.append_jsonl(fx.sub_path(root), records)
    stamp(fx.sub_path(root), t)


def meta_at(root, t, **kw):
    """meta.json written at fx.at(t): what Claude Code does when a subagent finishes."""
    stamp(fx.write_meta(root, **kw), t)


def at_clock(adapter, seconds, extra=0.0):
    adapter.clock.now = T0 + timedelta(seconds=seconds + extra)


def first_finish(root, salt, store):
    write_sub(root, fx.subagent_records(), 11)
    meta_at(root, 11)
    adapter = make(root, salt)
    at_clock(adapter, 12)
    ingest_once(adapter, store, force_flush=True)
    assert ends(store) == [fx.at(11)]  # the first end: at once, as before
    return adapter


def ends(store, run=SUB):
    return sorted(e["ts"] for e in store.iter_events() if e["type"] == "run.ended" and e["run_id"] == run)


def row(events, now, run=SUB, *, relevant_only=False):
    return pj.StatusTracker().feed(events).snapshot(now, relevant_only=relevant_only)[run]


def with_resume_status(store, ts=fx.at(20)):
    """The store's events plus the hook's `working` when the subagent was resumed (a PreToolUse), in seq order."""
    events = list(store.iter_events())
    return events + [da.status(SUB, ts, "working")]


# --- 1. a resumed subagent ends at each finish --------------------------------------------------------------------------
def test_the_end_rules_constants():
    assert ct.SUB_QUIET_S == 15 * 60.0 and ct.META_SLACK_NS == 2 * 10**9 and ct.FUTURE_SLACK_S == 60.0
    assert ct.SUB_QUIET_S > 10 * 60  # Claude Code's longest foreground tool call, plus thinking
    assert make(Path("x"), Salt.fixed()).sub_quiet_s == ct.SUB_QUIET_S


@pytest.mark.parametrize("meta_while_resumed", ["still finished", "not finished", "no flag"])
def test_a_resumed_subagent_ends_again_when_meta_json_is_rewritten_at_its_second_finish(root, salt, store,
                                                                                      meta_while_resumed):
    adapter = first_finish(root, salt, store)
    if meta_while_resumed == "not finished":
        meta_at(root, 20, finished=False)
    elif meta_while_resumed == "no flag":
        meta_at(root, 20, finished=None)
    append_sub(root, resume_work(), 22)
    for extra in (1, 120, ct.SUB_QUIET_S - 1):  # it works (a long tool call): nothing ends it, whatever meta.json says
        at_clock(adapter, 22, extra)
        ingest_once(adapter, store)
    assert ends(store) == [fx.at(11)]
    now = T0 + timedelta(seconds=30)
    assert row(with_resume_status(store), now).status == "working"
    append_sub(root, final(), 25)
    meta_at(root, 25)  # the second finish rewrites meta.json: the end comes at once
    at_clock(adapter, 26)
    ingest_once(adapter, store)
    ingest_once(adapter, store)
    assert ends(store) == [fx.at(11), fx.at(25)]
    done = row(with_resume_status(store), now)
    assert done.status == "ended" and [t[1] for t in done.transitions] == ["ended", "working", "ended"]
    keys = {e["source"]["native_id"] for e in store.iter_events() if e["type"] == "run.ended"}
    assert keys == {f"{SUB}:end:{fx.at(11)}", f"{SUB}:end:{fx.at(25)}"}


def test_a_meta_json_rewritten_as_a_resume_starts_is_no_finish(root, salt, store):
    adapter = first_finish(root, salt, store)
    meta_at(root, 19)  # rewritten (still finished) when the resume starts, then the resume writes on for 3 s
    append_sub(root, resume_work(), 22)
    at_clock(adapter, 23)
    ingest_once(adapter, store)
    assert ends(store) == [fx.at(11)]


def test_a_meta_json_that_already_ended_the_run_ends_nothing_again(root, salt, store):
    # a record written within the slack after a finish: the same meta.json is no second finish (the cursor keeps its time)
    adapter = first_finish(root, salt, store)
    append_sub(root, [fx.envelope("system", 320, 12, **side())], 12)
    for clock in (make, None):
        if clock is make:  # and a restarted collector (the time read back from the cursor) agrees
            adapter = make(root, salt)
        at_clock(adapter, 13)
        ingest_once(adapter, store, force_flush=True)
        assert ends(store) == [fx.at(11)]
    at_clock(adapter, 12, ct.SUB_QUIET_S)  # it ends at the newest time once quiet, as any trailing record does
    ingest_once(adapter, store)
    assert ends(store) == [fx.at(11), fx.at(12)]


def test_without_a_meta_rewrite_a_resume_ends_once_the_file_is_quiet(root, salt, store):
    # the fallback: real-shaped tail (a tool call and its result), meta.json untouched
    adapter = first_finish(root, salt, store)
    append_sub(root, resume_work(), 22)
    at_clock(adapter, 22, ct.SUB_QUIET_S - 1)
    ingest_once(adapter, store)
    assert ends(store) == [fx.at(11)]
    # the file is unchanged from here on: a waiting end keeps it looked at (never skipped as settled)
    at_clock(adapter, 22, ct.SUB_QUIET_S)
    ingest_once(adapter, store)
    assert ends(store) == [fx.at(11), fx.at(22)]
    assert adapter.stats.skipped_files == 0
    # the end's time is kept: forced passes over the unchanged file build no end again
    built = adapter.stats.events["run.ended"]
    for _ in range(2):
        ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.events["run.ended"] == built
    ingest_once(adapter, store)
    assert adapter.stats.skipped_files == 1  # ended: settled again


def test_records_after_a_finish_end_the_run_once_more_never_once_per_poll(root, salt, store):
    # a system or api-request record written after the finish moves the transcript time on: at most one more end (at the
    # newest time, once quiet), never an end on every poll
    adapter = first_finish(root, salt, store)
    append_sub(root, [fx.envelope("system", 320, 30, **side()), fx.api_request(321, 31)], 31)
    for extra in range(0, int(ct.SUB_QUIET_S) + 300, 60):
        at_clock(adapter, 31, extra)
        ingest_once(adapter, store)
    assert ends(store) == [fx.at(11), fx.at(31)]
    assert row(list(store.iter_events()), T0 + timedelta(seconds=3000)).status == "ended"


def test_a_resume_that_starts_and_finishes_between_two_polls_still_ends_again(root, salt, store):
    adapter = first_finish(root, salt, store)
    append_sub(root, resume_work() + final(), 25)
    meta_at(root, 25)
    at_clock(adapter, 26)
    ingest_once(adapter, store)
    assert ends(store) == [fx.at(11), fx.at(25)]


def test_a_finish_three_times_ends_three_times_and_new_work_ends_nothing(root, salt, store):
    adapter = first_finish(root, salt, store)
    for i, t in enumerate((20, 140)):
        append_sub(root, resume_work(300 + 20 * i, t) + final(310 + 20 * i, t + 5), t + 5)
        meta_at(root, t + 5)
        at_clock(adapter, t + 6)
        ingest_once(adapter, store)
    assert ends(store) == [fx.at(11), fx.at(25), fx.at(145)]
    append_sub(root, resume_work(400, 260)[:1], 260)  # resumed again: only the parent's message so far
    at_clock(adapter, 261)
    ingest_once(adapter, store)
    append_sub(root, resume_work(400, 260)[1:2], 261)  # then a tool call, running for minutes
    at_clock(adapter, 261, 600)
    ingest_once(adapter, store)
    assert ends(store) == [fx.at(11), fx.at(25), fx.at(145)]


def test_meta_rewritten_needs_a_newer_meta_at_or_after_the_last_transcript_write():
    state = ct._FileState()
    s = 10**9
    for written, last_write, end_meta, expected in (
            (None, 100 * s, None, False), (100 * s, None, None, False),  # unknown: no
            (100 * s, 100 * s, None, True), (98 * s, 100 * s, None, True), (98 * s - 1, 100 * s, None, False),  # slack
            (100 * s, 100 * s, 100 * s, False), (100 * s + 1, 100 * s, 100 * s, True)):  # newer than at the last end
        state.file_mtime_ns, state.end_meta = last_write, end_meta
        assert ClaudeTranscriptAdapter._meta_rewritten(state, {"mtime_ns": written}) is expected


def test_quiet_is_the_age_of_the_file_on_the_collectors_clock_and_a_far_future_mtime_counts_as_quiet(root, salt):
    adapter = make(root, salt, sub_quiet_s=900)
    state = ct._FileState(last_ts="2099-01-01T00:00:00.000Z")  # the transcript's own times play no part
    state.file_mtime_ns = int(T0.timestamp()) * 10**9
    for seconds, quiet in ((899, False), (900, True), (5000, True), (0, False), (-60, False), (-61, True)):
        adapter.clock.now = T0 + timedelta(seconds=seconds)
        assert adapter._quiet(state) is quiet
    state.file_mtime_ns = None
    assert adapter._quiet(state) is True


def test_a_vm_root_whose_clock_runs_ahead_never_waits_forever(root, salt, store):
    adapter = first_finish(root, salt, store)
    append_sub(root, resume_work(), 22 + 3600)  # the file's mtime an hour ahead of the collector
    at_clock(adapter, 30)
    ingest_once(adapter, store)
    assert ends(store) == [fx.at(11), fx.at(22)]
    ingest_once(adapter, store)
    assert adapter.stats.skipped_files == 1  # settled


def test_an_end_with_no_transcript_time_has_one_fixed_key(root, salt):
    write_sub(root, fx.subagent_records(), 11)
    adapter = make(root, salt)
    src = next(s for s in adapter.discover() if s.kind == "sub")
    keys = []
    for seconds in (100, 200):  # two passes from scratch (a reset, a wipe) at different times: the same key
        state = ct._FileState(started=[ct.SUB_PREFIX + fx.SESSION])
        at_clock(adapter, seconds)
        events = adapter._finish(src, adapter.cursor_id(src), state, {"finished": True, "mtime_ns": None}, False)
        keys += [e["source"]["native_id"] for e in events if e["type"] == "run.ended"]
        assert state.end_ts == "" and state.ended
        assert not [e for e in adapter._finish(src, adapter.cursor_id(src), state, {"finished": True}, False)
                    if e["type"] == "run.ended"]  # and only once
    assert keys == [f"{SUB}:end:none"] * 2


def test_a_first_read_that_lands_mid_resume_ends_it_then_and_again_at_the_resumes_finish(root, salt, store):
    # the collector's first run (or a wipe) reads a subagent while a resume works: it ends at the newest time it saw (an
    # end older than the hook's `working` after it, so the board says working), then again when the resume finishes
    write_sub(root, fx.subagent_records() + resume_work(), 22)
    meta_at(root, 11)
    adapter = make(root, salt)
    at_clock(adapter, 23)
    ingest_once(adapter, store, force_flush=True)
    assert ends(store) == [fx.at(22)]
    assert row(with_resume_status(store, fx.at(23)), T0 + timedelta(seconds=24)).status == "working"
    append_sub(root, final(), 25)
    meta_at(root, 25)
    at_clock(adapter, 26)
    ingest_once(adapter, store)
    assert ends(store) == [fx.at(22), fx.at(25)]
    assert row(with_resume_status(store, fx.at(23)), T0 + timedelta(seconds=90)).status == "ended"


def test_re_reading_a_resumed_subagent_adds_nothing_and_a_fresh_read_ends_it_once(root, salt, store, tmp_path):
    adapter = first_finish(root, salt, store)
    append_sub(root, resume_work() + final(), 25)
    meta_at(root, 25)
    at_clock(adapter, 26)
    ingest_once(adapter, store)
    count = store.count()
    late = Clock(T0 + timedelta(hours=1))
    # the collector restarted (its cursors kept): nothing new
    assert ingest_once(make(root, salt, clock=late), store, force_flush=True).inserted == 0
    # every file read again from its start (a cursor reset, a backfill): nothing new either
    inserted = sum(store.append(b.events).inserted
                   for b in make(root, salt, clock=late).poll(lambda _c: None, force_flush=True))
    assert inserted == 0 and store.count() == count
    # the refold rewrites project labels only: it never adds or drops an end
    bf.refold(store, root, salt, dry_run=False)
    assert ends(store) == [fx.at(11), fx.at(25)]
    # a store built from nothing: one end, at the newest finish, so the board shows the run ended
    with Store(tmp_path / "fresh.sqlite3", salt) as fresh:
        ingest_once(make(root, salt), fresh, force_flush=True)
        assert ends(fresh) == [fx.at(25)]
        assert row(list(fresh.iter_events()), T0 + timedelta(seconds=30)).status == "ended"


def old_adapter(monkeypatch):
    """What adapter 1.4.0 did: one end per run (state.ended), a cursor that knows nothing else."""
    monkeypatch.setattr(ClaudeTranscriptAdapter, "_sub_end_due", staticmethod(lambda state: not state.ended))
    orig = ct._FileState.to_extra
    monkeypatch.setattr(ct._FileState, "to_extra",
                        lambda self: {k: v for k, v in orig(self).items() if k not in ("end_ts", "end_meta")})


@pytest.mark.parametrize("meta_rewritten", [True, False])
def test_a_subagent_resumed_before_the_fix_ends_on_the_first_poll_after_it(root, salt, store, meta_rewritten):
    with pytest.MonkeyPatch.context() as m:
        old_adapter(m)
        old = first_finish(root, salt, store)
        append_sub(root, resume_work() + final(), 25)
        if meta_rewritten:
            meta_at(root, 25)
        at_clock(old, 26)
        ingest_once(old, store)
        ingest_once(old, store)
    now = T0 + timedelta(seconds=60)
    assert ends(store) == [fx.at(11)]
    assert row(with_resume_status(store), now).status == "working"  # the user's stale row
    # the collector restarted on the fixed code: its first pass looks at every file. With meta.json rewritten at the
    # second finish (what the real files show) it ends at once; otherwise once the file is quiet
    clock = Clock(T0 + timedelta(seconds=27 if meta_rewritten else 25 + ct.SUB_QUIET_S))
    ingest_once(make(root, salt, clock=clock), store)
    assert ends(store) == [fx.at(11), fx.at(25)]
    assert row(with_resume_status(store), now).status == "ended"
    assert ingest_once(make(root, salt, clock=clock), store, force_flush=True).inserted == 0  # and only once


def test_an_old_cursor_of_a_subagent_that_was_never_resumed_changes_nothing_on_the_board(root, salt, store):
    with pytest.MonkeyPatch.context() as m:
        old_adapter(m)
        first_finish(root, salt, store)
    before = row(list(store.iter_events()), T0 + timedelta(seconds=60))
    # adapter 1.4.0 keyed its end by the run id alone: the fixed code ends it once more, at the same time
    legacy = da.ended(SUB, fx.at(11))
    events = list(store.iter_events()) + [legacy]
    ingest_once(make(root, salt, clock=Clock(T0 + timedelta(hours=1))), store)
    assert ends(store) == [fx.at(11)]  # the fixed code's own key for it already: no second row
    after = row(list(store.iter_events()) + [legacy], T0 + timedelta(seconds=60))
    assert after.status == before.status == "ended" and [t[1] for t in after.transitions] == ["ended"]
    assert row(events, T0 + timedelta(seconds=60)).transitions == after.transitions


def test_a_subagent_still_running_at_its_first_poll_ends_once_when_it_finishes(root, salt, store):
    write_sub(root, fx.subagent_records()[:1], 5)  # a tool call: working
    meta_at(root, 5, finished=False)
    adapter = make(root, salt)
    at_clock(adapter, 6)
    ingest_once(adapter, store, force_flush=True)
    assert ends(store) == []
    append_sub(root, fx.subagent_records()[1:], 11)
    meta_at(root, 11)
    for _ in range(3):
        ingest_once(adapter, store)
    assert ends(store) == [fx.at(11)]  # the first end at once, as before


# --- 1b. the hook's SubagentStop: one end per stop ---------------------------------------------------------------------------
@pytest.fixture
def h(tmp_path):
    harness = a5.Harness(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def test_each_subagent_stop_hook_ends_the_run_again(h):
    agent = "a" + "0" * 14 + "77"
    sub = schema.make_run_id("claude-code", a5.SESSION, agent)
    times = iter(T0 + timedelta(seconds=s) for s in (0, 10, 20, 30, 40))
    now = {"t": T0}

    def tick():
        return now["t"]

    h.collector.ingest.clock = tick
    for event in ("SubagentStart", "SubagentStop", "PreToolUse", "SubagentStop"):
        now["t"] = next(times)
        h.hook(a5.payload(event, agent_id=agent))
        h.pump()
    stops = [e for e in h.hook_events() if e["type"] == "run.ended" and e["run_id"] == sub]
    assert [e["ts"] for e in stops] == [to_ts(T0 + timedelta(seconds=10)), to_ts(T0 + timedelta(seconds=30))]
    assert len({e["event_id"] for e in stops}) == 2
    got = h.collector.tracker.snapshot(T0 + timedelta(seconds=40))[sub]
    assert got.status == "ended" and [t[1] for t in got.transitions] == ["working", "ended", "working", "ended"]


# --- 1c. the safety net: a busy run silent for SILENT_BUSY_S -----------------------------------------------------------------
R1, R2 = da.run_id("claude-code", 201), da.run_id("claude-code", 202)
CHILD = da.run_id("claude-code", 201, "agent77")
NOW0 = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)


def hstatus(run, ts, value, waiting=None):
    """A run.status as the hook ingest stores it (the hooks' source kind): the net's subject. The demo builder's
    `da.status` is a registry observation, which the net leaves alone."""
    from core.agents import hook_ingest
    data = {"status": value, **({"waiting_for": waiting} if waiting else {})}
    event = schema.build_event("run.status", agent_kind="claude-code", native_key=f"{run}:hook:{value}:{ts}", ts=ts,
                               observed_ts=ts, run_id=run, data=data, source_kind=hook_ingest.SOURCE_KIND,
                               adapter_version=hook_ingest.ADAPTER_VERSION, attribution="path", auth=hook_ingest.AUTH)
    event["source"]["claim"] = "live"
    schema.validate_event(event)
    return event


def t(seconds: float) -> str:
    return to_ts(NOW0 + timedelta(seconds=seconds))


def snap(events, seconds, *, relevant_only=True):
    return pj.StatusTracker().feed(events).snapshot(NOW0 + timedelta(seconds=seconds), relevant_only=relevant_only)


def test_the_net_is_two_hours_well_above_the_stuck_rules():
    assert pj.SILENT_BUSY_S == 2 * 3600.0
    assert pj.SILENT_BUSY_S >= 4 * stuck.NO_ACTIVITY_OPEN_TOOL_S and stuck.NO_ACTIVITY_OPEN_TOOL_S > stuck.NO_ACTIVITY_S
    assert pj.BUSY_STATUSES == {"starting", "working", "stopping"}


@pytest.mark.parametrize("busy", ["working", "starting", "stopping"])
def test_a_busy_run_silent_past_the_net_is_unknown_stale_and_off_the_board(busy):
    events = [da.started(R1, t(0)), hstatus(R1, t(0), busy)]
    for relevant in (True, False):
        under = snap(events, pj.SILENT_BUSY_S - 1, relevant_only=relevant)[R1]
        exactly = snap(events, pj.SILENT_BUSY_S, relevant_only=relevant)[R1]
        assert (under.status, under.stale, exactly.status, exactly.stale) == (busy, False, busy, False)
        rows = snap(events, pj.SILENT_BUSY_S + 1, relevant_only=relevant)
        after = rows[R1]
        assert (after.status, after.stale, after.since, after.waiting_for) == ("unknown", True, t(0), None)
        assert pj.live_board(rows) == [] and pj.older_idle(rows) == [] and pj.needs_attention(rows) == []


def test_any_activity_brings_a_silenced_run_back_at_once():
    events = [da.started(R1, t(0)), hstatus(R1, t(0), "working")]
    assert snap(events, pj.SILENT_BUSY_S + 60)[R1].status == "unknown"
    events.append(da.tool_started(R1, t(pj.SILENT_BUSY_S + 100), "Bash", "toolu_hc1"))
    back = snap(events, pj.SILENT_BUSY_S + 110)[R1]
    assert back.status == "working" and not back.stale
    assert [r["run_id"] for g in pj.live_board(snap(events, pj.SILENT_BUSY_S + 110)) for r in g["runs"]] == [R1]


def test_an_orchestrator_waiting_on_a_working_subagent_is_never_silenced():
    late = pj.SILENT_BUSY_S + 3600
    events = [da.started(R1, t(0)), hstatus(R1, t(0), "working"),
              da.started(CHILD, t(60), parent=R1, link="subagent"),
              da.usage(CHILD, t(late - 30), 1, parent=R1)]
    rows = snap(events, late)
    assert rows[R1].status == "working" and not rows[R1].stale
    assert rows[CHILD].status == "working"
    # once the child is quiet too, the net takes both
    rows = snap(events, late + pj.SILENT_BUSY_S)
    assert rows[R1].status == "unknown" and rows[R1].stale


def test_a_waiting_or_idle_run_is_never_touched_by_the_net():
    events = [da.started(R1, t(0)), hstatus(R1, t(0), "waiting_approval", "permission prompt"),
              da.started(R2, t(0)), hstatus(R2, t(0), "idle")]
    rows = snap(events, pj.SILENT_BUSY_S * 2)
    assert rows[R1].status == "waiting_approval" and not rows[R1].stale
    assert [i["run_id"] for i in pj.needs_attention(rows)] == [R1]
    assert rows[R2].status == "idle"  # A3b's own stale rule decides idle runs (6 h)


@pytest.mark.parametrize("open_tool", [False, True])
def test_a_stuck_run_stays_on_the_stuck_list_until_the_net_and_then_leaves_it(open_tool):
    events = [da.started(R1, t(0)), hstatus(R1, t(0), "working")]
    if open_tool:
        events.append(da.tool_started(R1, t(0), "Bash", "toolu_hc2"))
    limit = stuck.NO_ACTIVITY_OPEN_TOOL_S if open_tool else stuck.NO_ACTIVITY_S

    def listed(seconds):
        rows = snap(events, seconds)
        return [s.run_id for s in stuck.stuck_runs(rows, NOW0 + timedelta(seconds=seconds))], rows[R1].status

    assert listed(limit - 1) == ([], "working")
    assert listed(limit + 1) == ([R1], "working")
    assert listed(pj.SILENT_BUSY_S - 1) == ([R1], "working")
    assert listed(pj.SILENT_BUSY_S + 1) == ([], "unknown")


def test_the_run_detail_applies_the_same_net(tmp_path):
    events = [da.started(R1, t(0)), hstatus(R1, t(0), "working")]
    tracker = pj.StatusTracker().feed(events)
    now = NOW0 + timedelta(seconds=pj.SILENT_BUSY_S + 5)
    assert api._family_rows(tracker, R1, now)[R1].status == "unknown"
    assert api._family_rows(tracker, R1, now - timedelta(seconds=10))[R1].status == "working"


def test_the_family_walk_runs_once_per_new_event_not_once_per_snapshot(monkeypatch):
    # second review: with a silenced row on the board, a snapshot used to walk every run each time
    calls = []
    real = pj.family_activity
    monkeypatch.setattr(pj, "family_activity", lambda states: calls.append(1) or real(states))
    tracker = pj.StatusTracker().feed([da.started(R1, t(0)), hstatus(R1, t(0), "working"), da.started(R2, t(0))])
    for k in range(3):
        assert tracker.snapshot(NOW0 + timedelta(seconds=pj.SILENT_BUSY_S + 10 + k), relevant_only=True)[R1].stale
    assert api._family_rows(tracker, R1, NOW0 + timedelta(seconds=pj.SILENT_BUSY_S + 20))[R1].status == "unknown"
    assert len(calls) == 1
    tracker.feed([da.usage(R2, t(5), 1)])  # an event: computed again (and the answer follows it)
    tracker.snapshot(NOW0 + timedelta(seconds=pj.SILENT_BUSY_S + 30))
    assert len(calls) == 2
    tracker.drop(R2)  # a dropped run: computed again
    tracker.snapshot(NOW0 + timedelta(seconds=pj.SILENT_BUSY_S + 35))
    assert len(calls) == 3
    tracker.feed([da.tool_started(R1, t(pj.SILENT_BUSY_S + 31), "Bash", "toolu_hc9")])
    assert tracker.snapshot(NOW0 + timedelta(seconds=pj.SILENT_BUSY_S + 40))[R1].status == "working"
    assert len(calls) == 3  # no quiet busy row: no walk at all


def test_a_cycle_in_parent_links_never_hangs_the_net():
    a, b = da.run_id("claude-code", 211), da.run_id("claude-code", 212)
    events = [da.started(a, t(0), parent=b, link="subagent"), da.started(b, t(0), parent=a, link="subagent"),
              hstatus(a, t(0), "working"), da.usage(b, t(pj.SILENT_BUSY_S), 1, parent=a)]
    rows = snap(events, pj.SILENT_BUSY_S + 10, relevant_only=False)
    assert rows[a].status == "working"


@pytest.mark.parametrize("busy", ["working", "starting", "stopping"])
def test_a_session_the_registry_says_is_busy_is_never_silenced_and_stays_stuck(busy):
    # the desktop's registry lists live processes only (it ends a run whose process died): a busy status there is a session
    # that exists and hangs, which the user can still act on from the stuck list
    events = [da.started(R1, t(0)), da.status(R1, t(0), busy)]
    rows = snap(events, pj.SILENT_BUSY_S * 3)
    assert rows[R1].status == busy and not rows[R1].stale
    if busy == "working":
        assert [s.run_id for s in stuck.stuck_runs(rows, NOW0 + timedelta(seconds=pj.SILENT_BUSY_S * 3))] == [R1]
    # a newer hook observation (a subagent's, a CLI session's) is the latest again: the net applies to it
    events.append(hstatus(R1, t(10), "working"))
    assert snap(events, pj.SILENT_BUSY_S * 3)[R1].status == "unknown"


# --- 2. subagent titles: the description (opt-in) --------------------------------------------------------------------------
def tree_with_description(root, description=fx.SYNTH_TEXT):
    fx.write_jsonl(fx.sub_path(root), fx.subagent_records())
    return fx.write_meta(root, description=description)


def titles_of(store):
    return [e for e in store.iter_events() if e["type"] == "run.title"]


def test_with_titles_off_the_description_is_never_read_into_anything(root, salt, store):
    tree_with_description(root)
    adapter = make(root, salt, titles=lambda: False)
    ingest_once(adapter, store, force_flush=True)
    assert titles_of(store) == [] and fx.SYNTH_TEXT not in json.dumps(list(store.iter_events()))
    assert all("title" not in cached[2] for cached in adapter._meta_cache.values())  # not even in memory


def test_with_titles_on_the_description_is_one_run_title_keyed_by_a_salted_hash(root, salt, store):
    tree_with_description(root)
    adapter = make(root, salt, titles=lambda: True)
    ingest_once(adapter, store, force_flush=True)
    (title,) = titles_of(store)
    assert title["run_id"] == SUB and title["data"] == {"title": fx.SYNTH_TEXT, "title_source": "subagent-description"}
    assert title["content_level"] == schema.TITLE_LEVEL and title["link"] == "subagent"
    key = f"{SUB}:subagent-description:{salt.hash(fx.SYNTH_TEXT)}"
    assert title["event_id"] == schema.make_event_id("claude-code", "run.title", key)
    assert "SYNTHETIC" not in json.dumps({k: v for k, v in title.items() if k != "data"})
    kept = adapter.stats.titles_kept
    for _ in range(2):  # polled again (and the unchanged meta.json): nothing more
        assert ingest_once(adapter, store, force_flush=True).events == 0
    assert adapter.stats.titles_kept == kept
    assert ingest_once(make(root, salt, titles=lambda: True), store, force_flush=True).inserted == 0  # a restart


def test_turning_titles_on_brings_the_description_of_an_unchanged_subagent(root, salt, store):
    tree_with_description(root)
    flag = {"on": False}
    adapter = make(root, salt, titles=lambda: flag["on"])
    ingest_once(adapter, store, force_flush=True)
    ingest_once(adapter, store)
    assert titles_of(store) == []
    flag["on"] = True
    ingest_once(adapter, store)  # not forced: the switch alone makes it look at the subagent again
    assert [e["data"]["title"] for e in titles_of(store)] == [fx.SYNTH_TEXT]
    store._conn.execute("DELETE FROM events WHERE type = 'run.title'")  # what the purge does (titles off, then on)
    adapter.titles_purged()
    ingest_once(adapter, store)
    assert [e["data"]["title"] for e in titles_of(store)] == [fx.SYNTH_TEXT]


def test_a_secret_in_the_description_is_redacted_and_a_long_one_is_cut(root, salt, store):
    tree_with_description(root, f"Check {fx.CANARIES['github']} and {fx.CANARIES['email']} " + "x" * 200)
    ingest_once(make(root, salt, titles=lambda: True), store, force_flush=True)
    (title,) = titles_of(store)
    text = title["data"]["title"]
    assert text.startswith("Check ") and len(text) <= projects.TITLE_MAX
    assert "CANARY" not in json.dumps(list(store.iter_events()))


@pytest.mark.parametrize("description", [None, "", "   ", 42, ["a"], {"x": 1}])
def test_a_missing_or_odd_description_gives_no_title(root, salt, store, description):
    tree_with_description(root, description)
    ingest_once(make(root, salt, titles=lambda: True), store, force_flush=True)
    assert titles_of(store) == [] and len(ends(store)) == 1


def test_a_changed_description_is_a_new_observation(root, salt, store):
    meta = tree_with_description(root, "First task")
    adapter = make(root, salt, titles=lambda: True)
    ingest_once(adapter, store, force_flush=True)
    doc = json.loads(meta.read_text(encoding="utf-8"))
    meta.write_text(json.dumps({**doc, "description": "Second task"}), encoding="utf-8")
    ingest_once(adapter, store)
    assert sorted(e["data"]["title"] for e in titles_of(store)) == ["First task", "Second task"]


def test_the_description_is_a_known_field_not_a_dropped_one(tmp_path, salt):
    dropped = []
    for i, description in enumerate((fx.SYNTH_TEXT, None)):
        home = tmp_path / f"claude{i}"
        meta = tree_with_description(home)
        if description is None:
            doc = json.loads(meta.read_text(encoding="utf-8"))
            del doc["description"]
            meta.write_text(json.dumps(doc), encoding="utf-8")
        adapter = make(home, salt)
        with Store(":memory:", salt) as s:
            ingest_once(adapter, s, force_flush=True)
        dropped.append(adapter.stats.dropped_fields)
        assert fx.SYNTH_TEXT not in json.dumps(adapter.stats.as_counts())
    assert dropped[0] == dropped[1]


# --- 2b. the names the API serves -------------------------------------------------------------------------------------------
PROJECT = "h:" + "c" * 16
NOW = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)


def ago(minutes: float) -> str:
    return to_ts(NOW - timedelta(minutes=minutes))


def subagent_view(tmp_path, *, titles, extra=None, kind="claude-code", title="Find the flaky test"):
    main, sub = da.run_id(kind, 301), da.run_id(kind, 301, "agent01")
    events = [da.started(main, ago(30), kind=kind, project=PROJECT), da.status(main, ago(5), "working", kind=kind),
              da.started(sub, ago(4), kind=kind, parent=main, link="subagent",
                         extra=extra if extra is not None else {"agent_type": "Explore"}),
              da.usage(sub, ago(0.5), 1, kind=kind, parent=main)]
    if title:
        events.append(da.title_event(sub, ago(4), title, kind=kind, source="subagent-description"))
    path = tmp_path / f"s{len(list(tmp_path.glob('s*.sqlite3')))}.sqlite3"
    with Store(path, Salt.fixed()) as s:
        s.append(events)
    view = api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: st.AgentsSettings({}, titles, "file"))
    return view, main, sub


def served_child(view, level):
    (group,) = api.live(view, level, NOW)["groups"]
    (parent,) = group["runs"]
    (child,) = parent["children"]
    return parent, child


@pytest.mark.parametrize("level,titles,want_title,want_type", [
    ("off", True, "Find the flaky test", "Explore"),
    ("off", False, None, "Explore"),
    ("semi", True, None, "Explore"),
    ("full", True, None, None),
    ("full", False, None, None),
])
def test_the_board_names_a_subagent_by_its_description_or_its_agent_type(tmp_path, level, titles, want_title,
                                                                          want_type):
    view, _main, _sub = subagent_view(tmp_path, titles=titles)
    parent, child = served_child(view, level)
    assert (child["title"], child["agent_type"], child["link"]) == (want_title, want_type, "subagent")
    assert parent["agent_type"] is None  # a session has no agent type


@pytest.mark.parametrize("extra,word", [
    ({"agent_type": "general-purpose"}, "general-purpose"),
    ({"agent_type": "h:0123456789abcdef"}, "custom"),  # a user-defined type: stored as its hash, served as a word
    ({}, None),
])
def test_a_custom_agent_type_is_served_as_a_neutral_word(tmp_path, extra, word):
    view, _m, _s = subagent_view(tmp_path, titles=False, extra=extra, title=None)
    assert served_child(view, "off")[1]["agent_type"] == word


def test_an_antigravity_subagent_is_named_by_its_subagent_type(tmp_path):
    view, _m, _s = subagent_view(tmp_path, titles=False, kind="antigravity", title=None,
                                 extra={"agent_type": "h:0123456789abcdef", "subagent_type": "image-generator"})
    assert served_child(view, "off")[1]["agent_type"] == "image-generator"


def test_the_run_detail_serves_the_agent_type_of_the_run_and_its_children(tmp_path):
    view, main, sub = subagent_view(tmp_path, titles=True)
    detail = api.run_detail(view, main, "off", NOW)
    assert detail["run"]["agent_type"] is None
    assert [(c["title"], c["agent_type"]) for c in detail["children"]] == [("Find the flaky test", "Explore")]
    own = api.run_detail(view, sub, "semi", NOW)["run"]
    assert (own["title"], own["agent_type"]) == (None, "Explore")
    assert api.run_detail(view, sub, "full", NOW)["run"]["agent_type"] is None


def test_agent_type_word():
    assert api.agent_type_word({"agent_type": "Explore"}) == "Explore"
    assert api.agent_type_word({"agent_type": "h:" + "0" * 16}) == "custom"
    assert api.agent_type_word({"subagent_type": "other", "agent_type": "Plan"}) == "Plan"
    assert api.agent_type_word({"subagent_type": "research"}) == "research"
    assert api.agent_type_word({}) is None and api.agent_type_word({"agent_type": ""}) is None


def test_a_planted_agent_type_is_never_served(tmp_path):
    state = api._State()
    state.meta["r"] = {"agent_type": "<script>"}
    assert api._agent_type(state, "r", "off") == {"agent_type": None}
    state.meta["r"] = {"agent_type": "Explore"}
    assert api._agent_type(state, "r", "off") == {"agent_type": "Explore"}


# --- 3. a refold carries project names ----------------------------------------------------------------------------------------
WT = "C:" + B + "synthetic" + B + "project" + B + ".claude" + B + "worktrees" + B + "CANARYwt"
REAL = "C:" + B + "synthetic" + B + "project"


def worktree_session(home: Path, session=fx.SESSION, cwd=WT) -> Path:
    records = [fx.envelope("user", 1, 1, session, message={"role": "user", "content": fx.SYNTH_TEXT}),
               fx.assistant(2, 2, "msg_01XFDUDYJgAACzvnptvVoYEL", stop="end_turn", session=session)]
    for r in records:
        r["cwd"] = cwd
    fx.write_jsonl(fx.main_path(home, session), records)
    return home


def settings_file(folder: Path, labels: dict) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / st.SETTINGS_FILE
    st.save(path, st.AgentsSettings(labels, False, "file"))
    return path


def stored_before_the_fold(store, home, salt):
    """The store as adapter 1.2.0 left it: the run.started under the raw worktree cwd's hash."""
    ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)
    old = salt.hash(WT)
    store._conn.execute("UPDATE events SET body = json_set(body, '$.data.project_label', ?) WHERE type = 'run.started'",
                        (old,))
    return old, salt.hash(projects.project_key(REAL))


def refold_and_carry(store, home, salt, path, *, dry_run):
    moves, raw = {}, {}
    counts = bf.refold(store, home, salt, dry_run=dry_run, moves=moves, raw_folds=raw)
    counts.update(bf.carry_labels(store, path, moves, raw, dry_run=dry_run))
    return counts


def test_a_refold_carries_the_name_to_the_folded_key_and_keeps_the_old_one(tmp_path, salt):
    home = worktree_session(tmp_path / "claude")
    with Store(tmp_path / "events.sqlite3", salt) as store:
        old, new = stored_before_the_fold(store, home, salt)
        path = settings_file(tmp_path / "agents", {old: "Orion"})
        before = path.read_bytes()
        dry = refold_and_carry(store, home, salt, path, dry_run=True)
        assert (dry["labels_to_carry"], dry["labels_carried"], dry["label_conflicts"]) == (1, 0, 0)
        assert path.read_bytes() == before
        counts = refold_and_carry(store, home, salt, path, dry_run=False)
        assert (counts["refolded"], counts["labels_carried"], counts["label_conflicts"]) == (1, 1, 0)
        assert st.load(path).labels == {old: "Orion", new: "Orion"}
        winsec.check_private(path)
        again = refold_and_carry(store, home, salt, path, dry_run=False)
        assert (again["labels_to_carry"], again["label_conflicts"]) == (0, 0)  # the same name is there already


def test_a_name_the_user_removed_after_a_carry_is_never_brought_back(tmp_path, salt):
    # second review: the repair from the transcripts would find the same old key -> new key on every later --refold
    home = worktree_session(tmp_path / "claude")
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)
        old, new = salt.hash(WT), salt.hash(projects.project_key(REAL))
        path = settings_file(tmp_path / "agents", {old: "Orion"})
        assert refold_and_carry(store, home, salt, path, dry_run=False)["labels_carried"] == 1
        assert store.meta(f"{bf.CARRY_PREFIX}{old}>{new}") == "1"  # recorded: hashes only
        settings_file(tmp_path / "agents", {old: "Orion"})  # the user removed the name from the folded project
        for dry_run in (True, False):
            again = refold_and_carry(store, home, salt, path, dry_run=dry_run)
            assert (again["labels_to_carry"], again["labels_carried"], again["labels_carried_before"]) == (0, 0, 1)
        assert st.load(path).labels == {old: "Orion"}


def test_a_dry_run_records_no_carry(tmp_path, salt):
    home = worktree_session(tmp_path / "claude")
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)
        path = settings_file(tmp_path / "agents", {salt.hash(WT): "Orion"})
        for _ in range(2):
            dry = refold_and_carry(store, home, salt, path, dry_run=True)
            assert (dry["labels_to_carry"], dry["labels_carried_before"]) == (1, 0)
        assert not store._conn.execute("SELECT 1 FROM meta WHERE key LIKE 'label_carried:%'").fetchall()


def test_a_refold_before_this_fix_is_repaired_from_the_transcripts(tmp_path, salt):
    # the runs were already folded (no stored run is on the old key), but the transcript still names the worktree
    home = worktree_session(tmp_path / "claude")
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)
        old, new = salt.hash(WT), salt.hash(projects.project_key(REAL))
        path = settings_file(tmp_path / "agents", {old: "Orion"})
        counts = refold_and_carry(store, home, salt, path, dry_run=False)
        assert (counts["to_refold"], counts["labels_carried"]) == (0, 1)
        assert st.load(path).labels[new] == "Orion"


def test_a_name_already_on_the_folded_key_is_never_overwritten(tmp_path, salt):
    home = worktree_session(tmp_path / "claude")
    with Store(tmp_path / "events.sqlite3", salt) as store:
        old, new = stored_before_the_fold(store, home, salt)
        path = settings_file(tmp_path / "agents", {old: "Orion", new: "Atlas"})
        counts = refold_and_carry(store, home, salt, path, dry_run=False)
        assert (counts["labels_carried"], counts["label_conflicts"]) == (0, 1)
        assert st.load(path).labels == {old: "Orion", new: "Atlas"}


def test_a_key_whose_runs_did_not_all_move_keeps_its_name_to_itself(tmp_path, salt):
    home = worktree_session(tmp_path / "claude")
    with Store(tmp_path / "events.sqlite3", salt) as store:
        old, new = stored_before_the_fold(store, home, salt)
        # another run on the old key whose transcript Claude already deleted: it stays on the old key
        store.append([da.started(da.run_id("claude-code", 401), "2026-11-10T10:00:00.000Z", project=old)])
        path = settings_file(tmp_path / "agents", {old: "Orion"})
        counts = refold_and_carry(store, home, salt, path, dry_run=False)
        assert (counts["refolded"], counts["labels_carried"], counts["label_conflicts"]) == (1, 0, 1)
        assert st.load(path).labels == {old: "Orion"}


@pytest.mark.parametrize("names,carried,conflicts", [(("Orion", "Orion"), 1, 0), (("Orion", "Vega"), 0, 2)])
def test_two_old_keys_folding_into_one(tmp_path, salt, names, carried, conflicts):
    second = REAL + B + ".claude" + B + "worktrees" + B + "CANARYwt2"
    home = worktree_session(tmp_path / "claude")
    worktree_session(home, fx.SESSION2, second)
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)
        new = salt.hash(projects.project_key(REAL))
        path = settings_file(tmp_path / "agents", {salt.hash(WT): names[0], salt.hash(second): names[1]})
        counts = refold_and_carry(store, home, salt, path, dry_run=False)
        assert (counts["labels_carried"], counts["label_conflicts"]) == (carried, conflicts)
        assert st.load(path).labels.get(new) == ("Orion" if carried else None)


def test_a_key_that_moves_to_no_project_or_to_two_is_a_conflict(tmp_path, salt):
    with Store(tmp_path / "events.sqlite3", salt) as store:
        a, b, c = ("h:" + ch * 16 for ch in "abc")
        path = settings_file(tmp_path / "agents", {a: "Orion", b: "Vega"})
        counts = bf.carry_labels(store, path, {"e1": (a, None)}, {b: {c, "h:" + "d" * 16}}, dry_run=False)
        assert (counts["labels_carried"], counts["label_conflicts"]) == (0, 2)
        assert st.load(path).labels == {a: "Orion", b: "Vega"}


def test_an_unreadable_settings_file_is_never_written_over(tmp_path, salt):
    home = worktree_session(tmp_path / "claude")
    with Store(tmp_path / "events.sqlite3", salt) as store:
        stored_before_the_fold(store, home, salt)
        path = tmp_path / "agents" / st.SETTINGS_FILE
        path.parent.mkdir()
        path.write_text("{broken", encoding="utf-8")
        winsec.harden_file(path)
        counts = refold_and_carry(store, home, salt, path, dry_run=False)
        assert counts["labels_unreadable"] == 1 and counts["labels_carried"] == 0
        assert path.read_text(encoding="utf-8") == "{broken"


def test_no_settings_file_means_nothing_to_carry_and_none_is_created(tmp_path, salt):
    home = worktree_session(tmp_path / "claude")
    with Store(tmp_path / "events.sqlite3", salt) as store:
        stored_before_the_fold(store, home, salt)
        path = tmp_path / "agents" / st.SETTINGS_FILE
        counts = refold_and_carry(store, home, salt, path, dry_run=False)
        assert counts["labels_to_carry"] == 0 and not path.exists()


def test_the_refold_command_carries_names_and_prints_counts_only(tmp_path, capsys):
    folder = tmp_path / "localappdata" / "MissionControl" / "agents"
    collector.ensure_private_dir(folder)
    salt = Salt.load_or_create(folder)
    home = worktree_session(tmp_path / "claude")
    path = folder / "events.sqlite3"
    with Store(path, salt) as store:
        old, new = stored_before_the_fold(store, home, salt)
    settings = settings_file(folder, {old: "Orion"})
    args = ["--refold", "--store", str(path), "--claude-dir", str(home), "--antigravity-dir", str(tmp_path / "no-ag")]
    assert bf.main([*args, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "labels_to_carry=1" in out and "labels_carried=0" in out and new not in st.load(settings).labels
    assert bf.main(args) == 0
    out = capsys.readouterr().out
    assert "labels_carried=1" in out and "Orion" not in out and "CANARY" not in out and old not in out
    assert st.load(settings).labels == {old: "Orion", new: "Orion"}
