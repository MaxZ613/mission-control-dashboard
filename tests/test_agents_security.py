"""Security tests for the agents library: planted secrets through every path, log hygiene, read scope, Windows sharing."""

import builtins
import importlib.util
import io
import json
import logging
import os
import re
import sys
from pathlib import Path
import children

import agents_fixtures as fx
import pytest
from helpers import ROOT

from core.agents import schema
from core.agents.adapters import _fileio
from core.agents.adapters import claude_transcript as ct
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

spec = importlib.util.spec_from_file_location("agents_dry_run", ROOT / "tools" / "agents_dry_run.py")
dry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dry)

MARKERS = fx.CANARY_MARKERS


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


def strings(value):
    """Every string inside a JSON-like value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from strings(k)
            yield from strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from strings(v)


def all_columns(store):
    conn = store._conn
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'").fetchall():
        for row in conn.execute(f"SELECT * FROM {table}").fetchall():
            for value in row:
                if isinstance(value, str):
                    yield table, value


# --- planted secrets ----------------------------------------------------------------------------------------------------
@pytest.fixture
def planted(tmp_path, salt, store, caplog):
    root = tmp_path / "claude"
    fx.build_tree(root)  # also holds forbidden neighbours with FORBIDDEN-DO-NOT-READ in them
    fx.canary_tree(root)
    caplog.set_level(logging.DEBUG)
    adapter = ClaudeTranscriptAdapter(root, salt)
    ingest_once(adapter, store, force_flush=True)
    return adapter, store, root


def test_no_canary_reaches_any_table_column(planted):
    adapter, store, _ = planted
    leaks = [(t, m) for t, text in all_columns(store) for m in MARKERS if m in text]
    assert leaks == []
    assert all("FORBIDDEN-DO-NOT-READ" not in text for _, text in all_columns(store))


def test_no_string_column_holds_an_at_sign_or_a_path_separator(planted):
    _, store, _ = planted
    for table, text in all_columns(store):
        assert "@" not in text, table
        assert "/" not in text and "\\" not in text, table
    assert dry.check_store_clean(store._conn) == {"at_sign": 0, "path_separator": 0, "content_fields": 0, "invalid_events": 0}


def test_every_stored_string_value_fits_a_constrained_shape(planted):
    _, store, _ = planted
    allowed = re.compile(r"^[A-Za-z0-9_.:\[\]\- ]{0,160}$")  # no punctuation that could carry a path, an address or a key
    for event in store.iter_events():
        for text in strings({k: v for k, v in event.items() if k != "ts"}):
            assert allowed.match(text), text[:0]  # never echo the value if this fails


def test_free_text_metadata_became_other_and_was_counted(planted):
    adapter, store, _ = planted
    events = [e for e in store.iter_events() if e["type"] == "approval.decided" and "other" in json.dumps(e["data"])]
    assert events, "the planted permission decision must have been stored with other-values"
    data = events[0]["data"]
    assert data["decision"] == "other" and data["source"] == "other" and data["reason_type"] == "other"
    assert data["rule_source"] == "other" and data["scope"] == "other" and data["reason_code"] == "other"
    assert data["denial_kind"] == "other"
    tools = {e["data"]["tool"] for e in store.iter_events() if e["type"] == "tool.started"}
    hashed = {t for t in tools if t.startswith("h:")}
    assert len(hashed) == 4 and tools - hashed <= schema.BUILTIN_TOOLS  # a custom tool name is only ever a hash
    assert not any("CANARY" in t.upper() for t in tools)
    assert adapter.sanitizer.other >= 10


def test_redaction_hits_are_counted_on_the_events_that_carried_secrets(planted):
    adapter, store, _ = planted
    assert adapter.sanitizer.hits > 0
    hit_events = [e for e in store.iter_events() if e["redaction"]["hits"] > 0]
    assert hit_events and all(e["redaction"]["version"] == "1" for e in hit_events)
    assert {e["type"] for e in hit_events} >= {"tool.started", "approval.decided"}


def test_secret_shaped_identifiers_are_reduced_to_hashes_and_still_link(planted, salt):
    _, store, _ = planted
    ev = list(store.iter_events())
    started = next(e for e in ev if e["type"] == "tool.started" and e["data"]["tool_use_id"].startswith("h:"))
    ended = next(e for e in ev if e["type"] == "tool.ended" and e["data"]["tool_use_id"] == started["data"]["tool_use_id"])
    assert ended["data"]["tool_use_id"] == salt.hash("toolu_" + fx.CANARIES["openai"])
    usage = [e for e in ev if e["type"] == "usage" and e["source"]["native_id"].startswith("h:")]
    assert [e["source"]["native_id"] for e in usage] == [salt.hash("msg_" + fx.CANARIES["hex"])]
    assert usage[0]["data"]["model"] == "other"  # the secret-shaped model name is not kept either


def test_hostile_metadata_never_becomes_a_model_a_version_or_an_agent_type(planted):
    _, store, _ = planted
    for event in store.iter_events():
        assert "CANARY" not in json.dumps(event["agent"]).upper()
    started = [e for e in store.iter_events() if e["type"] == "run.started" and e["data"].get("agent_type")]
    assert all(e["data"]["agent_type"] != fx.CANARIES["email"] for e in started)
    kinds = {e["data"].get("agent_type") for e in started}
    assert all(k in schema.BUILTIN_AGENT_TYPES or k.startswith("h:") for k in kinds) and any(k.startswith("h:") for k in kinds)


def test_the_planted_run_has_no_content_fields_anywhere(planted):
    _, store, _ = planted
    for event in store.iter_events():
        assert event["content_level"] == "none"
        for name in schema.c_fields(event["type"]):
            assert name not in event["data"]
        assert not ({"text", "content", "thinking", "message", "prompt", "title", "cwd", "path", "command"} & set(event["data"]))


def test_malformed_records_carrying_canaries_leave_no_trace_in_logs(planted, caplog):
    adapter, _, _ = planted
    assert adapter.stats.malformed_lines >= 3
    text = "\n".join(r.getMessage() for r in caplog.records) + "\n".join(str(r.args) for r in caplog.records)
    assert not [m for m in MARKERS if m in text]
    assert "@" not in text
    assert all(r.exc_info is None for r in caplog.records)  # no tracebacks (they would echo values)
    full = caplog.text
    assert not [m for m in MARKERS if m in full]


def test_log_lines_carry_only_exception_type_names_and_fixed_words(tmp_path, salt, store, caplog, monkeypatch):
    root = tmp_path / "claude"
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, 1, "m1"), fx.user_prompt(2, 2)])

    def explode(self, *a, **k):
        raise ValueError(f"leaky message {fx.CANARIES['openai']} {fx.CANARIES['email']}")

    monkeypatch.setattr(ClaudeTranscriptAdapter, "_user", explode)
    caplog.set_level(logging.DEBUG)
    adapter = ClaudeTranscriptAdapter(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.record_errors == {"ValueError": 1}
    assert "ValueError" in caplog.text and "leaky" not in caplog.text and "CANARY" not in caplog.text.upper()


def test_a_schema_error_never_carries_the_offending_value(salt, store):
    event = dry.schema.build_event("usage", agent_kind="claude-code", native_key="m", ts="2026-11-15T12:00:00.000Z",
                                   observed_ts="2026-11-15T12:00:00.000Z", run_id=schema.make_run_id("claude-code", "s"),
                                   data={"model": "claude-sonnet-5-5", "input": 1, "output": 1, "cache_read": 0, "cache_write": 0,
                                         "cost_basis": "unknown", "billing": "subscription"},
                                   source_kind="claude.transcript", adapter_version="1.0.0")
    event["data"]["model"] = fx.CANARIES["email"]
    with pytest.raises(schema.SchemaError) as caught:
        store.append([event])
    assert not [m for m in MARKERS if m in str(caught.value)]


def test_the_salted_hashes_of_cwd_and_branch_depend_on_the_salt(tmp_path):
    root = tmp_path / "claude"
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, 1, "m1")])
    labels = []
    for key in (b"a" * 20, b"b" * 20):
        salt = Salt.fixed(key)
        with Store(":memory:", salt) as store:
            ingest_once(ClaudeTranscriptAdapter(root, salt), store, force_flush=True)
            started = next(e for e in store.iter_events() if e["type"] == "run.started")
            labels.append((started["data"]["project_label"], started["data"]["branch"]))
    assert labels[0] != labels[1] and all(v.startswith("h:") for pair in labels for v in pair)


def test_the_dry_run_check_flags_a_polluted_store(store):
    store.append([])
    store._conn.execute(
        "INSERT INTO events(event_id, ts, type, run_id, root_run_id, agent_kind, schema_v, body) VALUES "
        "('x', 't', 'note', 'r', 'r', 'claude-code', 1, ?)", (json.dumps({"type": "note", "data": {"text": "hi@x.example C:\\a/b"}}),))
    found = dry.check_store_clean(store._conn)
    assert found["at_sign"] >= 1 and found["path_separator"] >= 1 and found["content_fields"] == 1 and found["invalid_events"] == 1
    store._conn.execute("INSERT INTO events(event_id, ts, type, run_id, root_run_id, agent_kind, schema_v, body) VALUES "
                        "('y', 't', 'bogus', 'r', 'r', 'claude-code', 1, ?)", (json.dumps({"type": "bogus", "data": {}}),))
    assert dry.check_store_clean(store._conn)["content_fields"] == 2  # an unknown event type is itself a violation


# --- read scope -----------------------------------------------------------------------------------------------------------
class Recorder:
    def __init__(self):
        self.opened: list[str] = []
        self.listed: list[str] = []

    def norm(self, path) -> str:
        return os.fspath(path).replace("\\", "/")


@pytest.fixture
def recorder(monkeypatch):
    rec = Recorder()
    real_open, real_io_open, real_os_open, real_scandir = builtins.open, io.open, os.open, os.scandir
    real_path_open, real_shared = Path.open, _fileio.open_shared_read

    def wrap(fn, label):
        def inner(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                rec.opened.append(rec.norm(file))
            return fn(file, *args, **kwargs)
        return inner

    monkeypatch.setattr(builtins, "open", wrap(real_open, "open"))
    monkeypatch.setattr(io, "open", wrap(real_io_open, "io.open"))
    monkeypatch.setattr(os, "open", wrap(real_os_open, "os.open"))
    monkeypatch.setattr(_fileio, "open_shared_read", wrap(real_shared, "shared"))
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: (rec.opened.append(rec.norm(self)), real_path_open(self, *a, **k))[1])

    def scandir(path="."):
        rec.listed.append(rec.norm(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return rec


def test_only_allowlisted_globs_are_opened_from_a_tree_full_of_forbidden_neighbours(tmp_path, salt, store, recorder):
    root = tmp_path / "claude"
    fx.build_tree(root)
    decoy = tmp_path / "decoy-from-record.txt"
    decoy.write_text("DECOY-SHOULD-NEVER-BE-OPENED")
    hostile = [fx.assistant(1, 1, "mH", cwd="\\\\evil-host\\share\\x", transcript_path=str(decoy),
                            toolUseResult={"filePath": str(decoy)}) | {"filePath": str(decoy), "transcript_path": str(decoy)}]
    fx.write_jsonl(fx.main_path(root, fx.SESSION3), hostile)
    recorder.opened.clear()
    recorder.listed.clear()
    adapter = ClaudeTranscriptAdapter(root, salt)
    ingest_once(adapter, store, force_flush=True)
    base = str(root).replace("\\", "/") + "/"
    under = [p for p in recorder.opened if p.startswith(base)]
    assert under, "the adapter must have opened its fixture files"
    for path in under:
        rel = path[len(base):]
        assert ct.scope_kind(rel) is not None, rel
    kinds = {ct.scope_kind(p[len(base):]) for p in under}
    assert kinds == {"main", "sub", "meta"}
    assert not [p for p in recorder.opened if "decoy" in p or "evil-host" in p]  # no path taken from record data is opened
    assert not [p for p in recorder.opened if re.search(r"tool-results|file-history|memory|session-env|shell-snapshots|\.key|\.credentials|/sessions/", p)]
    forbidden_dirs = [d for d in recorder.listed if re.search(r"tool-results|file-history|memory|session-env|shell-snapshots|/sessions", d)]
    assert forbidden_dirs == []
    assert adapter.stats.scope_violations == 0
    assert "DECOY" not in json.dumps([e for e in store.iter_events()]) and "FORBIDDEN" not in json.dumps(list(store.iter_events()))


def test_the_open_guard_refuses_anything_outside_the_scope(tmp_path, salt):
    adapter = ClaudeTranscriptAdapter(tmp_path, salt)
    for rel in ("sessions/1.key", "projects/p/s/tool-results/x.txt", "../../etc/passwd", "projects/p/s.jsonl.key"):
        with pytest.raises(PermissionError):
            adapter._open(rel, tmp_path / "anything")
    assert adapter.stats.scope_violations == 4


def test_discovery_lists_only_the_three_globs_in_sorted_order(tmp_path, salt):
    root = tmp_path / "claude"
    fx.build_tree(root)
    (root / "projects" / fx.PROJECT / fx.SESSION / "subagents" / "agent-zz.prefix.json").write_text("x")
    (root / "projects" / fx.PROJECT / "notes.md").write_text("x")
    (root / "projects" / fx.PROJECT / "x.jsonl.bak").write_text("x")
    (root / "projects" / "not a valid project name!" / "s.jsonl").parent.mkdir(parents=True)
    (root / "projects" / "not a valid project name!" / "s.jsonl").write_text("{}")
    (root / "projects" / "stray.jsonl").write_text("{}")  # a file directly under projects/
    found = ClaudeTranscriptAdapter(root, salt).discover()
    assert [s.rel for s in found] == sorted(s.rel for s in found)
    assert {s.kind for s in found} == {"main", "sub"} and len(found) == 3
    assert all(ct.scope_kind(s.rel) in ("main", "sub") for s in found)
    assert ClaudeTranscriptAdapter(tmp_path / "missing", salt).discover() == []


def test_links_are_refused(tmp_path, salt, store):
    root = tmp_path / "claude"
    outside = tmp_path / "outside"
    outside.mkdir()
    fx.write_jsonl(outside / "secret.jsonl", [fx.assistant(1, 1, "mLINK")])
    proj = root / "projects" / fx.PROJECT
    proj.mkdir(parents=True)
    try:
        os.symlink(outside / "secret.jsonl", proj / f"{fx.SESSION}.jsonl")
        os.symlink(outside, root / "projects" / "linked-project", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")
    adapter = ClaudeTranscriptAdapter(root, salt)
    assert adapter.discover() == []
    ingest_once(adapter, store, force_flush=True)
    assert store.count() == 0
    with pytest.raises(PermissionError):
        _fileio.lstat_file(proj / f"{fx.SESSION}.jsonl")


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions")
def test_junctions_are_refused(tmp_path, salt, store):
    import subprocess

    root = tmp_path / "claude"
    outside = tmp_path / "outside-project"
    fx.write_jsonl(outside / f"{fx.SESSION}.jsonl", [fx.assistant(1, 1, "mJUNCTION")])
    (root / "projects").mkdir(parents=True)
    made = children.run(["cmd", "/c", "mklink", "/J", str(root / "projects" / "junction-project"), str(outside)],
                          capture_output=True, text=True)
    if made.returncode != 0:
        pytest.skip("junctions are not available here")
    adapter = ClaudeTranscriptAdapter(root, salt)
    assert adapter.discover() == []
    ingest_once(adapter, store, force_flush=True)
    assert store.count() == 0
    os.rmdir(root / "projects" / "junction-project")  # removes only the link


# --- Windows sharing --------------------------------------------------------------------------------------------------------
def test_another_process_can_append_rename_and_delete_between_polls(tmp_path, salt, store):
    root = tmp_path / "claude"
    path = fx.write_jsonl(fx.main_path(root), fx.session_records())
    adapter = ClaudeTranscriptAdapter(root, salt)
    ingest_once(adapter, store, force_flush=True)
    fx.append_jsonl(path, [fx.assistant(90, 30, "mAPP")])  # append works: nothing holds the file
    moved = path.with_name("moved.tmp")
    os.replace(path, moved)
    os.replace(moved, path)
    os.remove(path)  # and so does delete
    assert not path.exists()
    ingest_once(adapter, store, force_flush=True)  # the file is gone: not an error
    assert adapter.stats.read_errors == 0


def test_the_shared_handle_lets_another_process_append_rename_and_delete_during_a_read(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_bytes(b"line one\nline two\n")
    handle = _fileio.open_shared_read(path)
    try:
        assert handle.read(5) == b"line "
        with open(path, "ab") as other:  # append during the read
            other.write(b"line three\n")
        renamed = tmp_path / "renamed.jsonl"
        os.rename(path, renamed)  # rename during the read
        os.remove(renamed)  # delete during the read: this fails with a plain open() on Windows
        assert handle.read(8) == b"one\nline"  # the reader still sees its own file
    finally:
        handle.close()
    assert not path.exists() and not renamed.exists()


def test_open_shared_read_reports_missing_and_unreadable_files(tmp_path):
    with pytest.raises(FileNotFoundError):
        _fileio.open_shared_read(tmp_path / "nope.jsonl")
    with pytest.raises(FileNotFoundError):
        _fileio.open_shared_read(tmp_path / "no-dir" / "nope.jsonl")
    with pytest.raises((PermissionError, OSError)):
        _fileio.open_shared_read(tmp_path)  # a directory is not a readable file


def test_lstat_file_accepts_a_regular_file_and_refuses_a_directory(tmp_path):
    (tmp_path / "f").write_text("x")
    assert _fileio.lstat_file(tmp_path / "f").st_size == 1
    with pytest.raises(PermissionError):
        _fileio.lstat_file(tmp_path)
    with pytest.raises(FileNotFoundError):
        _fileio.lstat_file(tmp_path / "missing")


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows share-mode trap")
def test_a_plain_python_open_would_block_delete_on_windows_which_is_why_the_shared_handle_exists(tmp_path):
    path = tmp_path / "t.jsonl"
    path.write_bytes(b"x\n")
    with open(path, "rb"):
        with pytest.raises(PermissionError):
            os.remove(path)
    path.unlink()


def test_is_link_recognises_symlinks_and_reparse_points():
    import stat as st
    import types

    assert _fileio.is_link(types.SimpleNamespace(st_mode=st.S_IFLNK | 0o777))
    assert _fileio.is_link(types.SimpleNamespace(st_mode=st.S_IFREG, st_file_attributes=0x400))
    assert not _fileio.is_link(types.SimpleNamespace(st_mode=st.S_IFREG, st_file_attributes=0x20))
    assert not _fileio.is_link(types.SimpleNamespace(st_mode=st.S_IFREG))


def test_lstat_file_refuses_a_file_that_is_a_link(tmp_path, monkeypatch):
    import stat as st
    import types

    (tmp_path / "f").write_text("x")
    fake = types.SimpleNamespace(st_mode=st.S_IFREG | 0o644, st_file_attributes=0x400)
    with monkeypatch.context() as m:
        m.setattr(_fileio.os, "lstat", lambda path: fake)
        with pytest.raises(PermissionError):
            _fileio.lstat_file(tmp_path / "f")
    assert _fileio.lstat_file(tmp_path / "f").st_size == 1


def test_the_shared_open_never_follows_a_link_and_refuses_what_is_not_a_plain_file(tmp_path, monkeypatch):
    """A8 (security review L3): a file swapped for a link between the caller's lstat and the open is refused by the open
    itself (FILE_FLAG_OPEN_REPARSE_POINT / O_NOFOLLOW) and by an fstat of the opened handle, which no swap can race."""
    import stat as st
    import types

    (tmp_path / "f").write_text("data")
    with _fileio.open_shared_read(tmp_path / "f") as handle:  # a plain file still opens, shared
        assert handle.read() == b"data"
    if sys.platform == "win32":
        flags = []
        real = _fileio._kernel32

        class Spy:
            def __getattr__(self, name):
                return getattr(real, name)

            @staticmethod
            def CreateFileW(*args):
                flags.append(args[5])
                return real.CreateFileW(*args)

        with monkeypatch.context() as m:
            m.setattr(_fileio, "_kernel32", Spy())
            _fileio.open_shared_read(tmp_path / "f").close()
        assert flags and flags[0] & 0x00200000  # the open is of the link itself, never its target
    closed = []
    real_close = _fileio.os.close
    for attributes, mode in ((0x400, st.S_IFREG), (0x20, st.S_IFDIR)):  # a reparse point; not a regular file
        fake = types.SimpleNamespace(st_mode=mode | 0o644, st_file_attributes=attributes)
        with monkeypatch.context() as m:
            m.setattr(_fileio.os, "fstat", lambda fd: fake)
            m.setattr(_fileio.os, "close", lambda fd: closed.append(fd) or real_close(fd))
            with pytest.raises(PermissionError):
                _fileio.open_shared_read(tmp_path / "f")
    assert len(closed) == 2  # the refused handle is closed, never leaked
    (tmp_path / "f").unlink()  # nothing still holds it


def test_word_shaped_free_text_never_survives_as_metadata(planted, salt):
    """R5: plain words pass every character-set check; only closed enums, hashes and "other" keep them out."""
    adapter, store, _ = planted
    words = set(fx.WORDS.values())
    events = list(store.iter_events())
    assert not [w for e in events for text in strings(e) for w in words if w.lower() in text.lower()]
    decisions = [e["data"] for e in events if e["type"] == "approval.decided"]
    word_decision = next(d for d in decisions if d.get("tool_use_id") == "toolu_01Mn7fG1hJ5kL9nP4qR6sT8uV2")
    assert word_decision == {"tool_use_id": "toolu_01Mn7fG1hJ5kL9nP4qR6sT8uV2", "decision": "other", "source": "other",
                             "scope": "other", "reason_type": "other", "rule_source": "other", "reason_code": "other",
                             "denial_kind": "other"}
    usage_models = {e["data"]["model"] for e in events if e["type"] == "usage"}
    assert "other" in usage_models and all(m == "other" or m.startswith("claude") for m in usage_models)
    started = [e for e in events if e["type"] == "run.started" and e["data"].get("agent_type")]
    assert any(e["data"]["agent_type"] == salt.hash(fx.WORDS["kebab"]) for e in started)  # hashed, still groupable
    assert {e["agent"]["entrypoint"] for e in events if e["agent"]["entrypoint"]} <= schema.ENTRYPOINT
    assert adapter.sanitizer.other >= 15


def test_closed_value_sets_cover_the_documented_values_and_nothing_free():
    for allowed in (schema.PERMISSION_SOURCE, schema.REASON_TYPE, schema.GRANT_SCOPE, schema.REASON_CODE, schema.DENIAL_KIND,
                    schema.RULE_SOURCE, schema.ENTRYPOINT, schema.PERMISSION_MODE, schema.STATUS_REASON, schema.DECISION):
        assert "other" in allowed and all(len(v) < 40 for v in allowed)
    assert {"automode-blocked", "permission-rule"} <= schema.DENIAL_KIND and {"allow", "deny"} <= schema.DECISION
    assert {"Bash", "Read", "Agent", "Task"} <= schema.BUILTIN_TOOLS and "general-purpose" in schema.BUILTIN_AGENT_TYPES
    assert not [t for t in schema.BUILTIN_TOOLS if t.startswith("mcp__")]
