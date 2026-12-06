"""Stage 3 A2: the desktop session index adapter (Claude-Data/*/claude-code-sessions/**/local_*.json -> run.info)."""

import builtins
import io
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
import children

import agents_a2_fixtures as a2
import agents_fixtures as fx
import pytest

from core.agents import projections, schema
from core.agents.adapters import _fileio
from core.agents.adapters import claude_desktop_index as di
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

NOW = datetime(2026, 11, 15, 12, 30, tzinfo=timezone.utc)
CLI = [fx.SESSION, fx.SESSION2, fx.SESSION3, "44444444-4444-4444-8444-444444444444", "55555555-5555-4555-8555-555555555555"]


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


def adapter(tmp_path, salt):
    # the wall clock is 10 s ahead so the files a test has just written are not "racy" (S6 has its own tests)
    return di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW, wall=lambda: time.time() + 10)


def infos(store):
    return [e for e in store.iter_events() if e["type"] == "run.info"]


def rid(cli):
    return schema.make_run_id("claude-code", cli)


# --- the allowlist -------------------------------------------------------------------------------------------------------------
def test_titles_reports_snapshots_and_mcp_config_never_reach_the_store_or_logs(tmp_path, salt, store, caplog):
    caplog.set_level(logging.DEBUG)
    a2.write_desktop(tmp_path / "cdata", 1, CLI[0])
    a2.write_desktop(tmp_path / "cdata", 2, CLI[1], spawned_from=1, chain=1, wake=True, model=a2.TITLE,
                     effort=a2.TITLE, permissionMode=a2.TITLE)
    ad = adapter(tmp_path, salt)
    ingest_once(ad, store)
    dump = "\n".join(body for (body,) in store._conn.execute("SELECT body FROM events"))
    for marker in a2.ALL_MARKERS + ("mcp", "Bearer", "secret-branch", "wrap", "summary", "reminder", "CANARY-task"):
        assert marker not in dump and marker not in caplog.text
    assert "@" not in dump and "\\" not in dump and "/" not in dump
    assert ad.stats.dropped_fields >= 2 * len(a2.DESK_CANARIES)
    assert {"model", "effort", "permission_mode"} <= set(ad.sanitizer.other_by_field)


def test_the_stored_fields_are_exactly_the_allowlisted_ones(tmp_path, salt, store):
    a2.write_desktop(tmp_path / "cdata", 1, CLI[0])
    a2.write_desktop(tmp_path / "cdata", 2, CLI[1], spawned_from=1, side=True, wake=False, chain=1, depth=2, archived=True)
    ingest_once(adapter(tmp_path, salt), store)
    child = next(e for e in infos(store) if e["run_id"] == rid(CLI[1]))
    assert child["data"] == {
        "desktop_id": a2.desktop_id(2), "model": "claude-opus-5-5", "effort": "high", "permission_mode": "default",
        "archived": True, "completed_turns": 3, "created_ts": "2026-11-15T12:00:00.000Z",
        "last_activity_ts": "2026-11-15T12:00:02.000Z", "parent_desktop_id": a2.desktop_id(1), "parent_link": "side-session",
        "root_desktop_id": a2.desktop_id(1), "chain_depth": 2, "side_session": True, "wake_parent": False}
    assert child["ts"] == "2026-11-15T12:00:02.000Z" and child["source"]["kind"] == "claude.desktop-index"


# --- family links --------------------------------------------------------------------------------------------------------------
def test_side_fork_and_chain_root_links(tmp_path, salt, store):
    data = tmp_path / "cdata"
    a2.write_desktop(data, 1, CLI[0])                                   # root
    a2.write_desktop(data, 2, CLI[1], spawned_from=1, chain=1)          # side session of 1
    a2.write_desktop(data, 3, CLI[2], spawned_from=2, chain=1, depth=2)  # side session of 2, same chain
    a2.write_desktop(data, 4, CLI[3], fork=1, spawned_from=1)           # a fork of 1 (a fork wins over spawnedFrom)
    ingest_once(adapter(tmp_path, salt), store)
    by_run = {e["run_id"]: e for e in infos(store)}
    assert by_run[rid(CLI[0])]["parent_run_id"] is None and by_run[rid(CLI[0])]["root_run_id"] == rid(CLI[0])
    assert (by_run[rid(CLI[1])]["parent_run_id"], by_run[rid(CLI[1])]["link"]) == (rid(CLI[0]), "side-session")
    assert by_run[rid(CLI[2])]["parent_run_id"] == rid(CLI[1]) and by_run[rid(CLI[2])]["root_run_id"] == rid(CLI[0])
    assert (by_run[rid(CLI[3])]["parent_run_id"], by_run[rid(CLI[3])]["link"]) == (rid(CLI[0]), "fork")
    rows = projections.current_status(list(store.iter_events()), NOW)
    assert rows[rid(CLI[2])].root_run_id == rid(CLI[0]) and rows[rid(CLI[3])].link == "fork"


