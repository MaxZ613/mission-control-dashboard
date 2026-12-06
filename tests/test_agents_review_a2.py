"""Stage 3 A2: tests added for the fresh code review's findings (R1, R4-R8). See docs/briefs/s3-a2-report.md."""

import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import children

import agents_a2_fixtures as a2
import agents_fixtures as fx
import pytest

from core.agents import channel, projections, schema, winsec
from core.agents.adapters import claude_desktop_index as di
from core.agents.adapters import claude_registry as reg
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, to_ts

NOW = datetime(2026, 11, 15, 12, 30, tzinfo=timezone.utc)
HEXY = "abcdef01-abcd-4bcd-8bcd-abcdef012345"  # a session id with letters: case matters for the join


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


def status_events(store):
    return [(e["run_id"], e["data"]["status"]) for e in store.iter_events() if e["type"] == "run.status"]


# --- R1: a session replaced inside the same <pid>.json --------------------------------------------------------------------
def test_a_new_session_in_the_same_file_ends_the_old_run(tmp_path, salt, store):
    claude = tmp_path / "claude"
    a2.write_registry(claude, 4242, fx.SESSION, status="idle")
    live = a2.FakeLiveness({4242: str(a2.FT0 + 4242)})
    ad = reg.ClaudeRegistryAdapter(claude, salt, clock=lambda: NOW, liveness=live)
    ingest_once(ad, store)
    a2.write_registry(claude, 4242, fx.SESSION2, status="busy", status_at=a2.T0_MS + 9000)  # /clear: same pid, new session
    ingest_once(ad, store)
    old, new = schema.make_run_id("claude-code", fx.SESSION), schema.make_run_id("claude-code", fx.SESSION2)
    ended = [e for e in store.iter_events() if e["type"] == "run.ended"]
    assert [(e["run_id"], e["data"]["exit_reason"]) for e in ended] == [(old, "session_replaced")]
    rows = projections.current_status(list(store.iter_events()), NOW)
    assert rows[old].status == "ended" and rows[new].status == "working"
    live.alive.clear()  # the process dies: the NEW run ends too, nothing stays live
    ingest_once(ad, store)
    rows = projections.current_status(list(store.iter_events()), NOW)
    assert rows[old].status == rows[new].status == "ended"
    assert projections.live_board(rows) == []


def test_an_unreadable_file_whose_process_died_ends_its_run(tmp_path, salt, store):
    claude = tmp_path / "claude"
    path = a2.write_registry(claude, 4242, fx.SESSION)
    live = a2.FakeLiveness({4242: str(a2.FT0 + 4242)})
    ad = reg.ClaudeRegistryAdapter(claude, salt, clock=lambda: NOW, liveness=live)
    ingest_once(ad, store)
    path.write_text("{half", encoding="utf-8")
    ingest_once(ad, store)
    assert not [e for e in store.iter_events() if e["type"] == "run.ended"]  # unreadable, process alive: keep
    live.alive.clear()
    ingest_once(ad, store)
    ended = [e for e in store.iter_events() if e["type"] == "run.ended"]
    assert [e["data"]["exit_reason"] for e in ended] == ["process_dead"]


# --- R5: the join is case-insensitive like the transcript adapter's ------------------------------------------------------------
def test_an_upper_case_session_id_joins_the_lower_case_transcript_run(tmp_path, salt, store):
    claude = tmp_path / "claude"
    a2.write_registry(claude, 77, HEXY.upper())
    ad = reg.ClaudeRegistryAdapter(claude, salt, clock=lambda: NOW, liveness=a2.FakeLiveness({77: str(a2.FT0 + 77)}))
    ingest_once(ad, store)
    assert {r for r, _ in status_events(store)} == {schema.make_run_id("claude-code", HEXY)}
    a2.write_desktop(tmp_path / "cdata", 1, HEXY.upper())
    ingest_once(di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW), store)
    infos = [e for e in store.iter_events() if e["type"] == "run.info"]
    assert infos[0]["run_id"] == schema.make_run_id("claude-code", HEXY)


# --- R5: allowlist, read scope and secret survivors ---------------------------------------------------------------------------
def test_only_allowlisted_desktop_keys_reach_the_parser(tmp_path, salt, monkeypatch):
    a2.write_desktop(tmp_path / "cdata", 1, fx.SESSION)
    ad = di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW)
    seen = []
    real = ad._parse
    monkeypatch.setattr(ad, "_parse", lambda rel, rec, *a: seen.append(set(rec)) or real(rel, rec, *a))
    list(ad.poll())
    assert seen and seen[0] <= di.ALLOWED and "title" not in seen[0] and "remoteMcpServersConfig" not in seen[0]


