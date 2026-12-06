"""Stage 3 A2: the Claude session registry adapter (~/.claude/sessions/*.json -> status observations)."""

import builtins
import io
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import agents_a2_fixtures as a2
import agents_fixtures as fx
import pytest

from core.agents import projections, schema
from core.agents.adapters import _fileio
from core.agents.adapters import claude_registry as reg
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

S1, S2 = fx.SESSION, fx.SESSION2
NOW = datetime(2026, 11, 15, 12, 30, tzinfo=timezone.utc)


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


class Clock:
    def __init__(self, moment=NOW):
        self.moment = moment

    def __call__(self):
        return self.moment


def adapter(tmp_path, salt, alive=None, clock=None):
    live = a2.FakeLiveness(alive)
    return reg.ClaudeRegistryAdapter(tmp_path / "claude", salt, clock=clock or Clock(), liveness=live), live


def ps(pid):
    return str(a2.FT0 + pid)


def events_of(store, etype=None):
    return [e for e in store.iter_events() if etype is None or e["type"] == etype]


# --- the status mapping table ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("status, waiting, expected", [
    ("busy", None, ("working", None)),
    ("idle", None, ("idle", None)),
    ("waiting", "permission prompt", ("waiting_approval", "permission prompt")),
    ("waiting", "sandbox request", ("waiting_approval", "sandbox request")),
    ("waiting", "worker request", ("waiting_approval", "worker request")),
    ("waiting", "input needed", ("waiting_input", "input needed")),
    ("waiting", "dialog open", ("waiting_input", "dialog open")),
    ("waiting", None, ("unknown", None)),
    ("waiting", "something new", ("unknown", None)),
    ("busy", "permission prompt", ("working", None)),
    ("sleeping", None, ("unknown", None)),
    (None, None, ("unknown", None)),
    (["busy"], None, ("unknown", None)),
])
def test_status_mapping_table(status, waiting, expected):
    assert reg.map_status(status, waiting) == expected


def test_each_registry_status_becomes_the_stored_observation(tmp_path, salt, store):
    rows = [(101, "busy", None), (102, "idle", None), (103, "waiting", "permission prompt"), (104, "waiting", "input needed"),
            (105, "teleporting", None)]
    sessions = {pid: fx.uid(9000 + pid).replace("00000000-0000-0000-0000", "aaaaaaaa-aaaa-4aaa-8aaa") for pid, _, _ in rows}
    for pid, status, waiting in rows:
        a2.write_registry(tmp_path / "claude", pid, sessions[pid], status=status, waiting=waiting)
    ad, _ = adapter(tmp_path, salt, {pid: ps(pid) for pid, _, _ in rows})
    ingest_once(ad, store)
    got = {e["run_id"]: (e["data"]["status"], e["data"].get("waiting_for")) for e in events_of(store, "run.status")}
    want = {schema.make_run_id("claude-code", sessions[pid]): reg.map_status(status, waiting) for pid, status, waiting in rows}
    assert got == want
    assert ad.stats.unknown_status == 1 and ad.sanitizer.other_by_field["status"] == 1
    status_event = next(e for e in events_of(store, "run.status") if e["data"]["status"] == "waiting_approval")
    assert status_event["ts"] == "2026-11-15T12:00:01.000Z"  # ts = statusUpdatedAt


# --- one run id with the transcript adapter --------------------------------------------------------------------------------
def test_the_registry_and_the_transcript_land_on_one_run(tmp_path, salt, store):
    from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
    fx.build_tree(tmp_path / "claude")
    a2.write_registry(tmp_path / "claude", 4242, S1.upper())  # case differs: the id rule lower-cases both
    ingest_once(ClaudeTranscriptAdapter(tmp_path / "claude", salt), store, force_flush=True)
    ad, _ = adapter(tmp_path, salt, {4242: ps(4242)})
    result = ingest_once(ad, store)
    started = [e for e in events_of(store, "run.started") if e["data"].get("session_id") == S1 and e["link"] is None]
    assert len(started) == 1  # one run.started: the registry's copy merged into the transcript's
    assert started[0]["data"]["pid"] == 4242 and started[0]["data"]["session_kind"] == "interactive"  # filled in
    assert result.reassigned == 0  # the same run is not a "reassignment"
    status = events_of(store, "run.status")
    assert {e["run_id"] for e in status} == {started[0]["run_id"]}