def test_a_parent_seen_later_resolves_and_adds_one_event(tmp_path, salt, store):
    data = tmp_path / "cdata"
    a2.write_desktop(data, 2, CLI[1], spawned_from=1)
    ad = adapter(tmp_path, salt)
    ingest_once(ad, store)
    assert infos(store)[0]["parent_run_id"] is None and ad.stats.unresolved_links == 1
    a2.write_desktop(data, 1, CLI[0])
    ingest_once(ad, store)
    child = [e for e in infos(store) if e["run_id"] == rid(CLI[1])]
    assert len(child) == 2 and child[-1]["parent_run_id"] == rid(CLI[0])
    rows = projections.current_status(list(store.iter_events()), NOW)
    assert rows[rid(CLI[1])].parent_run_id == rid(CLI[0])


def test_unchanged_files_add_nothing_and_are_not_reread(tmp_path, salt, store):
    a2.write_desktop(tmp_path / "cdata", 1, CLI[0])
    ad = adapter(tmp_path, salt)
    assert ingest_once(ad, store).inserted == 1
    assert ingest_once(ad, store).batches == 0 and ad.stats.files_read == 1 and ad.stats.unchanged_files == 1
    assert ingest_once(adapter(tmp_path, salt), store).inserted == 0  # a restart: the same ids


def test_a_change_is_a_new_observation_and_the_latest_wins(tmp_path, salt, store):
    a2.write_desktop(tmp_path / "cdata", 1, CLI[0], last=a2.T0_MS + 1000)
    ad = adapter(tmp_path, salt)
    ingest_once(ad, store)
    a2.write_desktop(tmp_path / "cdata", 1, CLI[0], last=a2.T0_MS + 9000, archived=True, permissionMode="plan")
    ingest_once(ad, store)
    rows = projections.current_status(list(store.iter_events()), NOW)
    assert rows[rid(CLI[0])].archived is True and rows[rid(CLI[0])].permission_mode == "plan"
    assert rows[rid(CLI[0])].desktop_id == a2.desktop_id(1)


# --- degrading gracefully --------------------------------------------------------------------------------------------------
def test_a_missing_folder_is_source_absent_not_an_error(tmp_path, salt, store, caplog):
    ad = adapter(tmp_path, salt)
    assert ingest_once(ad, store).batches == 0
    (tmp_path / "cdata" / "profile").mkdir(parents=True)  # a profile without claude-code-sessions
    assert ingest_once(ad, store).batches == 0
    assert ad.stats.source_absent == 2 and ad.stats.read_errors == 0 and not caplog.records


@pytest.mark.parametrize("over", [
    {"sessionId": "local_NOT-HEX-0000-4000-8000-000000000001"},
    {"sessionId": a2.desktop_id(1) + "\n"},
    {"sessionId": a2.desktop_id(9)},  # does not match its own file name
    {"cliSessionId": "not-a-uuid"},
    {"cliSessionId": None},
])
def test_ids_that_fail_their_pattern_are_refused(tmp_path, salt, store, over):
    a2.write_desktop(tmp_path / "cdata", 1, CLI[0], **over)
    ad = adapter(tmp_path, salt)
    ingest_once(ad, store)
    assert infos(store) == [] and ad.stats.invalid_ids == 1


def test_a_link_id_that_fails_its_pattern_is_dropped_and_counted(tmp_path, salt, store):
    a2.write_desktop(tmp_path / "cdata", 1, CLI[0], forkedFromSessionId="C:\\canary\\x", startChain={"firstSessionId": 7})
    ad = adapter(tmp_path, salt)
    ingest_once(ad, store)
    (event,) = infos(store)
    assert "parent_desktop_id" not in event["data"] and "root_desktop_id" not in event["data"]
    assert ad.stats.invalid_ids == 2


