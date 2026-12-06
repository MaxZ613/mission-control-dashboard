"""The event store: idempotent append, cursor atomicity, caps, wipe, WAL readers, paths and ACL checks, the salt."""

import json
import os
import sqlite3
import subprocess

import children
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from helpers import ROOT

from core.agents import paths, projections, schema
from core.agents.cursor import Cursor, head_hash
from core.agents.salt import SALT_FILE, Salt
from core.agents.schema import SchemaError, build_event, make_run_id
from core.agents.store import (DEFAULT_MAX_AGE_DAYS, DEFAULT_MAX_BYTES, RunStat, Store, StoreError, StoreReader,
                               select_prunable, summarize_events, to_ts)

NOW = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)


def ts_at(days_ago=0.0, seconds=0.0):
    return to_ts(NOW - timedelta(days=days_ago) + timedelta(seconds=seconds))


def usage_event(run="r1", key="m1", days_ago=0.0, seconds=0.0, i=10, o=5, root=None, parent=None, link=None, model="claude-sonnet-5-5"):
    return build_event(
        "usage", agent_kind="claude-code", native_key=key, ts=ts_at(days_ago, seconds), observed_ts=ts_at(),
        run_id=make_run_id("claude-code", run), root_run_id=make_run_id("claude-code", root or run),
        parent_run_id=make_run_id("claude-code", parent) if parent else None, link=link,
        data={"model": model, "input": i, "output": o, "cache_read": 1, "cache_write": 2, "cost_basis": "unknown",
              "billing": "subscription"}, source_kind="claude.transcript", adapter_version="1.0.0")


def other_event(etype, run="r1", key="k", days_ago=0.0, seconds=0.0, data=None, **kw):
    return build_event(
        etype, agent_kind="claude-code", native_key=key, ts=ts_at(days_ago, seconds), observed_ts=ts_at(),
        run_id=make_run_id("claude-code", run), data=data or {}, source_kind="claude.transcript",
        adapter_version="1.0.0", **kw)


def cursor(cid="h:0123456789abcdef", offset=10, **extra):
    return Cursor(cid, "claude.transcript", "1:2", 100, 5, head_hash(b"abc"), 3, offset, extra)


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


@pytest.fixture
def file_store(tmp_path, salt):
    with Store(tmp_path / "agents" / "events.sqlite3", salt) as s:
        yield s


# --- append -----------------------------------------------------------------------------------------------------------
def test_a_new_store_has_meta_and_wal(file_store, salt):
    assert file_store.meta("db_version") == "1" and file_store.meta("salt_id") == salt.salt_id
    assert len(file_store.meta("store_id")) == 26
    assert file_store._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert file_store._conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2


def test_append_is_idempotent_and_counts_duplicates(store):
    events = [usage_event(key="a"), usage_event(key="b")]
    assert store.append(events).inserted == 2
    again = store.append(events + [usage_event(key="c")])
    assert (again.inserted, again.duplicates) == (1, 2)
    assert store.count() == 3


def test_seq_orders_by_insert_and_is_never_reused_after_deletes(store):
    store.append([usage_event(key="a", days_ago=5), usage_event(key="b")])
    first = [seq for seq, _ in store.events()]
    assert first == [1, 2] and store.max_seq() == 2
    store.wipe()
    store.append([usage_event(key="c")])
    assert store.max_seq() == 3  # AUTOINCREMENT: a stream cursor never points at a different event


def test_events_are_read_back_whole_and_pageable(store):
    store.append([usage_event(key=f"m{i}") for i in range(5)])
    page = store.events(after_seq=2, limit=2)
    assert [seq for seq, _ in page] == [3, 4] and page[0][1]["type"] == "usage"
    assert [e["source"]["native_id"] for e in store.iter_events(batch=2)] == [f"m{i}" for i in range(5)]
    assert store.events(run_id=make_run_id("claude-code", "nope")) == []
    assert len(store.events(run_id=make_run_id("claude-code", "r1"))) == 5


def test_events_cannot_be_updated(store):
    store.append([usage_event()])
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        store._conn.execute("UPDATE events SET type = 'note'")