def test_discovery_lists_only_session_files_within_the_depth_bound(tmp_path, salt):
    data = tmp_path / "cdata"
    a2.plant_sign_in_files(data)
    a2.write_desktop(data, 1, fx.SESSION)
    deep = data / "claude_profile1" / "claude-code-sessions" / "a" / "b" / "c" / "d" / "e"
    deep.mkdir(parents=True)
    (deep / f"{a2.desktop_id(5)}.json").write_text("{}", encoding="utf-8")
    ad = di.ClaudeDesktopIndexAdapter(data, salt, clock=lambda: NOW)
    found = [rel for rel, _ in ad.discover()]
    assert found == [f"claude_profile1/claude-code-sessions/acct-0001/org-0001/{a2.desktop_id(1)}.json"]
    list(ad.poll())
    assert ad.stats.scope_violations == 0  # nothing out of scope was even attempted


def test_a_secret_created_by_another_starter_in_between_is_never_overwritten(tmp_path):
    path = tmp_path / "app-secret"

    def harden_then_race(tmp):  # another collector finishes creating its secret while ours is being hardened
        path.write_bytes(b"ab" * 32 + b"\n")
    key = channel.ensure_secret(tmp_path, token_source=lambda n: b"\x01" * n, harden_file=harden_then_race,
                                check=lambda p: None)
    assert key == bytes.fromhex("ab" * 32) and path.read_bytes() == b"ab" * 32 + b"\n"
    assert not (tmp_path / "app-secret.tmp").exists()


# --- R7: why a run was not alive is counted by reason ---------------------------------------------------------------------------
def test_not_alive_reasons_are_counted_so_procstart_drift_shows():
    assert winsec.liveness(10, "1000", reader=lambda p: (1000, True)) == "alive"
    assert winsec.liveness(10, "1000", reader=lambda p: None) == "gone"
    assert winsec.liveness(10, "1000", reader=lambda p: (1000, False)) == "exited"
    assert winsec.liveness(10, "1000", reader=lambda p: (999, True)) == "start_mismatch"
    assert winsec.liveness(10, "12:00", reader=lambda p: (1000, True)) == "bad_proc_start"
    assert winsec.liveness(-1, "1000", reader=lambda p: (1000, True)) == "bad_pid"


def test_the_registry_counts_reasons_in_its_drift(tmp_path, salt, store):
    claude = tmp_path / "claude"
    a2.write_registry(claude, 1, fx.SESSION)
    a2.write_registry(claude, 2, fx.SESSION2, procStart=None)
    a2.write_registry(claude, 3, fx.SESSION3)
    reasons = {1: "start_mismatch", 3: "gone"}
    ad = reg.ClaudeRegistryAdapter(claude, salt, clock=lambda: NOW, liveness=lambda pid, ps: reasons[pid])
    ingest_once(ad, store)
    counts = ad.stats.as_counts(ad.sanitizer)
    assert counts["not_alive_by.start_mismatch"] == 1 and counts["not_alive_by.gone"] == 1
    assert counts["not_alive_by.no_proc_start"] == 1 and counts["not_alive"] == 3


def test_a_junction_as_the_sessions_folder_is_not_followed(tmp_path, salt):
    target = tmp_path / "elsewhere"
    a2.write_registry(target / "x", 1, fx.SESSION)
    (tmp_path / "claude").mkdir()
    made = children.run(["cmd", "/c", "mklink", "/J", str(tmp_path / "claude" / "sessions"), str(target / "x" / "sessions")],
                          capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("junctions are not available here")
    ad = reg.ClaudeRegistryAdapter(tmp_path / "claude", salt, liveness=lambda p, s: True)
    assert ad.discover() == [] and ad.stats.scope_violations == 1


# --- R4: the relevant-only snapshot ---------------------------------------------------------------------------------------------
def _st(run, sec, value, base=datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc)):
    ts = to_ts(base + timedelta(seconds=sec))
    return schema.build_event("run.status", agent_kind="claude-code", native_key=f"{run}:{ts}:{value}", ts=ts,
                              observed_ts=ts, run_id=run, data={"status": value}, source_kind="claude.registry",
                              adapter_version="1.0.0")


