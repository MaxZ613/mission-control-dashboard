"""A7 fix round: the idle budget. The transcript adapter skips files whose listing stamp has not changed since a settled pass,
caches an unchanged meta.json, and the collector backs its transcript poll off to 30 s after a quiet spell (a hook event or
new data wakes it at once). Synthetic temp trees and an in-memory store only."""

import os
from datetime import datetime, timedelta, timezone

import agents_fixtures as fx
import pytest

from core.agents import collector
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

T0 = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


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


class CountingStore:
    """The store, with its cursor lookups counted (a skipped file never asks for its cursor)."""

    def __init__(self, store):
        self.store, self.lookups = store, 0

    def get_cursor(self, cursor_id):
        self.lookups += 1
        return self.store.get_cursor(cursor_id)

    def append(self, events, cursor):
        return self.store.append(events, cursor)


def adapter(root, salt, clock=None):
    return ClaudeTranscriptAdapter(root, salt, clock=clock or Clock())


def settled_tree(root):
    fx.write_jsonl(fx.main_path(root), fx.session_records())
    fx.write_jsonl(fx.sub_path(root), fx.subagent_records())
    fx.write_meta(root)


# --- the adapter's skip ---------------------------------------------------------------------------------------------------------
def test_an_unchanged_settled_file_is_skipped_without_a_cursor_lookup(root, salt, store):
    settled_tree(root)
    a = adapter(root, salt)
    first = ingest_once(a, store)
    assert first.inserted > 0 and a.stats.skipped_files == 0
    counting = CountingStore(store)
    again = ingest_once(a, counting)
    assert again.events == 0 and a.stats.skipped_files == 2 and counting.lookups == 0
    assert a.stats.files_seen == 4  # both files were listed twice; the second time neither was looked at


def test_an_appended_line_is_never_skipped_and_is_read_once(root, salt, store):
    settled_tree(root)
    a = adapter(root, salt)
    ingest_once(a, store)
    ingest_once(a, store)
    fx.append_jsonl(fx.main_path(root), [fx.assistant(50, 20, "m_new", stop="end_turn")])
    result = ingest_once(a, store)
    assert result.inserted == 2  # the new usage and its turn.ended, read at once
    assert ingest_once(a, store).events == 0  # and settled again


def test_a_changed_mtime_with_the_same_size_is_looked_at_again(root, salt, store):
    settled_tree(root)
    a = adapter(root, salt)
    ingest_once(a, store)
    path = fx.main_path(root)
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    counting = CountingStore(store)
    ingest_once(a, counting)
    assert counting.lookups == 1 and a.stats.skipped_files == 1  # the main file only: the subagent was skipped


def test_a_file_with_a_pending_run_is_polled_until_the_grace_flush(root, salt, store):
    clock = Clock()
    fx.write_jsonl(fx.main_path(root), [fx.user_prompt(1, 1)])  # a run seen, no model yet: pending for the grace period
    a = adapter(root, salt, clock)
    assert ingest_once(a, store).inserted == 0
    for _ in range(3):
        counting = CountingStore(store)
        ingest_once(a, counting)
        assert counting.lookups == 1 and a.stats.skipped_files == 0  # never skipped while a run waits for time
    clock.advance(a.pending_grace_s + 1)
    assert ingest_once(a, store).inserted == 1  # run.started after the grace
    counting = CountingStore(store)
    ingest_once(a, counting)
    assert counting.lookups == 0 and a.stats.skipped_files == 1  # settled now


def test_a_changed_meta_json_is_looked_at_again(root, salt, store):
    fx.write_jsonl(fx.sub_path(root), fx.subagent_records())
    fx.write_meta(root, finished=False)
    a = adapter(root, salt)
    ingest_once(a, store)
    assert ingest_once(a, store).events == 0 and a.stats.skipped_files == 1
    fx.write_meta(root, finished=True, extra="x" * 8)  # the subagent finished: run.ended must come
    result = ingest_once(a, store)
    assert result.inserted == 1 and a.stats.skipped_files == 1


def test_force_flush_never_skips(root, salt, store):
    settled_tree(root)
    a = adapter(root, salt)
    ingest_once(a, store)
    counting = CountingStore(store)
    ingest_once(a, counting, force_flush=True)
    assert counting.lookups == 2 and a.stats.skipped_files == 0


def test_a_consumer_that_stops_early_does_not_mark_the_file_settled(root, salt, store):
    settled_tree(root)
    a = adapter(root, salt)
    batches = a.poll(store.get_cursor)
    next(batches)  # one batch taken but never stored, then the generator is closed
    batches.close()
    counting = CountingStore(store)
    assert ingest_once(a, counting).inserted > 0 and counting.lookups == 2


def test_forget_emitted_looks_at_every_file_again(root, salt, store):
    settled_tree(root)
    a = adapter(root, salt)
    ingest_once(a, store)
    a.forget_emitted()  # what the collector calls after a wipe or a failed poll
    counting = CountingStore(store)
    ingest_once(a, counting)
    assert counting.lookups == 2 and a.stats.skipped_files == 0


