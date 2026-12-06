"""Stage 3 A2: Windows security helpers (SID-based ACLs, liveness) and the step-0 drift fixes."""

import importlib.util
import os
import sys
from pathlib import Path
import children

import agents_fixtures as fx
import pytest
from helpers import ROOT

from core.agents import paths, schema, winsec
from core.agents.adapters import claude_transcript as ct
from core.agents.salt import Salt
from core.agents.sanitize import Sanitizer

USER = "S-1-5-21-1111111111-2222222222-3333333333-1001"
OTHER_USER = "S-1-5-21-1111111111-2222222222-3333333333-1002"
win = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")


def ace(sid, ace_type=0x0):
    return winsec.AceInfo(ace_type, sid)


PRIVATE = winsec.SecurityInfo(USER, True, (ace(USER), ace(winsec.SYSTEM_SID), ace(winsec.ADMINS_SID)))


def reader(info):
    return lambda path: info


# --- the decision, with fake readers -----------------------------------------------------------------------------------------
def test_user_system_and_administrators_by_sid_pass():
    winsec.check_private(Path("x"), reader=reader(PRIVATE), user_sid=USER)
    winsec.check_private(Path("x"), reader=reader(winsec.SecurityInfo(winsec.ADMINS_SID, True, (ace(USER),))),
                         user_sid=USER)  # an elevated creator: owned by Administrators


@pytest.mark.parametrize("info, reason", [
    (winsec.SecurityInfo(USER, False, ()), "no access list"),  # a NULL DACL: everyone
    (winsec.SecurityInfo(USER, True, ()), "no access entries"),
    (winsec.SecurityInfo(USER, True, PRIVATE.aces + (ace("S-1-1-0"),)), "another principal"),  # Everyone
    (winsec.SecurityInfo(USER, True, PRIVATE.aces + (ace("S-1-5-11"),)), "another principal"),  # Authenticated Users
    (winsec.SecurityInfo(USER, True, PRIVATE.aces + (ace(OTHER_USER, 0x5),)), "another principal"),  # an object ACE
    (winsec.SecurityInfo(USER, True, PRIVATE.aces + (ace(OTHER_USER, 0x9),)), "another principal"),  # a callback ACE
    (winsec.SecurityInfo(USER, True, PRIVATE.aces + (winsec.AceInfo(0x11, "S-1-16-8192"),)), "understood"),
    (winsec.SecurityInfo(USER, True, PRIVATE.aces + (winsec.AceInfo(0x0, None),)), "understood"),
    (winsec.SecurityInfo(USER, True, (ace(winsec.SYSTEM_SID), ace(winsec.ADMINS_SID))), "no access entry for the user"),
    (winsec.SecurityInfo(OTHER_USER, True, PRIVATE.aces), "owned by another"),
    (winsec.SecurityInfo(None, True, PRIVATE.aces), "owned by another"),
])
def test_anything_broader_or_unclear_fails_closed(info, reason):
    with pytest.raises(winsec.NotPrivate, match=reason):
        winsec.check_private(Path("x"), reader=reader(info), user_sid=USER)


def test_deny_entries_only_remove_access_and_are_ignored():
    info = winsec.SecurityInfo(USER, True, PRIVATE.aces + (ace("S-1-1-0", 0x1), ace(OTHER_USER, 0x6)))
    winsec.check_private(Path("x"), reader=reader(info), user_sid=USER)


def test_a_reader_error_refuses_without_the_path():
    def broken(path):
        raise winsec.SecurityError("cannot read the access list")
    with pytest.raises(winsec.NotPrivate) as caught:
        winsec.check_private(Path("C:/secret-place"), reader=broken, user_sid=USER)
    assert "secret-place" not in str(caught.value)