def test_a_trailing_newline_or_a_non_uuid_session_id_is_refused(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 11, S1 + "\n")
    a2.write_registry(tmp_path / "claude", 12, "not-a-session")
    (tmp_path / "claude" / "sessions" / "13.json").write_text(json.dumps(a2.registry_doc(13, S2, pid="13")), encoding="utf-8")
    ad, _ = adapter(tmp_path, salt, {11: ps(11), 12: ps(12), 13: ps(13)})
    ingest_once(ad, store)
    assert events_of(store) == [] and ad.stats.invalid_entries == 3


# --- the allowlist ---------------------------------------------------------------------------------------------------------
def test_titles_paths_and_the_pipe_never_reach_the_store_or_the_logs(tmp_path, salt, store, caplog):
    a2.write_registry(tmp_path / "claude", 77, S1, status="waiting", waiting="input needed")
    a2.write_registry(tmp_path / "claude", 78, S2, status="idle", version=a2.TITLE, entrypoint=a2.TITLE, kind=a2.TITLE)
    caplog.set_level(logging.DEBUG)
    ad, _ = adapter(tmp_path, salt, {77: ps(77)})
    ingest_once(ad, store)
    dump = "\n".join(body for (body,) in store._conn.execute("SELECT body FROM events UNION ALL SELECT extra FROM cursors"))
    for marker in a2.ALL_MARKERS + ("canary-host", "notify_idle", "\\\\.\\pipe", "secret-project"):
        assert marker not in dump and marker not in caplog.text
    assert "@" not in dump and "\\" not in dump and "/" not in dump
    assert ad.stats.dropped_fields >= 2 * len(a2.REG_CANARIES) + 2  # + asksForConvertedSkills
    assert ad.sanitizer.other_by_field["agent.version"] == 1 and ad.sanitizer.other_by_field["session_kind"] == 1


def test_only_allowlisted_keys_survive_the_read(tmp_path, salt):
    a2.write_registry(tmp_path / "claude", 5, S1)
    ad, _ = adapter(tmp_path, salt)
    kept = ad._read("5.json", tmp_path / "claude" / "sessions" / "5.json")
    assert set(kept) <= reg.ALLOWED and "name" not in kept and "cwd" not in kept


# --- idempotency and liveness ------------------------------------------------------------------------------------------------
def test_repolling_an_unchanged_file_adds_nothing_and_writes_nothing(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 9, S1)
    ad, _ = adapter(tmp_path, salt, {9: ps(9)})
    first = ingest_once(ad, store)
    assert first.inserted == 2  # run.started + run.status
    for _ in range(3):
        again = ingest_once(ad, store)
        assert again.batches == 0 and again.events == 0  # not even a no-op write
    fresh, _ = adapter(tmp_path, salt, {9: ps(9)})  # a restarted collector re-emits once: the store drops the duplicates
    assert ingest_once(fresh, store).inserted == 0


def test_a_status_change_is_one_new_observation(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 9, S1, status="busy", status_at=a2.T0_MS + 1000)
    ad, _ = adapter(tmp_path, salt, {9: ps(9)})
    ingest_once(ad, store)
    a2.write_registry(tmp_path / "claude", 9, S1, status="waiting", waiting="permission prompt", status_at=a2.T0_MS + 5000)
    assert ingest_once(ad, store).inserted == 1
    assert [e["data"]["status"] for e in events_of(store, "run.status")] == ["working", "waiting_approval"]


def test_forget_emitted_reemits_the_current_state_after_a_wipe(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 9, S1)
    ad, _ = adapter(tmp_path, salt, {9: ps(9)})
    ingest_once(ad, store)
    store.wipe()
    assert ingest_once(ad, store).inserted == 0  # nothing changed in the file...
    ad.forget_emitted()
    assert ingest_once(ad, store).inserted == 2  # ...but after a wipe the live status comes back


def test_a_stale_file_with_a_dead_pid_is_not_running_and_ends_once(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 31, S1, status="busy", updated=a2.T0_MS + 7000, status_at=a2.T0_MS + 6000)
    ad, live = adapter(tmp_path, salt, {})  # nobody alive
    ingest_once(ad, store)
    assert [e["data"]["status"] for e in events_of(store, "run.status")] == ["ended"]  # never "working"
    ended = events_of(store, "run.ended")
    assert len(ended) == 1 and ended[0]["data"] == {"outcome": "unknown", "exit_reason": "process_dead"}
    assert ended[0]["ts"] == "2026-11-15T12:00:07.000Z"  # never seen alive: it ended at its last write
    assert live.calls == [31]
    for _ in range(2):
        assert ingest_once(ad, store).inserted == 0
    fresh, _ = adapter(tmp_path, salt, {})
    assert ingest_once(fresh, store).inserted == 0  # deterministic after a restart too