def test_a_schema_violation_rejects_the_whole_batch(store):
    bad = usage_event(key="bad")
    bad["data"]["surprise"] = 1
    with pytest.raises(SchemaError):
        store.append([usage_event(key="good"), bad], cursor())
    assert store.count() == 0 and store.get_cursor("h:0123456789abcdef") is None


def test_the_store_refuses_content_even_if_a_caller_builds_it_by_hand(store):
    event = usage_event()
    event["data"]["text"] = "SECRET"
    with pytest.raises(SchemaError):
        store.append([event])


def test_events_and_cursor_commit_in_one_transaction(store):
    poisoned = cursor(x=object())  # json cannot serialise this: the cursor write fails AFTER the events were inserted
    with pytest.raises(TypeError):
        store.append([usage_event(key="a")], poisoned)
    assert store.count() == 0 and store.get_cursor(poisoned.cursor_id) is None
    store.append([usage_event(key="a")], cursor(offset=7, started=["k"]))
    got = store.get_cursor("h:0123456789abcdef")
    assert got.offset == 7 and got.extra == {"started": ["k"]} and got.size == 100 and got.head_len == 3


def test_a_cursor_is_updated_in_place_and_persists_across_reopen(tmp_path, salt):
    path = tmp_path / "e.sqlite3"
    with Store(path, salt) as s:
        s.append([], cursor(offset=1))
        s.append([], cursor(offset=99, a=1))
    with Store(path, salt) as s:
        c = s.get_cursor("h:0123456789abcdef")
        assert (c.offset, c.extra, c.file_index, c.mtime_ns, c.source_kind) == (99, {"a": 1}, "1:2", 5, "claude.transcript")
        assert s.get_cursor("h:ffffffffffffffff") is None


def test_reopening_with_a_different_salt_is_refused(tmp_path, salt):
    path = tmp_path / "e.sqlite3"
    Store(path, salt).close()
    with pytest.raises(StoreError, match="salt"):
        Store(path, Salt.fixed(b"another-salt-0123456789ab"))


def test_a_newer_store_version_is_refused(tmp_path, salt):
    path = tmp_path / "e.sqlite3"
    with Store(path, salt) as s:
        s._conn.execute("UPDATE meta SET value = '99' WHERE key = 'db_version'")
    with pytest.raises(StoreError, match="version"):
        Store(path, salt)
    with pytest.raises(StoreError, match="newer"):
        StoreReader.open(path)


def test_a_periodic_checkpoint_runs(tmp_path, salt, monkeypatch):
    calls = []
    with Store(tmp_path / "e.sqlite3", salt, checkpoint_every=2) as s:
        monkeypatch.setattr(s, "checkpoint", lambda mode="PASSIVE": calls.append(mode))
        for i in range(5):
            s.append([usage_event(key=f"k{i}")])
    assert len(calls) == 2


def test_checkpoint_modes_run_on_a_file_store_and_are_a_noop_in_memory(file_store, store):
    file_store.checkpoint()
    file_store.checkpoint("TRUNCATE")
    store.checkpoint()


def test_require_private_checks_before_anything_is_created(tmp_path, salt):
    def broad(_path):
        return [paths.Ace("BUILTIN\\Users", "(R)")]

    with pytest.raises(paths.InsecureStoreDir):
        Store(tmp_path / "agents" / "e.sqlite3", salt, require_private=True, acl_reader=broad)
    assert not (tmp_path / "agents").exists()
    import getpass
    Store(tmp_path / "agents" / "e.sqlite3", salt, require_private=True,
          acl_reader=lambda p: [paths.Ace(getpass.getuser(), "(OI)(CI)(F)")]).close()


# --- caps -------------------------------------------------------------------------------------------------------------
def run(run_id, last_ts, nbytes=100, first_ts=None):
    return RunStat(run_id, first_ts or last_ts, last_ts, 1, nbytes)