def test_harden_builds_a_protected_sid_only_dacl_without_touching_the_os():
    calls = []
    winsec.harden_dir(Path("d"), writer=lambda p, sid, sddl: calls.append((p, sid, sddl)), user_sid=USER)
    winsec.harden_file(Path("f"), writer=lambda p, sid, sddl: calls.append((p, sid, sddl)), user_sid=USER)
    assert calls[0][2] == f"D:P(A;OICI;FA;;;{USER})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"
    assert calls[1][2] == f"D:P(A;;FA;;;{USER})(A;;FA;;;SY)(A;;FA;;;BA)"
    assert "Administrators" not in calls[0][2]  # by SID alias, never by a (localised) group name


@win
def test_real_harden_then_check_in_temp_and_children_inherit(tmp_path):
    folder = tmp_path / "private"
    folder.mkdir()
    with pytest.raises(winsec.NotPrivate):  # a temp folder inherits a broader ACL
        winsec.check_private(folder)
    winsec.harden_dir(folder)
    winsec.check_private(folder)
    info = winsec.read_security(folder)
    assert info.owner == winsec.current_user_sid()
    assert {a.sid for a in info.aces} == {winsec.current_user_sid(), winsec.SYSTEM_SID, winsec.ADMINS_SID}
    child = folder / "child.txt"
    child.write_text("x", encoding="utf-8")
    winsec.check_private(child)
    loose = tmp_path / "loose.txt"
    loose.write_text("x", encoding="utf-8")
    winsec.harden_file(loose)
    winsec.check_private(loose)


@win
def test_paths_check_private_delegates_to_the_sid_check(tmp_path):
    folder = tmp_path / "agents"
    folder.mkdir()
    with pytest.raises(paths.InsecureStoreDir):
        paths.check_private(folder / "events.sqlite3")
    paths.harden_dir(folder)
    paths.check_private(folder / "events.sqlite3")


# --- liveness ----------------------------------------------------------------------------------------------------------------
def fake_state(table):
    return lambda pid: table.get(pid)


@pytest.mark.parametrize("pid, proc_start, table, alive", [
    (10, "1000", {10: (1000, True)}, True),
    (10, 1000, {10: (1000, True)}, True),               # an int procStart is accepted
    (10, "1000", {}, False),                            # gone (or access denied: the reader returns None)
    (10, "1000", {10: (1001, True)}, False),            # the pid was reused: another start time
    (10, "1000", {10: (1000, False)}, False),           # exited, but someone still holds a handle
    (10, "1000\n", {10: (1000, True)}, False),          # a malformed procStart
    (10, "-1000", {10: (1000, True)}, False),
    (10, None, {10: (1000, True)}, False),
    (10, "12.5", {10: (12, True)}, False),
    (0, "1000", {0: (1000, True)}, False),
    (True, "1000", {1: (1000, True)}, False),           # a bool is not a pid
    (2 ** 32, "1000", {2 ** 32: (1000, True)}, False),
    ("10", "1000", {10: (1000, True)}, False),
])
def test_is_alive_needs_the_exact_start_time_of_a_running_process(pid, proc_start, table, alive):
    assert winsec.is_alive(pid, proc_start, reader=fake_state(table)) is alive


@win
def test_the_real_reader_matches_this_process_and_not_a_missing_one():
    created, running = winsec.process_state(os.getpid())
    assert running and winsec.is_alive(os.getpid(), str(created))
    assert not winsec.is_alive(os.getpid(), str(created + 1))
    assert winsec.process_state(4_000_000_000) is None


@win
def test_an_exited_child_whose_handle_is_held_is_not_alive():
    import subprocess
    child = children.spawn([sys.executable, "-c", "pass"])
    try:
        created, _ = winsec.process_state(child.pid)
        child.wait(timeout=30)  # Popen still holds the process handle: the process object exists
        state = winsec.process_state(child.pid)
        assert state is None or state[1] is False
        assert not winsec.is_alive(child.pid, str(created))
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)