def test_oversized_malformed_and_vanished_files(tmp_path, salt, store, monkeypatch):
    folder = a2.desktop_folder(tmp_path / "cdata")
    (folder / f"{a2.desktop_id(1)}.json").write_text("{" + a2.TITLE, encoding="utf-8")
    (folder / f"{a2.desktop_id(2)}.json").write_text(json.dumps(["x"]), encoding="utf-8")
    a2.write_desktop(tmp_path / "cdata", 3, CLI[2], padding="x" * 200)
    ad = di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW, max_bytes=1000)
    ingest_once(ad, store)
    assert ad.stats.malformed == 2 and ad.stats.skipped_large == 1 and infos(store) == []
    a2.write_desktop(tmp_path / "cdata", 4, CLI[3], canaries=False)
    real = ad.discover

    def discover_then_delete():
        found = real()
        os.remove(folder / f"{a2.desktop_id(4)}.json")
        return found
    monkeypatch.setattr(ad, "discover", discover_then_delete)
    ingest_once(ad, store)
    assert ad.stats.vanished == 1


# --- read scope ------------------------------------------------------------------------------------------------------------------
def test_only_session_files_are_opened_and_the_profile_folder_is_never_listed(tmp_path, salt, store, monkeypatch):
    data = tmp_path / "cdata"
    planted = a2.plant_sign_in_files(data)
    a2.write_desktop(data, 1, CLI[0])
    deep = data / "claude_profile1" / "claude-code-sessions" / "a" / "b" / "c" / "d" / "e"
    deep.mkdir(parents=True)
    (deep / f"{a2.desktop_id(5)}.json").write_text(json.dumps(a2.desktop_doc(5, CLI[4])), encoding="utf-8")  # too deep
    opened, listed = [], []

    def spy(real):
        def wrapper(path, *args, **kwargs):
            if not isinstance(path, int):
                opened.append(os.fspath(path))
            return real(path, *args, **kwargs)
        return wrapper
    real_scandir = os.scandir
    monkeypatch.setattr(os, "scandir", lambda p=".": listed.append(os.fspath(p)) or real_scandir(p))
    monkeypatch.setattr(builtins, "open", spy(builtins.open))
    monkeypatch.setattr(io, "open", spy(io.open))
    monkeypatch.setattr(os, "open", spy(os.open))
    monkeypatch.setattr(_fileio, "open_shared_read", spy(_fileio.open_shared_read))
    ad = adapter(tmp_path, salt)
    ingest_once(ad, store)
    agent_reads = [p for p in opened if str(tmp_path) in p]
    assert agent_reads == [str(a2.desktop_folder(data) / f"{a2.desktop_id(1)}.json")]
    assert not any(str(p) in opened for p in planted)
    assert str(data / "claude_profile1") not in listed  # the profile folder (sign-in data) is never listed
    assert not any("Local Storage" in p for p in listed)
    assert [e["data"]["desktop_id"] for e in infos(store)] == [a2.desktop_id(1)]


def test_the_scope_check():
    good = f"p1/claude-code-sessions/acct/org/{a2.desktop_id(1)}.json"
    assert di.scope_ok(good)
    for rel in (f"p1/{a2.desktop_id(1)}.json", "p1/config.json", "p1/claude-code-sessions/acct/scheduled-tasks.json",
                f"p1/claude-code-sessions/../{a2.desktop_id(1)}.json", f"p1/Local Storage/{a2.desktop_id(1)}.json",
                f"p1/claude-code-sessions/a/b/c/d/e/{a2.desktop_id(1)}.json", good + "\n", "buddy-tokens.json"):
        assert not di.scope_ok(rel), rel


def test_an_out_of_scope_open_is_refused_and_counted(tmp_path, salt):
    ad = adapter(tmp_path, salt)
    with pytest.raises(PermissionError):
        ad._open("p1/config.json", tmp_path / "x")
    assert ad.stats.scope_violations == 1


def test_a_junction_or_link_folder_is_not_followed(tmp_path, salt, store):
    import subprocess
    data = tmp_path / "cdata"
    target = tmp_path / "elsewhere" / "claude-code-sessions" / "a" / "b"
    target.mkdir(parents=True)
    (target / f"{a2.desktop_id(1)}.json").write_text(json.dumps(a2.desktop_doc(1, CLI[0])), encoding="utf-8")
    data.mkdir()
    made = children.run(["cmd", "/c", "mklink", "/J", str(data / "p1"), str(tmp_path / "elsewhere")],
                          capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("junctions are not available here")
    ad = adapter(tmp_path, salt)
    assert ad.discover() == []