def test_select_prunable_age_boundary_and_order():
    runs = [run("new", ts_at(1)), run("old", ts_at(100)), run("edge", ts_at(90)), run("older", ts_at(200))]
    chosen = select_prunable(runs, now=NOW, max_age_days=90, max_bytes=None, total_bytes=400)
    assert chosen == ["older", "old"]  # exactly 90 days old is NOT pruned; oldest first
    assert select_prunable(runs, now=NOW, max_age_days=None, max_bytes=None, total_bytes=400) == []


def test_select_prunable_size_cap_removes_the_oldest_until_it_fits():
    runs = [run("c", ts_at(1), 100), run("a", ts_at(30), 100), run("b", ts_at(20), 100)]
    assert select_prunable(runs, now=NOW, max_age_days=None, max_bytes=250, total_bytes=300) == ["a"]
    assert select_prunable(runs, now=NOW, max_age_days=None, max_bytes=100, total_bytes=300) == ["a", "b"]
    assert select_prunable(runs, now=NOW, max_age_days=None, max_bytes=300, total_bytes=300) == []
    assert select_prunable(runs, now=NOW, max_age_days=None, max_bytes=0, total_bytes=300) == ["a", "b", "c"]


def test_select_prunable_combines_age_and_size_and_counts_what_age_already_frees():
    runs = [run("ancient", ts_at(400), 100), run("mid", ts_at(30), 100), run("fresh", ts_at(1), 100)]
    assert select_prunable(runs, now=NOW, max_age_days=90, max_bytes=250, total_bytes=300) == ["ancient"]
    assert select_prunable(runs, now=NOW, max_age_days=90, max_bytes=150, total_bytes=300) == ["ancient", "mid"]


def test_the_defaults_are_500mb_and_90_days():
    assert DEFAULT_MAX_BYTES == 500 * 1024 * 1024 and DEFAULT_MAX_AGE_DAYS == 90


def seeded(store):
    """Three runs: an old one with a subagent (same root), a middle one, a fresh one. Distinct usage per run."""
    store.append([
        other_event("run.started", "old", "old", days_ago=120, data={"model": "claude-haiku-5-5"}),
        usage_event("old", "o1", days_ago=120, i=100, o=10),
        usage_event("old", "o2", days_ago=119.5, i=200, o=20),
        other_event("tool.started", "old", "t1", days_ago=119.9, data={"tool_use_id": "t1", "tool": "Bash"}),
        other_event("error", "old", "e1", days_ago=119.8, data={"kind": "api", "status": 429}),
        other_event("run.ended", "old", "old", days_ago=119, data={"outcome": "success"}),
        usage_event("old-sub", "s1", days_ago=119.7, i=7, o=1, root="old", parent="old", link="subagent"),
        usage_event("mid", "m1", days_ago=40, i=1000, o=100),
        usage_event("fresh", "f1", days_ago=0, i=5, o=5),
    ])


def test_prune_by_age_removes_whole_runs_and_writes_a_kept_summary(store):
    seeded(store)
    before = projections.usage_by_run(store.iter_events())
    result = store.prune(now=NOW)
    assert (result.runs, result.summaries_written) == (2, 2)  # "old" and its subagent
    events = list(store.iter_events())
    old, sub = make_run_id("claude-code", "old"), make_run_id("claude-code", "old-sub")
    assert {e["run_id"] for e in events} == {make_run_id("claude-code", r) for r in ("mid", "fresh")} | {old, sub}
    for run_id in (old, sub):  # whole runs only: nothing but the summary is left of them
        assert [e["type"] for e in events if e["run_id"] == run_id] == ["run.summary"]
    summary = next(e for e in events if e["run_id"] == old)
    assert summary["source"]["kind"] == "store.prune" and summary["source"]["auth"] == "internal"
    assert summary["ts"] == ts_at(119) and summary["data"]["first_ts"] == ts_at(120)  # the run's own time span, not the prune time
    d = summary["data"]
    assert (d["events"], d["input"], d["output"], d["tool_calls"], d["errors"], d["outcome"]) == (6, 300, 30, 1, 1, "success")
    assert d["model"] == "claude-sonnet-5-5" and d["days"][0][0] == ts_at(120)[:10]
    assert summary["root_run_id"] == old and summary["agent"]["kind"] == "claude-code"
    sub_summary = next(e for e in events if e["run_id"] == sub)["data"]
    assert next(e for e in events if e["run_id"] == sub)["link"] == "subagent"
    assert sub_summary["input"] == 7
    after = projections.usage_by_run(events)
    assert {k: {m: v[m] for m in schema_tokens()} for k, v in after.items()} == \
           {k: {m: v[m] for m in schema_tokens()} for k, v in before.items()}  # totals survive the prune
    assert projections.runs(events)[old].outcome == "success"
    assert store.prune(now=NOW).runs == 0  # nothing left to prune (summaries are never pruned)