# --- step 0: drift -----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("field, value, allowed", [
    ("decision", "accept", schema.DECISION), ("decision", "reject", schema.DECISION),
    ("decision", "allow", schema.DECISION), ("decision", "deny", schema.DECISION),
    ("source", "config", schema.PERMISSION_SOURCE), ("source", "user_temporary", schema.PERMISSION_SOURCE),
    ("reason_type", "classifier", schema.REASON_TYPE), ("reason_type", "mode", schema.REASON_TYPE),
    ("reason_type", "rule", schema.REASON_TYPE), ("reason_type", "safetyCheck", schema.REASON_TYPE),
    ("reason_type", "other", schema.REASON_TYPE),
    ("reason_code", "unknown", schema.REASON_CODE), ("reason_code", "safetyCheck", schema.REASON_CODE),
])
def test_the_real_enum_values_are_accepted_and_not_counted_as_drift(field, value, allowed):
    san = Sanitizer(Salt.fixed())
    assert san.enum(value, allowed, field) == value
    assert san.other == 0 and not san.other_by_field


def test_unknown_values_are_still_other_and_counted_per_field():
    san = Sanitizer(Salt.fixed())
    assert san.enum("approve-ish", schema.DECISION, "decision") == "other"
    assert san.enum("x", schema.REASON_CODE, "reason_code") == "other"
    assert san.text("C:\\canary", schema.MODEL_RX, "model") == "other"
    assert san.name_or_hash("CustomTool", schema.BUILTIN_TOOLS, "tool").startswith("h:")
    assert san.enum("y", schema.REASON_CODE) == "other"
    assert dict(san.other_by_field) == {"decision": 1, "reason_code": 1, "model": 1, "tool": 1, "unlabelled": 1}
    assert san.other == 5


def test_the_transcript_adapter_counts_other_per_schema_field_and_names_unknown_types_safely(tmp_path):
    root = tmp_path / "claude"
    records = fx.session_records()
    records.append(fx.tool_result(900, 50, "toolu_01Ld6eF0gH4iK8mN3oQ5rS9tU1", decision={
        "decision": "accept", "source": "user_temporary", "reasonType": "safetyCheck", "reasonCode": "unknown",
        "grantScope": "weird-scope"}))
    records += [{"type": "brand-new-type", "timestamp": fx.at(60)}, {"type": "Has Spaces And C:\\path", "timestamp": fx.at(61)},
                {"type": "x" * 60, "timestamp": fx.at(62)}, {"type": "trailing\n", "timestamp": fx.at(63)}]
    fx.write_jsonl(fx.main_path(root), records)
    adapter = ct.ClaudeTranscriptAdapter(root, Salt.fixed())
    for _ in adapter.poll(lambda cid: None, force_flush=True):
        pass
    counts = adapter.stats.as_counts(adapter.sanitizer)
    assert counts["other_by_field.scope"] == 1
    assert not any(k in counts for k in ("other_by_field.decision", "other_by_field.source",
                                         "other_by_field.reason_type", "other_by_field.reason_code"))
    assert counts["unknown_types.brand-new-type"] == 1 and counts["unknown_types.unnamed"] == 3
    assert not any("\\" in k or " " in k or "\n" in k for k in counts)


def test_the_dry_run_prints_other_per_field_and_unknown_types(capsys):
    spec = importlib.util.spec_from_file_location("agents_dry_run_a2", ROOT / "tools" / "agents_dry_run.py")
    dry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dry)
    assert dry.main([]) == 0
    out = capsys.readouterr().out
    assert "other by field: " in out and "decision=" in out and "tool=" in out
    assert "unknown record types: brand-new-record-type=2" in out


def test_schema_patterns_refuse_a_trailing_newline():
    run = schema.make_run_id("claude-code", fx.SESSION)
    with pytest.raises(schema.SchemaError):
        schema.build_event("run.started", agent_kind="claude-code", native_key=run, ts="2026-11-15T12:00:00.000Z",
                           observed_ts="2026-11-15T12:00:00.000Z", run_id=run, data={"session_id": fx.SESSION + "\n"},
                           source_kind="claude.registry", adapter_version="1.0.0")
    assert Sanitizer(Salt.fixed()).text("claude-x\n", schema.MODEL_RX, "model") == "other"
