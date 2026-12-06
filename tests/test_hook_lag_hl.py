"""Stage 5.2 HL: hook messages are taken in at once, not after a long file pass (docs/briefs/s5-2-hook-lag.md).

Synthetic payloads, events and transcripts only (the A5 harness, tests/agents_fixtures.py); no real transcript, store,
token or settings is opened. Covers:
  * the time: a hook's events carry the moment it was received, however long it waited in the queue;
  * the ordering rules judged at that moment: S3 (a late PostToolUse after a Stop), S4 (another source's fresh waiting
    state or turn end), the label lag (the label's own call's PreToolUse), each for an out-of-order arrival and for a
    queue that waited;
  * the yield: a hook received during a long transcript pass (files that yield nothing, and slow batches) reaches the
    store, and the served row, before the pass ends; a burst of hooks never starves the pass; a hook never jumps ahead
    of a wipe queued before it; a failure while taking hooks in never stops the pass;
  * the adapter's seam: called before each file looked at, never for a skipped one;
  * a restart and a refold keep the times.
"""

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agents_a5_fixtures as a5
import agents_fixtures as fx
import pytest
import wi_n_fixtures as wn

from core.agents import api, channel, collector, hook_ingest, schema
from core.agents import projections as pj
from core.agents.adapters import claude_transcript as ct
from core.agents.salt import Salt
from core.agents.store import Store, StoreReader, to_ts
from tools import demo_agents as da

RUN = a5.RUN
T0 = datetime(2026, 11, 28, 10, 55, 39, 215000, tzinfo=timezone.utc)
QUEUE_WAIT = timedelta(seconds=20)  # the measured wait (planner, 2026-11-28)