def test_a_reused_pid_with_another_start_time_is_not_alive(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 31, S1, proc_start=a2.FT0 + 31)
    ad, _ = adapter(tmp_path, salt, {31: str(a2.FT0 + 999)})  # pid 31 runs, but it is another process
    ingest_once(ad, store)
    assert [e["data"]["status"] for e in events_of(store, "run.status")] == ["ended"]


def test_a_process_that_dies_while_watched_ends_now(tmp_path, salt, store):
    clock = Clock()
    a2.write_registry(tmp_path / "claude", 31, S1)
    ad, live = adapter(tmp_path, salt, {31: ps(31)}, clock)
    ingest_once(ad, store)
    live.alive.clear()
    clock.moment = datetime(2026, 11, 15, 13, 0, tzinfo=timezone.utc)
    ingest_once(ad, store)
    ended = events_of(store, "run.ended")
    assert len(ended) == 1 and ended[0]["ts"] == "2026-11-15T13:00:00.000Z"
    status = [e["data"]["status"] for e in events_of(store, "run.status")]
    assert status == ["working", "ended"]


def test_a_vanished_entry_ends_with_entry_removed_and_state_survives_a_restart(tmp_path, salt, store):
    path = a2.write_registry(tmp_path / "claude", 31, S1)
    ad, _ = adapter(tmp_path, salt, {31: ps(31)})
    ingest_once(ad, store)
    path.unlink()
    restarted, _ = adapter(tmp_path, salt, {})  # the collector restarted while the session ended
    ingest_once(restarted, store)
    ended = events_of(store, "run.ended")
    assert len(ended) == 1 and ended[0]["data"]["exit_reason"] == "entry_removed"
    assert ingest_once(restarted, store).inserted == 0


def test_a_resumed_session_in_a_new_process_can_end_again(tmp_path, salt, store):
    clock = Clock()
    path = a2.write_registry(tmp_path / "claude", 31, S1)
    ad, live = adapter(tmp_path, salt, {31: ps(31)}, clock)
    ingest_once(ad, store)
    path.unlink()
    live.alive = {}  # the first process exited
    ingest_once(ad, store)
    a2.write_registry(tmp_path / "claude", 32, S1, status_at=a2.T0_MS + 99_000)  # resumed: new pid, new start time
    live.alive = {32: ps(32)}
    clock.moment = datetime(2026, 11, 15, 13, 0, tzinfo=timezone.utc)
    ingest_once(ad, store)
    rows = projections.current_status(events_of(store), clock.moment)
    assert rows[schema.make_run_id("claude-code", S1)].status == "working"  # reopened, not hidden behind the first end
    assert rows[schema.make_run_id("claude-code", S1)].pid == 32  # the live instance's pid (S9b)
    (tmp_path / "claude" / "sessions" / "32.json").unlink()
    live.alive = {}
    clock.moment = datetime(2026, 11, 15, 14, 0, tzinfo=timezone.utc)
    ingest_once(ad, store)
    assert len(events_of(store, "run.ended")) == 2  # one per process instance
    assert [e["data"]["status"] for e in events_of(store, "run.status")] == ["working", "ended", "working", "working",
                                                                             "ended"]


def test_an_unreadable_file_does_not_end_its_run(tmp_path, salt, store):
    path = a2.write_registry(tmp_path / "claude", 31, S1)
    ad, live = adapter(tmp_path, salt, {31: ps(31)})
    ingest_once(ad, store)
    path.write_text('{"pid": 31, "sessionId": "' + S1, encoding="utf-8")  # half-written
    assert ingest_once(ad, store).inserted == 0 and ad.stats.malformed == 1
    assert events_of(store, "run.ended") == []


def test_two_files_for_one_session_prefer_the_live_one(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 40, S1, status="idle", updated=a2.T0_MS + 90_000)
    a2.write_registry(tmp_path / "claude", 41, S1, status="busy")
    ad, _ = adapter(tmp_path, salt, {41: ps(41)})
    ingest_once(ad, store)
    assert [e["data"]["status"] for e in events_of(store, "run.status")] == ["working"]
    assert ad.stats.duplicate_sessions == 1


# --- robustness ----------------------------------------------------------------------------------------------------------------
def test_files_over_the_size_cap_are_skipped_and_counted(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 50, S1, padding="x" * (reg.MAX_BYTES + 10))
    ad, _ = adapter(tmp_path, salt, {50: ps(50)})
    ingest_once(ad, store)
    assert events_of(store) == [] and ad.stats.skipped_large == 1