def test_an_unlistable_stamp_is_never_trusted(root, salt, store, monkeypatch):
    settled_tree(root)
    a = adapter(root, salt)
    monkeypatch.setattr(ClaudeTranscriptAdapter, "_stamp_of", staticmethod(lambda entry: None))
    ingest_once(a, store)
    counting = CountingStore(store)
    ingest_once(a, counting)
    assert counting.lookups == 2 and a.stats.skipped_files == 0


def test_an_unchanged_meta_json_is_parsed_once(root, salt, store, monkeypatch):
    fx.write_jsonl(fx.sub_path(root), fx.subagent_records())
    fx.write_meta(root, finished=False)
    a = adapter(root, salt)
    opened = []
    real_open = a._open

    def spy(rel, path):
        opened.append(rel)
        return real_open(rel, path)

    monkeypatch.setattr(a, "_open", spy)
    ingest_once(a, store)
    a.forget_emitted()  # also clears the meta cache: one more parse
    ingest_once(a, store)
    metas = [r for r in opened if r.endswith(".meta.json")]
    assert len(metas) == 2
    fx.append_jsonl(fx.sub_path(root), [fx.assistant(150, 12, "m_sub_new", stop="end_turn", isSidechain=True,
                                                      agentId=fx.AGENT)])
    ingest_once(a, store)  # the transcript changed, its meta did not: no third parse
    assert len([r for r in opened if r.endswith(".meta.json")]) == 2


# --- the collector's backoff ------------------------------------------------------------------------------------------------------
class FakeTranscripts:
    """poll() yields the batches queued in `next`; each batch "stores" its count (see make_collector)."""

    def __init__(self):
        self.next: list[int] = []

    def poll(self, get_cursor, *, force_flush=False):
        batches, self.next = self.next, []
        yield from batches


class Ticker:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def make_collector(tmp_path, extra=None):
    store = Store(tmp_path / "s" / "e.sqlite3", Salt.fixed())
    tx = FakeTranscripts()
    clock = Ticker()
    c = collector.Collector(store, {"claude.transcript": tx, **(extra or {})}, clock=clock)

    def store_batch(count):
        c.counts["inserted"] += count

    c._store_batch = store_batch
    return c, tx, clock, store


def one_pass(c, tx, clock, inserted=0):
    tx.next = [inserted] if inserted else []
    c._transcript_slice(budget=None)
    return c.sources["claude.transcript"].next_due - clock.now


def test_the_transcript_poll_backs_off_to_30_s_after_a_quiet_spell(tmp_path):
    c, tx, clock, store = make_collector(tmp_path)
    with store:
        gaps = [one_pass(c, tx, clock) for _ in range(collector.TRANSCRIPT_QUIET_PASSES + 2)]
        quiet = collector.TRANSCRIPT_QUIET_PASSES
        assert gaps[:quiet - 1] == [5.0] * (quiet - 1)
        assert gaps[quiet - 1:] == [30.0] * 3
        assert collector.CADENCE["claude.transcript"] * collector.TRANSCRIPT_IDLE_FACTOR == 30.0  # the worst case
        assert one_pass(c, tx, clock, inserted=3) == 5.0  # new data: back to 5 s at once
        assert c.sources["claude.transcript"].empty_passes == 0


def test_a_hook_event_wakes_a_backed_off_transcript_poll_now(tmp_path):
    c, tx, clock, store = make_collector(tmp_path)
    with store:
        for _ in range(collector.TRANSCRIPT_QUIET_PASSES):
            one_pass(c, tx, clock)
        state = c.sources["claude.transcript"]
        assert state.next_due == clock.now + 30.0

        class Ingest:
            def apply_pending(self, _collector):
                return 1

        c.ingest = Ingest()
        status, body = c._command(collector.Command("ingest"))
        assert status == 200 and body["events"] == 1
        assert state.next_due == clock.now and state.empty_passes == 0
        assert c.transcript_interval() == 5.0


def test_a_hook_event_while_active_does_not_pull_the_poll_forward(tmp_path):
    c, tx, clock, store = make_collector(tmp_path)
    with store:
        one_pass(c, tx, clock)
        state = c.sources["claude.transcript"]
        due = state.next_due
        c.wake_transcripts()
        assert state.next_due == due  # not backed off: a burst of hooks does not turn into a burst of passes


def test_new_data_from_another_source_wakes_the_transcript_poll(tmp_path):
    class Registry:
        def __init__(self):
            self.batches = []

        def poll(self, get_cursor):
            batches, self.batches = self.batches, []
            yield from batches

    registry = Registry()
    c, tx, clock, store = make_collector(tmp_path, {"claude.registry": registry})
    with store:
        for _ in range(collector.TRANSCRIPT_QUIET_PASSES):
            one_pass(c, tx, clock)
        state = c.sources["claude.transcript"]
        c._poll_simple("claude.registry")  # nothing new: still backed off
        assert state.next_due == clock.now + 30.0
        registry.batches = [2]
        c._poll_simple("claude.registry")
        assert state.next_due == clock.now and state.empty_passes == 0


def test_without_transcripts_waking_is_harmless(tmp_path):
    with Store(tmp_path / "s" / "e.sqlite3", Salt.fixed()) as store:
        c = collector.Collector(store, {})
        c.wake_transcripts()