def schema_tokens():
    return ("input", "output", "cache_read", "cache_write")


def test_prune_by_size_takes_the_oldest_runs_first_and_keeps_the_newest(store):
    seeded(store)
    total = store.logical_bytes()
    fresh = next(s for s in store.run_stats() if s.run_id == make_run_id("claude-code", "fresh"))
    result = store.prune(max_bytes=fresh.bytes + 400, max_age_days=None, now=NOW)
    assert result.runs >= 2
    remaining = {e["run_id"] for e in store.iter_events() if e["type"] != "run.summary"}
    assert make_run_id("claude-code", "fresh") in remaining
    assert make_run_id("claude-code", "old") not in remaining
    assert store.logical_bytes() < total


def test_a_pruned_run_that_grows_again_gets_a_second_summary_and_totals_still_add_up(store):
    store.append([usage_event("r", "a", days_ago=200, i=10, o=1)])
    store.prune(now=NOW)
    store.append([usage_event("r", "b", days_ago=150, i=5, o=2)])
    store.prune(now=NOW)
    summaries = [e for e in store.iter_events() if e["type"] == "run.summary"]
    assert len(summaries) == 2 and len({e["event_id"] for e in summaries}) == 2
    totals = projections.usage_by_run(store.iter_events())[make_run_id("claude-code", "r")]
    assert (totals["input"], totals["output"]) == (15, 3)


def test_prune_with_no_candidates_changes_nothing(store):
    store.append([usage_event()])
    assert store.prune(now=NOW).runs == 0 and store.count() == 1