@pytest.fixture
def h(tmp_path):
    harness = a5.Harness(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


class Clocks:
    """The ingest's two clocks, moved by hand: `wall` (the events' time) and `mono` (the S3 window, the caps)."""

    def __init__(self, ingest, at=T0):
        self.at, self.mono = at, 1000.0
        ingest.clock, ingest.mono = (lambda: self.at), (lambda: self.mono)

    def wait(self, delta: timedelta) -> None:
        self.at += delta
        self.mono += delta.total_seconds()


def statuses(h, run=RUN):
    return [(e["ts"], e["data"]["status"]) for e in h.hook_events() if e["type"] == "run.status" and e["run_id"] == run]


def outside(h, etype, ts, status="idle", waiting=None):
    """Another source's event (a registry status or a transcript turn end), stored through the collector."""
    if etype == "turn.ended":
        event = da.turn_ended(RUN, ts)
    else:
        event = schema.build_event("run.status", agent_kind="claude-code", native_key=f"{RUN}:reg:{ts}:{status}", ts=ts,
                                   observed_ts=ts, run_id=RUN, data={"status": status, "waiting_for": waiting},
                                   source_kind="claude.registry", adapter_version="1.0.0")
    h.collector._store_batch(hook_ingest._Batch([event]))


# --- the time ----------------------------------------------------------------------------------------------------------------
def test_a_hook_carries_the_moment_it_was_received_not_the_moment_the_writer_built_it(h):
    clocks = Clocks(h.collector.ingest)
    h.hook(a5.payload("UserPromptSubmit"))
    clocks.wait(timedelta(seconds=1))
    h.hook(a5.payload("Stop"))
    clocks.wait(QUEUE_WAIT)  # the writer is busy with a long pass meanwhile
    h.pump()
    [prompt] = [e for e in h.hook_events() if e["type"] == "turn.prompted"]
    assert (prompt["ts"], prompt["observed_ts"]) == (to_ts(T0), to_ts(T0))
    assert statuses(h) == [(to_ts(T0 + timedelta(seconds=1)), "idle")]


def test_a_direct_build_without_a_receipt_time_is_stamped_now(h):
    clocks = Clocks(h.collector.ingest)
    tracker = h.collector.tracker
    [event] = h.collector.ingest.build({"event": "UserPromptSubmit", "session_id": a5.SESSION}, live={RUN},
                                       known=tracker._runs, tracker=tracker, latest={})
    assert event["ts"] == to_ts(clocks.at)


def test_the_queue_holds_each_observation_with_its_receipt_times_in_order():
    ingest = hook_ingest.HookIngest(Salt.fixed())
    clocks = Clocks(ingest)
    for n in range(3):
        ingest.offer({"event": "Stop", "session_id": a5.SESSION}, 0)
        clocks.wait(timedelta(seconds=n + 1))
    assert ingest.snapshot()["queued"] == 3
    got = ingest.drain()
    assert [(r.at, r.mono) for r in got] == [(T0, 1000.0), (T0 + timedelta(seconds=1), 1001.0),
                                             (T0 + timedelta(seconds=3), 1003.0)]
    assert ingest.snapshot()["queued"] == 0 and ingest.snapshot()["last_age_s"] == {"Stop": 3.0}


# --- the ordering rules at the receipt time ------------------------------------------------------------------------------------
def test_s3_a_late_post_tool_use_after_a_stop_is_held_when_both_waited_in_the_queue(h):
    clocks = Clocks(h.collector.ingest)
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_hl1"))
    clocks.wait(timedelta(seconds=1))
    h.hook(a5.payload("Stop"))
    clocks.wait(timedelta(seconds=0.5))
    h.hook(a5.payload("PostToolUse", tool_use_id="toolu_hl1"))  # spawned before the Stop, received just after it
    clocks.wait(QUEUE_WAIT)
    h.pump()
    assert [s for _ts, s in statuses(h)] == ["working", "idle"]
    assert h.collector.ingest.held["post_tool_after_stop"] == 1


def test_s3_a_late_post_tool_use_drained_after_a_long_pass_still_never_undoes_the_stop(h):
    clocks = Clocks(h.collector.ingest)
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_hl2"))
    h.hook(a5.payload("Stop"))
    h.pump()  # the Stop is stored at once
    clocks.wait(timedelta(seconds=0.5))
    h.hook(a5.payload("PostToolUse", tool_use_id="toolu_hl2"))  # late by half a second...
    clocks.wait(QUEUE_WAIT)  # ...but taken in only after a 20 s pass: still late
    h.pump()
    assert [s for _ts, s in statuses(h)] == ["working", "idle"]
    assert h.collector.ingest.held["post_tool_after_stop"] == 1


def test_s3_new_work_seconds_after_a_stop_is_work_though_both_waited_in_the_same_queue(h):
    # the receipt times tell them apart: judged at the writer's time they looked simultaneous and the work was held
    clocks = Clocks(h.collector.ingest)
    h.hook(a5.payload("Stop"))
    clocks.wait(timedelta(seconds=hook_ingest.LATE_POST_WINDOW_S + 1))
    h.hook(a5.payload("PostToolUse", tool_use_id="toolu_hl3"))
    clocks.wait(QUEUE_WAIT)
    h.pump()
    assert [s for _ts, s in statuses(h)] == ["idle", "working"]
    assert h.collector.ingest.held["post_tool_after_stop"] == 0


@pytest.mark.parametrize("ending, rule", [("Stop", "idle_over_outside_waiting"), ("SessionEnd", "ended_over_outside_waiting")])
def test_s4_a_fresh_outside_waiting_state_holds_a_hook_that_waited_in_the_queue(h, ending, rule):
    clocks = Clocks(h.collector.ingest)
    outside(h, "run.status", to_ts(T0 - timedelta(seconds=3)), "waiting_approval", "permission prompt")
    h.hook(a5.payload(ending))  # 3 s after the registry saw the prompt...
    clocks.wait(QUEUE_WAIT)  # ...taken in 23 s after it: judged at its receipt, it is still held
    h.pump()
    assert h.collector.tracker.snapshot(T0)[RUN].status == "waiting_approval"
    assert h.collector.ingest.held[rule] == 1


def test_s4_an_outside_waiting_state_recorded_after_the_receipt_holds_the_hook_too(h):
    clocks = Clocks(h.collector.ingest)
    h.hook(a5.payload("Stop"))
    clocks.wait(QUEUE_WAIT)
    outside(h, "run.status", to_ts(T0 + timedelta(seconds=2)), "waiting_input", "input needed")  # stored meanwhile
    h.pump()
    assert h.collector.tracker.snapshot(T0 + QUEUE_WAIT)[RUN].status == "waiting_input"
    assert h.collector.ingest.held["idle_over_outside_waiting"] == 1


def test_s4_an_outside_waiting_state_older_than_the_hold_is_cleared_as_before(h):
    clocks = Clocks(h.collector.ingest)
    outside(h, "run.status", to_ts(T0 - timedelta(seconds=hook_ingest.OTHER_WAITING_HOLD_S + 1)), "waiting_approval",
            "permission prompt")
    h.hook(a5.payload("Stop"))
    clocks.wait(QUEUE_WAIT)
    h.pump()
    assert h.collector.tracker.snapshot(T0 + QUEUE_WAIT)[RUN].status == "idle"
    assert h.collector.ingest.held["idle_over_outside_waiting"] == 0


@pytest.mark.parametrize("etype", ["turn.ended", "run.status"])
def test_s4_a_prompt_seconds_after_another_sources_turn_end_is_held_though_it_waited(h, etype):
    clocks = Clocks(h.collector.ingest, T0 - timedelta(seconds=5))
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_hl4"))
    h.pump()
    clocks.wait(timedelta(seconds=3))
    outside(h, etype, to_ts(clocks.at))  # the turn ends (the transcript, or the registry goes idle)...
    clocks.wait(timedelta(seconds=2))
    h.hook(a5.payload("UserPromptSubmit"))  # ...and a prompt claim 2 s later is held, though taken in 22 s later
    clocks.wait(QUEUE_WAIT)
    h.pump()
    assert [e for e in h.hook_events() if e["type"] == "turn.prompted"] == []
    assert h.collector.ingest.held["prompt_over_outside_end"] == 1


def label_payload():
    return {"hook_event_name": hook_ingest.LABEL_EVENT, "session_id": a5.SESSION, "label": "needs_you"}


def test_the_label_lag_measures_the_real_gap_so_the_labels_own_call_drained_late_never_voids_it(h):
    clocks = Clocks(h.collector.ingest)
    h.hook(label_payload())
    h.pump()  # the label is taken in at once
    clocks.wait(timedelta(seconds=1))
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_hl5"))  # its own call's hook, 1 s late (async)...
    clocks.wait(timedelta(seconds=1))
    h.hook(a5.payload("Stop"))
    clocks.wait(QUEUE_WAIT)  # ...both taken in after a 20 s pass
    h.pump()
    row = h.collector.tracker.snapshot(clocks.at)[RUN]
    assert (row.status, row.turn_label) == ("waiting_input", "needs_you")


def test_the_label_lag_still_voids_a_label_when_a_hook_call_came_well_after_it(h):
    clocks = Clocks(h.collector.ingest)
    h.hook(label_payload())
    clocks.wait(timedelta(seconds=pj.LABEL_HOOK_LAG_S + 1))
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_hl6"))  # work went on after the label
    clocks.wait(timedelta(seconds=1))
    h.hook(a5.payload("Stop"))
    h.pump()
    row = h.collector.tracker.snapshot(clocks.at)[RUN]
    assert row.status == "idle" and row.turn_label is None


# --- a restart and a refold keep the times -------------------------------------------------------------------------------------
def test_a_hook_stored_after_a_newer_outside_status_is_ordered_by_its_receipt_live_refolded_restarted_and_served(h):
    # the case the receipt time creates: a hook received at T0 reaches the store AFTER a registry status of T0 + 10 s.
    # Fed in store order, the live tracker, a refold, a restart and the page must all still put it first.
    clocks = Clocks(h.collector.ingest)
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_hl7"))
    h.pump()
    clocks.wait(timedelta(seconds=1))
    h.hook(a5.payload("Stop"))  # received at T0 + 1 s, still queued...
    outside(h, "run.status", to_ts(T0 + timedelta(seconds=10)), "working")  # ...while the registry's newer status lands
    clocks.wait(QUEUE_WAIT)
    h.pump()  # the Stop is stored now, after it
    now = clocks.at
    want = ("working", to_ts(T0 + timedelta(seconds=10)))
    seqs = {e["data"]["status"]: s for s, e in h.store.events(limit=100) if e["type"] == "run.status"}
    assert seqs["idle"] > max(v for k, v in seqs.items() if k != "idle")  # (stored last)
    live = h.collector.tracker.snapshot(now)[RUN]
    assert (live.status, live.transitions[-1][0]) == want
    h.collector.rebuild()  # the refold
    assert h.collector.tracker.snapshot(now)[RUN] == live
    again = collector.Collector(h.store, {"claude.registry": a5.FakeRegistry((RUN,))})  # a restart over the same store
    again.rebuild()
    assert again.tracker.snapshot(now)[RUN] == live
    view = api.AgentsView(h.store.path, clock=lambda: now, local_tz=timezone.utc, load_agents_settings=wn.settings,
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)
    view.refresh(force=True)
    served = view.snapshot(now)[RUN]
    assert (served.status, served.transitions[-1][0]) == want


# --- the yield during a long pass ----------------------------------------------------------------------------------------------
class SlowPass:
    """Stands in for the transcript adapter on a busy machine: `files` files, each `per_file` s to look at. With
    `yields` False none of them yields a batch (files that did not change, a pass that never settles), so before HL the
    writer took no command until the pass ended; with True each file yields one empty batch. With the seam it pauses
    between files when the collector asks, as the real adapter does."""

    def __init__(self, files=40, per_file=0.1, *, yields=False, seam=True):
        self.files, self.per_file, self.yields = files, per_file, yields
        if seam:
            self.between_files = None  # the collector sets it
        self.sanitizer = type("S", (), {"other": 0, "hits": 0})()
        self.stats = type("St", (), {"as_counts": lambda self, san=None: {}})()
        self.done = 0
        self.reached = threading.Event()  # set when the pass has looked at 3 files
        self.passes = 0

    def poll(self, get_cursor, force_flush=False):
        self.passes += 1
        self.done = 0
        for n in range(self.files):
            seam = getattr(self, "between_files", None)
            if seam is not None and seam():
                yield ct.PAUSE  # as the real adapter does
            time.sleep(self.per_file)
            self.done = n + 1
            if n == 2:
                self.reached.set()
            if self.yields:
                yield type("B", (), {"events": [], "cursor": None})()


class Running:
    """A collector running its real loop on its own thread (the store is opened there: the writer's connection), with
    the channel and the ingest route (the A5 harness's pieces), over a slow transcript pass. The test thread reads the
    store with its own read-only connection, as server.py does."""

    def __init__(self, tmp_path, slow: SlowPass, *, slice_s=collector.SLICE_S, seed=()):
        self.tmp = Path(tmp_path)
        self.path = self.tmp / "events.sqlite3"
        self.slow, self.slice_s, self.seed = slow, slice_s, list(seed)
        self.ready = threading.Event()
        self.c = self.server = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        secret_dir = self.tmp / "mc"
        secret_dir.mkdir(parents=True, exist_ok=True)
        (secret_dir / hook_ingest.TOKEN_FILE).write_text(a5.INGEST_KEY.hex() + "\n", encoding="ascii")
        salt = Salt.fixed()
        with Store(self.path, salt, checkpoint_every=0) as store:
            c = collector.Collector(store, {"claude.registry": a5.FakeRegistry((RUN,)), "claude.transcript": self.slow},
                                    slice_s=self.slice_s)
            principal = hook_ingest.IngestPrincipal(secret_dir, key=a5.INGEST_KEY, check=a5.ok_check)
            routes = hook_ingest.attach(c, secret_dir, a5.INGEST_KEY, salt, bucket=hook_ingest.TokenBucket(10_000, 10_000),
                                        principal=principal)
            if self.seed:
                c._store_batch(hook_ingest._Batch(self.seed))
            self.server = channel.ChannelServer(0, routes)
            serving = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            serving.start()
            self.c = c
            self.ready.set()
            try:
                c.run()
            finally:
                self.server.shutdown()
                self.server.server_close()
                serving.join(timeout=5)

    def __enter__(self):
        self.thread.start()
        assert self.ready.wait(10)
        return self

    def __exit__(self, *exc):
        self.c.stop.set()
        self.thread.join(timeout=30)

    def hook(self, obj):
        return a5.post_ingest(self.server.port, obj)[0]

    def hook_events(self) -> list[dict]:
        with StoreReader.open(self.path) as reader:
            return [e for e in reader.iter_events() if e["source"]["auth"] == hook_ingest.AUTH]

    def stored_at(self, etype, deadline_s=15.0) -> float | None:
        end = time.monotonic() + deadline_s
        while time.monotonic() < end:
            if any(e["type"] == etype for e in self.hook_events()):
                return time.monotonic()
            time.sleep(0.01)
        return None


def test_the_real_adapter_is_wired_to_pause_between_its_files(tmp_path):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        adapter = ct.ClaudeTranscriptAdapter(tmp_path / "claude", Salt.fixed())
        made = collector.Collector(store, {"claude.transcript": adapter})
        assert adapter.between_files == made._pause_wanted
        assert ct.ClaudeTranscriptAdapter(tmp_path / "x", Salt.fixed()).between_files is None  # tools, tests: nothing
    finally:
        store.close()


@pytest.mark.timeout(60)
def test_a_hook_received_during_a_long_pass_of_quiet_files_is_stored_before_the_pass_ends(tmp_path):
    slow = SlowPass(files=40, per_file=0.1)
    with Running(tmp_path, slow) as r:
        assert slow.reached.wait(10)
        sent_wall, sent = datetime.now(timezone.utc), time.monotonic()
        assert r.hook(a5.payload("Stop")) == 200
        answered_wall = datetime.now(timezone.utc)
        stored = r.stored_at("run.status")
        files_then = slow.done
    assert stored is not None and stored - sent < 1.5
    assert files_then < slow.files and slow.passes == 1  # the pass had not ended
    [event] = [e for e in r.hook_events() if e["type"] == "run.status"]
    assert to_ts(sent_wall - timedelta(milliseconds=1)) <= event["ts"] <= to_ts(answered_wall + timedelta(milliseconds=1))


@pytest.mark.timeout(60)
def test_a_hook_received_during_slow_batches_is_stored_after_the_batch_not_after_the_slice(tmp_path):
    # a long slice (the writer would take commands only when it ends) and an adapter with no seam: the batches decide
    slow = SlowPass(files=40, per_file=0.1, yields=True, seam=False)
    with Running(tmp_path, slow, slice_s=60.0) as r:
        assert slow.reached.wait(10)
        sent = time.monotonic()
        assert r.hook(a5.payload("Stop")) == 200
        stored = r.stored_at("run.status")
        files_then = slow.done
    assert stored is not None and stored - sent < 1.5 and files_then < slow.files


def needs_you_state(now: datetime) -> list:
    """A live session whose turn ended 70 s ago with a needs-you label (the registry went idle), as the page reads it."""
    def ago(s):
        return to_ts(now - timedelta(seconds=s))
    label = schema.build_event(
        "turn.labeled", agent_kind="claude-code", native_key=f"{RUN}:hook:TurnLabel:{ago(75)}", ts=ago(75),
        observed_ts=ago(75), run_id=RUN, data={"label": "needs_you"}, source_kind=hook_ingest.SOURCE_KIND,
        adapter_version=hook_ingest.ADAPTER_VERSION, attribution="path", auth=hook_ingest.AUTH)
    label["source"]["claim"] = "live"
    schema.validate_event(label)
    return [da.started(RUN, ago(600), project=wn.ATLAS), da.status(RUN, ago(300), "working"), da.prompted(RUN, ago(290)),
            da.usage(RUN, ago(100), 1), label, da.turn_ended(RUN, ago(70)), da.status(RUN, ago(68), "idle")]


def served_reason(store_path) -> str | None:
    now = datetime.now(timezone.utc)
    view = api.AgentsView(store_path, clock=lambda: now, local_tz=timezone.utc, load_agents_settings=wn.settings,
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)
    items = api.attention(view, "full", now)["items"]
    return next((i["reason"] for i in items if i["run_id"] == RUN), None)


@pytest.mark.timeout(60)
def test_the_served_row_stops_waiting_within_1_s_of_a_prompt_while_a_long_pass_runs(tmp_path):
    slow = SlowPass(files=60, per_file=0.1)
    with Running(tmp_path, slow, seed=needs_you_state(datetime.now(timezone.utc))) as r:
        assert served_reason(r.path) == "waiting_input"
        assert slow.reached.wait(10)
        sent = time.monotonic()
        assert r.hook(a5.payload("UserPromptSubmit")) == 200
        cleared = None
        while time.monotonic() - sent < 10:
            if served_reason(r.path) is None:
                cleared = time.monotonic()
                break
            time.sleep(0.02)
        files_then = slow.done
    assert cleared is not None and cleared - sent < 1.5, "the row still waited"
    assert files_then < slow.files


@pytest.mark.timeout(60)
def test_a_burst_of_hooks_never_starves_the_pass_and_every_hook_is_stored(tmp_path, monkeypatch):
    monkeypatch.setitem(hook_ingest.SESSION_CAPS, "tool", 100_000)  # the per-session cap is not what is tested here
    slow = SlowPass(files=30, per_file=0.05)
    sent = []
    with Running(tmp_path, slow) as r:
        assert slow.reached.wait(10)
        started = time.monotonic()
        while slow.done < slow.files and time.monotonic() - started < 20:
            n = len(sent)
            if r.hook(a5.payload("PreToolUse", tool_use_id=f"toolu_burst{n:04d}")) == 200:
                sent.append(n)
        took = time.monotonic() - started
        assert slow.done == slow.files and took < 20  # the pass ended while hooks kept coming
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if len([e for e in r.hook_events() if e["type"] == "tool.started"]) == len(sent):
                break
            time.sleep(0.02)
        stored = len([e for e in r.hook_events() if e["type"] == "tool.started"])
    assert sent and stored == len(sent)


def test_a_pause_comes_only_when_a_command_waits_and_each_resume_reads_a_file_so_a_flood_never_starves_the_pass(tmp_path):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        slow = SlowPass(files=5, per_file=0.0)
        made = collector.Collector(store, {"claude.transcript": slow})
        made._transcript_slice(budget=60.0)  # nothing waits, time is left: the whole pass in one slice
        assert slow.done == 5 and made._tx is None and slow.passes == 1
        made.submit("rebuild")  # a command that stays queued (as in a flood that never ends)
        steps = []
        for _ in range(20):
            made._transcript_slice(budget=60.0)
            steps.append(slow.done)
            if made._tx is None:
                break
        assert steps == [0, 1, 2, 3, 4, 5]  # a pause before each file, and each resume reads one
    finally:
        store.close()


def test_a_pass_also_pauses_between_files_when_the_slice_is_up(tmp_path):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        slow = SlowPass(files=20, per_file=0.05)
        made = collector.Collector(store, {"claude.transcript": slow})
        made._transcript_slice(budget=0.2)
        assert made._tx is not None and 0 < slow.done < 20  # the loop's top (the other polls) runs now
        made._close_tx()
    finally:
        store.close()


def test_run_once_reads_through_its_pauses_and_runs_the_commands_after(tmp_path):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        slow = SlowPass(files=4, per_file=0.0)
        made = collector.Collector(store, {"claude.transcript": slow})
        future = made.submit("rebuild")
        made.run_once()
        assert slow.done == 4 and slow.passes == 1 and future.result(timeout=1)[0] == 200
    finally:
        store.close()


@pytest.mark.parametrize("name", ["wipe", "rebuild", "settings"])
def test_commands_queued_mid_pass_run_at_the_next_pause_in_order_and_a_wipe_closes_the_pass(tmp_path, name):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        slow = SlowPass(files=6, per_file=0.0)
        made = collector.Collector(store, {"claude.transcript": slow}, settings=wn.settings())
        first = made.submit(name, **({"body": {"titles": False}} if name == "settings" else {}))
        second = made.submit("rebuild")
        made._transcript_slice(budget=60.0)
        assert slow.done == 0 and made._tx is not None  # paused before the first file
        made._run_commands()
        assert first.done() and second.done() and made.commands.empty()  # both ran, in their order, at the pause
        if name == "wipe":
            assert made._tx is None  # the wipe closed the paused pass (no file was open)
        else:
            made._transcript_slice(budget=60.0)
            assert slow.done == 6 and made._tx is None
    finally:
        store.close()


# --- the adapter's seam --------------------------------------------------------------------------------------------------------
def test_the_adapter_calls_the_seam_before_each_file_it_looks_at_and_never_for_a_skipped_one(tmp_path):
    claude = fx.build_tree(tmp_path / "claude")
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        adapter = ct.ClaudeTranscriptAdapter(claude, Salt.fixed(), pending_grace_s=0.0, sub_quiet_s=0.0)
        calls, opened = [], []
        real_open = adapter._open

        def spy_open(*args):
            handle = real_open(*args)
            opened.append(handle)
            return handle

        adapter._open = spy_open
        adapter.between_files = lambda: calls.append(all(h.closed for h in opened))  # no file is open at a call
        for _ in range(2):  # the second pass settles what the first left pending
            for batch in adapter.poll(store.get_cursor, force_flush=True):
                store.append(batch.events, batch.cursor)
        looked = adapter.stats.files_seen - adapter.stats.skipped_files
        assert len(calls) == looked + 2 and looked >= 3 and all(calls)  # (+1 a pass: after the listing)
        before, skipped_before = len(calls), adapter.stats.skipped_files
        for batch in adapter.poll(store.get_cursor):  # nothing changed and the files settled: they are skipped
            store.append(batch.events, batch.cursor)
        skipped_now = adapter.stats.skipped_files
        assert skipped_now > skipped_before
        assert len(calls) - before == (adapter.stats.files_seen - skipped_now) - looked + 1
    finally:
        store.close()


def test_the_adapter_pauses_before_each_file_only_when_the_seam_asks_and_a_pause_carries_nothing(tmp_path):
    claude = fx.build_tree(tmp_path / "claude")
    for asked in (True, False):
        store = Store(tmp_path / f"events-{asked}.sqlite3", Salt.fixed())
        try:
            adapter = ct.ClaudeTranscriptAdapter(claude, Salt.fixed())
            adapter.between_files = lambda: asked
            batches = list(adapter.poll(store.get_cursor, force_flush=True))
            pauses = [b for b in batches if b is ct.PAUSE]
            looked = adapter.stats.files_seen - adapter.stats.skipped_files
            assert len(pauses) == (looked + 1 if asked else 0) and looked >= 3  # (+1: after the listing)
            assert (ct.PAUSE.events, ct.PAUSE.cursor) == ([], None)
            assert sum(len(b.events) for b in batches) > 0  # the files' own batches still come
        finally:
            store.close()


# --- HL fix round: the slice deadline, a mid-file return, the pause after the listing ---------------------------------------
def test_the_slice_deadline_is_cleared_when_a_slice_returns_so_no_pause_is_asked_outside_one(tmp_path):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        slow = SlowPass(files=20, per_file=0.05)
        made = collector.Collector(store, {"claude.transcript": slow})
        made._transcript_slice(budget=0.1)  # its time runs out mid-pass
        assert made._tx is not None and made._slice_deadline is None and made._pause_wanted() is False
        made._close_tx()
    finally:
        store.close()


@pytest.mark.parametrize("name", ["wipe", "settings"])
def test_a_slice_returns_after_a_stored_batch_when_a_command_waits_and_the_command_then_runs_safely(tmp_path, name):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        slow = SlowPass(files=5, per_file=0.0, yields=True, seam=False)  # no pause point: only the batches
        made = collector.Collector(store, {"claude.transcript": slow}, settings=wn.settings())
        future = made.submit(name, **({"body": {"titles": False}} if name == "settings" else {}))
        made._transcript_slice(budget=60.0)
        assert slow.done == 1 and made._tx is not None  # back at the loop's top after the first file's batch
        made._run_commands()
        assert future.done() and future.result()[0] in (200, 503)
        if name == "wipe":
            assert made._tx is None  # the wipe closed the pass between its batches
        else:
            made._transcript_slice(budget=60.0)
            assert slow.done == 5 and made._tx is None  # the pass goes on where it stopped
    finally:
        store.close()


def test_the_real_adapter_pauses_after_its_listing_before_any_file_is_read(tmp_path):
    claude = fx.build_tree(tmp_path / "claude")
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        adapter = ct.ClaudeTranscriptAdapter(claude, Salt.fixed())
        made = collector.Collector(store, {"claude.transcript": adapter})
        made.submit("rebuild")
        made._transcript_slice(budget=60.0)
        assert made._tx is not None and adapter.stats.files_read == 0 and adapter.stats.files_seen == 0
        made._run_commands()
        while made._tx is not None:
            made._transcript_slice(budget=60.0)
        assert adapter.stats.files_read >= 3
    finally:
        store.close()


# --- HL fix round: the writer-stall measure -----------------------------------------------------------------------------------
class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_the_meter_gives_a_stretch_to_its_innermost_step_and_the_rest_to_other():
    clock = FakeClock()
    m = collector.StallMeter(clock)
    m.mark()
    with m.step("maintenance"):
        clock.t += 1
        with m.step("rebuild"):
            clock.t += 5
        clock.t += 1
    clock.t += 3  # unclaimed: other
    m.mark()
    assert m.counts()["stall_max_s"] == 10.0 and m.counts()["stall_max_step"] == "rebuild"
    with m.step("file"):
        clock.t += 2
        m.switch("discover")
        clock.t += 3
        m.switch("file")
        clock.t += 2
    m.mark()  # file 4 s, discover 3 s
    assert (m.longest, m.counts()["stall_5m_step"]) == ((10.0, "rebuild"), "rebuild")
    clock.t += 30
    m.mark()  # 30 s of nothing claimed
    assert m.counts()["stall_max_step"] == "other" and m.counts()["stall_max_s"] == 30.0
    m.switch("discover")  # outside a step: nothing
    m.switch("not-a-word")
    assert m._stack == []


def test_the_meter_keeps_the_last_5_minutes_apart_and_counts_rebuilds_in_them():
    clock = FakeClock()
    m = collector.StallMeter(clock)
    m.mark()
    with m.step("prune"):
        clock.t += 20
    m.rebuilt()
    m.mark()
    assert m.counts() == {"stall_max_s": 20.0, "stall_max_step": "prune", "stall_5m_s": 20.0, "stall_5m_step": "prune",
                          "rebuilds_5m": 1}
    for _ in range(40):  # 400 s of short stretches
        clock.t += 10
        m.mark()
    got = m.counts()
    assert (got["stall_max_s"], got["stall_max_step"]) == (20.0, "prune")  # since start
    assert (got["stall_5m_s"], got["stall_5m_step"], got["rebuilds_5m"]) == (10.0, "other", 0)
    assert m.since(clock.t + 2.5) == 2.5


def test_a_tie_goes_to_the_first_word_and_a_stretch_below_the_keep_floor_stays_out_of_the_window():
    clock = FakeClock()
    m = collector.StallMeter(clock)
    m.mark()
    with m.step("command"):
        clock.t += 1
    with m.step("discover"):
        clock.t += 1
    m.mark()
    assert m.longest == (2.0, "discover")
    clock.t += collector.STALL_KEEP_S / 2
    m.mark()
    assert len(m._recent) == 1


class Slow:
    """A step that moves the fake clock on by `seconds`, once."""

    def __init__(self, clock, seconds=20.0):
        self.clock, self.seconds, self.fired = clock, seconds, threading.Event()

    def __call__(self):
        if not self.fired.is_set():
            self.clock.t += self.seconds
            self.fired.set()


def run_loop_for(made, seconds=1.5):
    """The real loop, on this thread (the store's connection lives here), stopped from a timer."""
    timer = threading.Timer(seconds, made.stop.set)
    timer.start()
    try:
        made.run()
    finally:
        timer.cancel()
    made._refresh_snapshot()
    return made.health()["writer"]


class QuietRegistry(a5.FakeRegistry):
    def __init__(self, slow=None):
        super().__init__((RUN,))
        self.slow = slow

    def poll(self, get_cursor, force_flush=False):
        if self.slow is not None:
            self.slow()
        return iter(())


@pytest.mark.timeout(60)
@pytest.mark.parametrize("word", ["discover", "file", "rebuild", "prune", "command", "maintenance", "other"])
def test_each_slow_step_is_named_as_the_cause_of_the_writer_s_longest_stretch(tmp_path, word):
    claude = fx.build_tree(tmp_path / "claude")
    store = Store(tmp_path / "events.sqlite3", Salt.fixed(), checkpoint_every=0)
    try:
        clock = FakeClock()
        slow = Slow(clock)
        adapter = ct.ClaudeTranscriptAdapter(claude, Salt.fixed())
        registry = QuietRegistry(slow if word == "other" else None)
        made = collector.Collector(store, {"claude.registry": registry, "claude.transcript": adapter}, clock=clock)
        if word == "discover":
            real = adapter.discover
            adapter.discover = lambda: (slow(), real())[1]
        elif word == "file":
            real_poll_source = adapter._poll_source
            files = []

            def poll_source(*args):
                files.append(1)
                if len(files) == 1:
                    made.submit("rebuild")  # the pass pauses before its next file...
                else:
                    slow()  # ...so this one is read in a resumed slice (no listing to name it)
                return (yield from real_poll_source(*args))
            adapter._poll_source = poll_source
        elif word == "rebuild":
            real_iter = store.iter_events

            def iter_events(*a, **k):
                if made.stall._last is not None:  # (the start's rebuild is not inside a stretch)
                    slow()
                return real_iter(*a, **k)
            store.iter_events = iter_events
            made._rebuild_due = clock.t
        elif word == "prune":
            real_prune = store.prune
            store.prune = lambda *a, **k: (slow(), real_prune(*a, **k))[1]
            made._next["prune"] = clock.t
        elif word == "command":
            real_command = made._command
            made._command = lambda c: (slow(), (200, {"ok": True}))[1] if c.name == "slow" else real_command(c)
            made.submit("slow")
        elif word == "maintenance":
            real_checkpoint = store.checkpoint
            store.checkpoint = lambda *a, **k: (slow(), real_checkpoint(*a, **k))[1]
            made._next["checkpoint"] = clock.t
        got = run_loop_for(made)
        assert slow.fired.is_set()
        assert got["stall_max_step"] == word and 20.0 <= got["stall_max_s"] < 21.0
        assert got["stall_5m_step"] == word and set(got) == {"stall_max_s", "stall_max_step", "stall_5m_s",
                                                             "stall_5m_step", "rebuilds_5m", "since_commands_s"}
        assert got["rebuilds_5m"] >= 1  # (the start's rebuild)
    finally:
        store.close()