def test_malformed_and_non_object_json_are_counted(tmp_path, salt, store, caplog):
    folder = tmp_path / "claude" / "sessions"
    folder.mkdir(parents=True)
    (folder / "1.json").write_text("{not json " + a2.TITLE, encoding="utf-8")
    (folder / "2.json").write_text(json.dumps([a2.TITLE]), encoding="utf-8")
    (folder / "3.json").write_text('{"pid": NaN}', encoding="utf-8")
    ad, _ = adapter(tmp_path, salt)
    ingest_once(ad, store)
    assert ad.stats.malformed == 3 and events_of(store) == [] and a2.TITLE not in caplog.text


def test_a_file_deleted_between_list_and_open_is_counted(tmp_path, salt, store, monkeypatch):
    a2.write_registry(tmp_path / "claude", 60, S1)
    ad, _ = adapter(tmp_path, salt, {60: ps(60)})
    real = ad.discover

    def discover_then_delete():
        found = real()
        for _, path in found:
            os.remove(path)
        return found
    monkeypatch.setattr(ad, "discover", discover_then_delete)
    ingest_once(ad, store)
    assert ad.stats.vanished == 1 and events_of(store) == []


def test_an_exception_inside_a_poll_is_counted_by_type_only(tmp_path, salt, store, monkeypatch, caplog):
    a2.write_registry(tmp_path / "claude", 60, S1)
    ad, _ = adapter(tmp_path, salt, {60: ps(60)})
    monkeypatch.setattr(ad, "_entry", lambda name, rec: (_ for _ in ()).throw(RuntimeError(a2.TITLE)))
    assert ingest_once(ad, store).batches == 0
    assert ad.stats.errors["RuntimeError"] == 1 and a2.TITLE not in caplog.text


def test_links_and_folders_named_like_registry_files_are_ignored(tmp_path, salt, store):
    folder = tmp_path / "claude" / "sessions"
    (folder / "70.json").mkdir(parents=True)
    ad, _ = adapter(tmp_path, salt)
    assert ad.discover() == []


# --- read scope ----------------------------------------------------------------------------------------------------------------
def test_the_key_file_and_everything_else_is_never_opened(tmp_path, salt, store, monkeypatch):
    claude = tmp_path / "claude"
    a2.write_registry(claude, 80, S1)
    (claude / ".credentials.json").write_text("FORBIDDEN", encoding="utf-8")
    (tmp_path / ".claude.json").write_text("FORBIDDEN", encoding="utf-8")
    (claude / "sessions" / "notes.txt").write_text("FORBIDDEN", encoding="utf-8")
    (claude / "sessions" / "sub").mkdir()
    (claude / "sessions" / "sub" / "81.json").write_text("{}", encoding="utf-8")
    opened = []

    def spy(real):
        def wrapper(path, *args, **kwargs):
            opened.append(os.fspath(path) if not isinstance(path, int) else "<fd>")
            return real(path, *args, **kwargs)
        return wrapper
    monkeypatch.setattr(builtins, "open", spy(builtins.open))
    monkeypatch.setattr(io, "open", spy(io.open))
    monkeypatch.setattr(os, "open", spy(os.open))
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: opened.append(str(self)) or io.FileIO(self, *a[:1]))
    monkeypatch.setattr(_fileio, "open_shared_read", spy(_fileio.open_shared_read))
    ad, _ = adapter(tmp_path, salt, {80: ps(80)})
    ingest_once(ad, store)
    agent_reads = [p for p in opened if str(tmp_path) in p]
    assert agent_reads and all(p.endswith(os.path.join("sessions", "80.json")) for p in agent_reads)
    assert not any(p.endswith(".key") or "FORBIDDEN" in p or "credentials" in p for p in opened)


def test_the_scope_check_refuses_everything_but_registry_files():
    assert reg.scope_ok("sessions/123.json")
    for rel in ("sessions/123.deadbeef.key", "sessions/sub/1.json", "projects/x/1.json", "sessions/../.claude.json",
                "sessions/1.json\n", ".credentials.json", "sessions/a b.json"):
        assert not reg.scope_ok(rel)


def test_an_out_of_scope_open_is_refused_and_counted(tmp_path, salt):
    ad, _ = adapter(tmp_path, salt)
    with pytest.raises(PermissionError):
        ad._open("sessions/1.deadbeef.key", tmp_path / "x")
    assert ad.stats.scope_violations == 1