def test_a_failing_prune_rolls_back_completely(store, monkeypatch):
    seeded(store)
    count = store.count()
    monkeypatch.setattr(store, "_summary_event", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        store.prune(now=NOW)
    assert store.count() == count


def test_summarize_events_totals_days_outcome_model():
    events = [usage_event(key="a", days_ago=2, i=1, o=2), usage_event(key="b", days_ago=1, i=3, o=4, model="claude-opus-5-5"),
              other_event("error", key="e", data={"kind": "api"}),
              other_event("run.ended", key="r", data={"outcome": "fail"})]
    data = summarize_events(events)
    assert (data["input"], data["output"], data["errors"], data["outcome"], data["model"]) == (4, 6, 1, "fail", "claude-opus-5-5")
    assert [row[0] for row in data["days"]] == sorted(row[0] for row in data["days"]) and len(data["days"]) == 2
    assert data["first_ts"] == min(e["ts"] for e in events)


# --- wipe -------------------------------------------------------------------------------------------------------------
def test_wipe_keeps_the_salt_and_cursors_by_default(tmp_path):
    salt = Salt.load_or_create(tmp_path, token_source=lambda n: b"k" * n)
    with Store(tmp_path / "e.sqlite3", salt) as s:
        s.append([usage_event()], cursor())
        before = (salt.hash("x"), salt.salt_id)
        s.wipe()
        assert s.count() == 0 and s.get_cursor("h:0123456789abcdef") is not None
        assert (salt.hash("x"), salt.salt_id) == before and s.meta("salt_id") == salt.salt_id
        assert (tmp_path / SALT_FILE).exists()
        s.wipe(reset_cursors=True)
        assert s.get_cursor("h:0123456789abcdef") is None


def test_wipe_with_include_salt_replaces_the_salt_and_the_store_stays_usable(tmp_path):
    tokens = iter([b"a" * 32, b"b" * 32])
    salt = Salt.load_or_create(tmp_path, token_source=lambda n: next(tokens))
    path = tmp_path / "e.sqlite3"
    with Store(path, salt) as s:
        old_hash, old_id = salt.hash("x"), salt.salt_id
        s.append([usage_event()])
        s.wipe(include_salt=True)
        assert s.count() == 0 and salt.hash("x") != old_hash and salt.salt_id != old_id
        assert s.meta("salt_id") == salt.salt_id
        s.append([usage_event(key="after")])
    with Store(path, Salt.load_or_create(tmp_path)) as s:  # the new salt is on disk and matches the store
        assert s.count() == 1


# --- readers ----------------------------------------------------------------------------------------------------------
def test_a_reader_gets_none_when_there_is_no_store_yet(tmp_path):
    assert StoreReader.open(tmp_path / "missing.sqlite3") is None
    assert StoreReader.open(tmp_path / "no-such-dir" / "x.sqlite3") is None
    (tmp_path / "empty.sqlite3").write_bytes(b"")
    assert StoreReader.open(tmp_path / "empty.sqlite3") is None


def test_a_reader_on_a_garbage_file_is_an_error_not_a_crash_or_none(tmp_path):
    (tmp_path / "bad.sqlite3").write_bytes(b"this is not a database file at all, just text" * 10)
    with pytest.raises(StoreError, match="not a readable database"):
        StoreReader.open(tmp_path / "bad.sqlite3")


def test_a_reader_of_a_database_without_our_tables_is_treated_as_no_store_yet(tmp_path):
    conn = sqlite3.connect(tmp_path / "other.sqlite3")
    conn.execute("CREATE TABLE unrelated(x)")
    conn.commit()
    conn.close()
    assert StoreReader.open(tmp_path / "other.sqlite3") is None


def test_a_reader_sees_a_live_writers_events_and_cannot_write(tmp_path, salt):
    path = tmp_path / "e.sqlite3"
    with Store(path, salt) as writer:
        writer.append([usage_event(key="a")], cursor(offset=3))
        with StoreReader.open(path) as reader:
            assert reader.count() == 1 and reader.max_seq() == 1 and reader.get_cursor("h:0123456789abcdef").offset == 3
            writer.append([usage_event(key="b")])
            assert reader.count() == 2  # short statements: no snapshot is held between calls
            with pytest.raises(sqlite3.OperationalError):
                reader._conn.execute("DELETE FROM events")
            assert reader.meta("db_version") == "1" and reader.meta("nope") is None
    with StoreReader.open(path) as reader:  # writer closed: the -wal and -shm files are gone, the reader still opens
        assert reader.count() == 2


WRITER = r"""
import sys
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from core.agents.schema import build_event, make_run_id
from datetime import datetime, timezone
path, n = sys.argv[1], int(sys.argv[2])
with Store(path, Salt.fixed(), checkpoint_every=5) as s:
    for i in range(n):
        s.append([build_event("usage", agent_kind="claude-code", native_key=f"m{i}", ts=to_ts(datetime.now(timezone.utc)),
                 observed_ts=to_ts(datetime.now(timezone.utc)), run_id=make_run_id("claude-code", "r"),
                 data={"model": "claude-sonnet-5-5", "input": i, "output": 1, "cache_read": 0, "cache_write": 0,
                       "cost_basis": "unknown", "billing": "subscription"},
                 source_kind="claude.transcript", adapter_version="1.0.0")])
        print(i, flush=True)
"""


def test_two_processes_a_writer_subprocess_appends_while_a_reader_polls(tmp_path):
    path = tmp_path / "shared" / "events.sqlite3"
    total = 60
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = children.spawn([sys.executable, "-c", WRITER, str(path), str(total)], cwd=ROOT, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    seen_seqs, polls, reader = [], 0, None
    try:
        deadline = time.monotonic() + 20
        last = 0
        while time.monotonic() < deadline:
            reader = reader or StoreReader.open(path)  # None until the writer has created the store
            if reader is not None:
                polls += 1
                rows = reader.events(after_seq=last, limit=100)
                seen_seqs += [seq for seq, _ in rows]
                last = rows[-1][0] if rows else last
                if last >= total:
                    break
            time.sleep(0.005)
        out, err = proc.communicate(timeout=15)
    finally:
        if reader is not None:
            reader.close()
        if proc.poll() is None:
            proc.kill()  # this PID only
            proc.wait(timeout=10)
    assert proc.returncode == 0, err[-300:]
    assert seen_seqs == list(range(1, total + 1))  # every event exactly once, in order, never an error mid-write
    assert polls >= 1
    with StoreReader.open(path) as final:
        assert final.count() == total


# --- paths and ACLs ---------------------------------------------------------------------------------------------------
def test_default_path_is_under_local_app_data_and_needs_the_variable():
    assert paths.default_path({"LOCALAPPDATA": "C:\\Users\\someone\\AppData\\Local"}) == \
        Path("C:\\Users\\someone\\AppData\\Local") / "MissionControl" / "agents" / "events.sqlite3"
    with pytest.raises(paths.StorePathError):
        paths.default_path({})


ICACLS = """C:\\Users\\someone\\AppData\\Local\\MissionControl\\agents NT AUTHORITY\\SYSTEM:(OI)(CI)(F)
                                                          BUILTIN\\Administrators:(OI)(CI)(F)
                                                          DESKTOP\\someone:(OI)(CI)(F)
                                                          BUILTIN\\Users:(OI)(CI)(RX)

Successfully processed 1 files; Failed processing 0 files
"""


def test_parse_icacls_reads_each_principal_and_skips_the_footer():
    aces = paths.parse_icacls(ICACLS, "C:\\Users\\someone\\AppData\\Local\\MissionControl\\agents")
    assert [a.principal for a in aces] == ["NT AUTHORITY\\SYSTEM", "BUILTIN\\Administrators", "DESKTOP\\someone", "BUILTIN\\Users"]
    assert aces[0].rights == "(OI)(CI)(F)"


def ace_reader(*pairs):
    return lambda _p: [paths.Ace(who, rights) for who, rights in pairs]


PRIVATE = (("NT AUTHORITY\\SYSTEM", "(OI)(CI)(F)"), ("BUILTIN\\Administrators", "(OI)(CI)(F)"), ("DESKTOP\\someone", "(OI)(CI)(F)"),
           ("CREATOR OWNER", "(OI)(CI)(IO)(F)"))


def test_check_private_accepts_user_system_and_administrators():
    paths.check_private(Path("x"), acl_reader=ace_reader(*PRIVATE), user="someone", domain="DESKTOP")
    paths.check_private(Path("x"), acl_reader=ace_reader(("someone", "(F)"), ("S-1-5-18", "(F)")), user="someone", domain=None)


@pytest.mark.parametrize("who", ["BUILTIN\\Users", "Everyone", "NT AUTHORITY\\Authenticated Users", "DESKTOP\\CodexSandboxUsers",
                                 "DESKTOP\\otheruser", "S-1-5-21-1-2-3-1001"])
def test_check_private_refuses_any_other_principal(who):
    with pytest.raises(paths.InsecureStoreDir):
        paths.check_private(Path("x"), acl_reader=ace_reader(*PRIVATE, (who, "(RX)")), user="someone", domain="DESKTOP")


def test_check_private_ignores_deny_entries_and_checks_a_store_files_folder():
    seen = []

    def reader(p):
        seen.append(p)
        return [paths.Ace("Everyone", "(DENY)(R)"), paths.Ace("D\\someone", "(F)")]

    paths.check_private(Path("a") / "agents" / "events.sqlite3", acl_reader=reader, user="someone", domain="D")
    assert seen == [Path("a") / "agents"]


def test_check_private_fails_closed_without_entries_or_without_the_users_own_entry():
    with pytest.raises(paths.InsecureStoreDir, match="no access entries"):
        paths.check_private(Path("x"), acl_reader=lambda p: [], user="someone", domain="D")
    only_system = ace_reader(("NT AUTHORITY\\SYSTEM", "(F)"), ("BUILTIN\\Administrators", "(F)"))
    with pytest.raises(paths.InsecureStoreDir, match="no access entry for the user"):
        paths.check_private(Path("x"), acl_reader=only_system, user="someone", domain="D")
    only_deny = ace_reader(("D\\someone", "(DENY)(R)"), ("NT AUTHORITY\\SYSTEM", "(F)"))
    with pytest.raises(paths.InsecureStoreDir, match="no access entry for the user"):
        paths.check_private(Path("x"), acl_reader=only_deny, user="someone", domain="D")
    paths.check_private(Path("x"), acl_reader=ace_reader(("someone", "(F)")), user="someone", domain=None)


def test_read_acl_uses_icacls_read_only_and_maps_failures():
    calls = []

    def ok(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=ICACLS.replace("C:\\Users\\someone\\AppData\\Local\\MissionControl\\agents", "P"), stderr="")

    assert paths.read_acl(Path("P"), run=ok)[0].principal == "NT AUTHORITY\\SYSTEM"
    assert calls == [["icacls", "P"]]  # only reads: no /grant, /deny, /inheritance
    with pytest.raises(paths.StorePathError):
        paths.read_acl(Path("P"), run=lambda c, **kw: subprocess.CompletedProcess(c, 5, "", ""))
    with pytest.raises(paths.StorePathError):
        paths.read_acl(Path("P"), run=lambda c, **kw: (_ for _ in ()).throw(FileNotFoundError("icacls")))


def test_harden_dir_builds_the_user_only_command_without_running_it_for_real():
    calls = []
    paths.harden_dir(Path("P"), run=lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""), user="someone")
    assert calls == [["icacls", "P", "/inheritance:r", "/grant:r", "someone:(OI)(CI)F", "/grant:r", "SYSTEM:(OI)(CI)F"]]
    with pytest.raises(paths.StorePathError):
        paths.harden_dir(Path("P"), run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", ""), user="someone")


# --- salt -------------------------------------------------------------------------------------------------------------
def test_salt_hashes_are_prefixed_deterministic_and_per_install():
    a, b = Salt.fixed(b"a" * 20), Salt.fixed(b"b" * 20)
    assert a.hash("C:\\x") == a.hash("C:\\x") and a.hash("C:\\x") != b.hash("C:\\x") and a.hash("p") != a.hash("q")
    assert a.hash("x").startswith("h:") and len(a.hash("x")) == 18 and schema.HASH_RX.match(a.hash("x"))
    assert a.hash("\ud800") and a.salt_id != b.salt_id and len(a.salt_id) == 12
    with pytest.raises(ValueError):
        Salt(b"short")


def test_salt_file_is_created_once_exclusively_and_reloaded(tmp_path):
    first = Salt.load_or_create(tmp_path / "d", token_source=lambda n: b"x" * n)
    again = Salt.load_or_create(tmp_path / "d", token_source=lambda n: b"y" * n)  # must NOT regenerate
    assert first.hash("v") == again.hash("v") and (tmp_path / "d" / SALT_FILE).read_text().split() == [(b"x" * 32).hex()] * 2  # the salt, then the cursor key
    if os.name == "posix":
        assert (tmp_path / "d" / SALT_FILE).stat().st_mode & 0o077 == 0


def test_salt_creation_survives_a_race_with_another_creator(tmp_path, monkeypatch):
    real_read = Path.read_text
    state = {"n": 0}

    def racing(self, *a, **kw):
        state["n"] += 1
        if state["n"] == 1:
            raise FileNotFoundError  # first read: not there yet
        return real_read(self, *a, **kw)

    (tmp_path / SALT_FILE).write_text((b"z" * 32).hex())  # the other creator won the race
    monkeypatch.setattr(Path, "read_text", racing)
    assert Salt.load_or_create(tmp_path).hash("v") == Salt(b"z" * 32).hash("v")


def test_salt_rotate_without_a_file_changes_the_in_memory_key():
    s = Salt.fixed()
    before = s.hash("x")
    s.rotate(token_source=lambda n: b"q" * n)
    assert s.hash("x") != before