def test_the_relevant_snapshot_equals_the_full_one_for_every_run_it_returns():
    events = []
    runs = [schema.make_run_id("claude-code", fx.uid(1000 + i)) for i in range(300)]
    for i, run in enumerate(runs):
        events.append(_st(run, i, "working"))
        if i % 3:
            events.append(_st(run, i + 1, "ended"))
    sub = schema.make_run_id("claude-code", fx.uid(1000), "agent1")
    events.append(schema.build_event("usage", agent_kind="claude-code", native_key="m1", ts=to_ts(NOW), observed_ts=to_ts(NOW),
                                     run_id=sub, data={"model": "claude-sonnet-5-5", "input": 1, "output": 1,
                                                       "cache_read": 0, "cache_write": 0, "cost_basis": "unknown",
                                                       "billing": "subscription"}, source_kind="claude.transcript",
                                     adapter_version="1.0.0", parent_run_id=runs[2], root_run_id=runs[2], link="subagent"))
    tracker = projections.StatusTracker().feed(events)
    full = tracker.snapshot(NOW)
    part = tracker.snapshot(NOW, relevant_only=True)
    assert set(part) < set(full) and runs[2] in part  # the ended parent of a live subagent is kept for its family
    for run_id, row in part.items():
        assert row == full[run_id]
    assert projections.live_board(part) == projections.live_board(full)
    assert projections.needs_attention(part, NOW) == projections.needs_attention(full, NOW)


@pytest.mark.timing_budget  # 5.3 E4 fix 1: load-sensitive; mutation_check leaves it out
@pytest.mark.machine_dependent("a speed or load bound set for this PC; the spare PC is slower or busier")
def test_a_long_history_snapshot_stays_cheap():
    events = [_st(schema.make_run_id("claude-code", fx.uid(5000 + i)), i % 50, "ended") for i in range(20_000)]
    events.append(_st(schema.make_run_id("claude-code", fx.uid(1)), 1, "working"))
    tracker = projections.StatusTracker().feed(events)
    started = time.perf_counter()
    rows = tracker.snapshot(NOW, relevant_only=True)
    elapsed = time.perf_counter() - started
    assert len(rows) == 1 and elapsed < 0.1, elapsed


def test_feeding_twice_keeps_bounded_observations():
    run = schema.make_run_id("claude-code", fx.SESSION)
    events = [_st(run, i, "working" if i % 2 else "idle") for i in range(200)]
    tracker = projections.StatusTracker().feed(events).feed(events)
    assert len(tracker._runs[run].obs) == projections.MAX_OBSERVATIONS
    assert tracker.snapshot(NOW)[run] == projections.current_status(events, NOW)[run]


# --- mutants that survived the first a2 run ------------------------------------------------------------------------------------
def test_a_full_cache_purge_after_a_clock_jump_keeps_nonces_for_the_monotonic_floor():
    """A wall clock jump forward makes every entry look expired; a full cache then purges. The monotonic floor (2 x window
    + margin) must keep the nonce, or a replay after the clock is set back is accepted."""
    wall, mono = [1_800_000_000_000], [0.0]
    cache = channel.NonceCache(cap=2, wall=lambda: wall[0], mono=lambda: mono[0])
    header = channel.sign_request(b"k" * 32, "GET", "/health", now_ms=wall[0])
    start = wall[0]
    assert channel.verify_request(b"k" * 32, header, "GET", "/health", b"", cache, now_ms=wall[0])
    cache.add("filler", wall[0])
    wall[0] += 3_600_000  # forward an hour
    mono[0] += 40  # 40 s really passed: past one window, inside two
    cache.add("x", wall[0])  # the cache is full: it purges what looks expired
    wall[0] = start + 10_000  # set back, inside the request's window
    assert not channel.verify_request(b"k" * 32, header, "GET", "/health", b"", cache, now_ms=wall[0])


def test_a_wipe_through_the_collector_brings_live_status_back(tmp_path, salt):
    from core.agents import collector
    claude = tmp_path / "claude"
    a2.write_registry(claude, 4242, fx.SESSION, status="busy")
    with Store(tmp_path / "s" / "e.sqlite3", salt) as store:
        registry = reg.ClaudeRegistryAdapter(claude, salt, clock=lambda: NOW,
                                             liveness=a2.FakeLiveness({4242: str(a2.FT0 + 4242)}))
        c = collector.Collector(store, {"claude.registry": registry})
        c.run_once()
        assert status_events(store)
        future = c.submit("wipe")
        c.run_once()  # runs the queued wipe, then the next registry poll
        assert future.result(timeout=1)[0] == 200
        c.run_once()
        assert status_events(store) == [(schema.make_run_id("claude-code", fx.SESSION), "working")]
        assert c.health()["live"]["working"] == 1
