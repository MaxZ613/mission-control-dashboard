"""Stage 3 A3b: project names (the collector-owned settings file, the read-time join), the side-session fold, Antigravity
projects and run classes, opt-in titles (and their purge), the stale-session rule, and the "Idle while working" fix.
Synthetic data only; every path is under the test's own temp folder."""

import importlib.util
import json
import time
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agents_a2_fixtures as a2
import agents_antigravity_fixtures as ag
import agents_fixtures as fx
import pytest
from fastapi.testclient import TestClient
from helpers import ROOT, make_app

from core.agents import agents_settings as st
from core.agents import api, collector, projections as pj, projects, schema, winsec
from core.agents.adapters import antigravity as agm
from core.agents.adapters import claude_desktop_index as di
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

spec = importlib.util.spec_from_file_location("agents_backfill_a3b", ROOT / "tools" / "agents_backfill.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

KEY = bytes(range(32))
NOW = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)
B = "\\"
HASH_A, HASH_B = "h:" + "a" * 16, "h:" + "b" * 16


@pytest.fixture(autouse=True)
def temp_homes(tmp_path, monkeypatch):
    """Every home-like variable points into this test's temp folder (never the real profile)."""
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home" / name.lower()))
    return tmp_path


def at(seconds: float) -> str:
    return to_ts(NOW + timedelta(seconds=seconds))


def moment(seconds: float) -> datetime:
    return NOW + timedelta(seconds=seconds)


R1, R2, R3 = (da.run_id("claude-code", n) for n in (101, 102, 103))


# --- 1. the settings file ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, kept", [
    ("My Project", "My Project"), ("  padded  ", "padded"), ("a" * 40, "a" * 40), ("v1.2_beta-3", "v1.2_beta-3"),
])
def test_a_label_keeps_only_the_constrained_text(text, kept):
    assert st.clean_label(text) == kept
    assert schema.HASH_RX.fullmatch("l:" + kept)


@pytest.mark.parametrize("text", [
    "", "   ", "a" * 41, "C:" + B + "Users" + B + "someone", "/home/someone", "a:b", "név", "tab\there", "line\nbreak", "x\x00y",
    "https://example.test", "user@example.test", "a/b", "semi;colon", None, 5, ["x"], "x" * 500,
])
def test_a_label_that_could_hold_a_path_an_address_or_a_control_character_is_refused(text):
    assert st.clean_label(text) is None
    with pytest.raises(st.SettingsError):
        st.with_label(st.DEFAULTS, HASH_A, text if isinstance(text, str) else "")


def test_the_label_alphabet_is_exactly_the_schema_label_alphabet():
    """clean_label checks LABEL_TEXT_RX only: every printable character it allows must make a valid "l:" value, and every
    one it refuses must not (so a label can never become a hash the schema refuses, nor the schema allow more)."""
    for code in range(0x20, 0x7f):
        ch = chr(code)
        assert bool(st.LABEL_TEXT_RX.fullmatch("a" + ch)) == bool(schema.HASH_RX.fullmatch("l:a" + ch)), repr(ch)
    assert st.LABEL_TEXT_RX.fullmatch("a" * 40) and not st.LABEL_TEXT_RX.fullmatch("a" * 41)


@pytest.mark.parametrize("project_hash", ["", "h:abc", "h:" + "A" * 16, "l:Mine", "h:" + "g" * 16, None, 7, "h:" + "a" * 17])
def test_a_label_key_must_be_a_salted_project_hash(project_hash):
    with pytest.raises(st.SettingsError):
        st.with_label(st.DEFAULTS, project_hash, "Fine")


def test_labels_are_bounded_and_a_rename_or_clear_at_the_bound_still_works():
    labels = {f"h:{i:016x}": f"P{i}" for i in range(st.MAX_LABELS)}
    full = st.AgentsSettings(labels)
    with pytest.raises(st.SettingsError):
        st.with_label(full, "h:" + "f" * 16, "One more")
    renamed = st.with_label(full, "h:" + "0" * 16, "Renamed")
    assert renamed.label_for("h:" + "0" * 16) == "Renamed" and len(renamed.labels) == st.MAX_LABELS
    cleared = st.with_label(full, "h:" + "0" * 16, None)
    assert "h:" + "0" * 16 not in cleared.labels and full.labels["h:" + "0" * 16] == "P0"  # a copy: never in place
    assert st.with_label(st.DEFAULTS, HASH_A, None).labels == {}  # clearing an absent label is a no-op


@pytest.mark.parametrize("doc", [
    {"version": 1, "labels": {}, "titles": False, "extra": 1}, {"version": 2, "labels": {}, "titles": False},
    {"version": 1, "labels": [], "titles": False}, {"version": 1, "labels": {"h:abc": "x"}, "titles": False},
    {"version": 1, "labels": {HASH_A: "bad/label"}, "titles": False}, {"version": 1, "labels": {}, "titles": "yes"},
    {"version": 1, "labels": {}, "titles": 1}, {"version": True, "labels": {}, "titles": False}, [], "x", None,
    {"version": 1, "labels": {f"h:{i:016x}": "P" for i in range(st.MAX_LABELS + 1)}, "titles": False},
])
def test_validation_is_strict(doc):
    with pytest.raises(st.SettingsError):
        st.validate(doc)


def write_settings(path: Path, doc) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    winsec.harden_file(path)
    return path


def test_save_then_load_round_trips_through_a_private_file_and_leaves_no_temp(tmp_path):
    path = tmp_path / "agents" / st.SETTINGS_FILE
    path.parent.mkdir()
    settings = st.with_titles(st.with_label(st.DEFAULTS, HASH_A, "Orion"), True)
    st.save(path, settings)
    winsec.check_private(path)  # hardened: only the user
    loaded = st.load(path)
    assert (loaded.labels, loaded.titles, loaded.status) == ({HASH_A: "Orion"}, True, "file")
    assert [p.name for p in path.parent.iterdir()] == [st.SETTINGS_FILE]
    assert json.loads(path.read_text(encoding="utf-8")) == {"version": 1, "labels": {HASH_A: "Orion"}, "titles": True,
                                                               "hidden": []}  # A3c: the hidden list


def test_a_failed_save_keeps_the_old_file_and_removes_its_temp(tmp_path):
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.with_label(st.DEFAULTS, HASH_A, "Old"))

    def broken(_path):
        raise OSError("synthetic")
    with pytest.raises(OSError):
        st.save(path, st.with_label(st.DEFAULTS, HASH_A, "New"), harden=broken)
    assert st.load(path).labels == {HASH_A: "Old"} and [p.name for p in tmp_path.iterdir()] == [st.SETTINGS_FILE]


@pytest.mark.parametrize("content", [
    "{not json", '{"version": 1, "labels": {}, "titles": NaN}', json.dumps({"version": 1, "labels": {}, "titles": "x"}),
    " " * (st.MAX_BYTES + 1), "[" * 100000,
])
def test_a_broken_file_means_no_labels_and_titles_off_never_an_error(tmp_path, content):
    loaded = st.load(write_settings(tmp_path / st.SETTINGS_FILE, content))
    assert (loaded.labels, loaded.titles, loaded.status) == ({}, False, "invalid")


def test_a_missing_file_or_no_path_is_the_defaults(tmp_path):
    assert st.load(tmp_path / "absent.json") == st.DEFAULTS and st.load(None) == st.DEFAULTS
    assert st.DEFAULTS.titles is False and st.DEFAULTS.labels == {}


def test_a_file_that_is_not_private_is_not_trusted(tmp_path):
    path = write_settings(tmp_path / st.SETTINGS_FILE, {"version": 1, "labels": {HASH_A: "X"}, "titles": True})

    def not_private(_path):
        raise winsec.NotPrivate("readable by another principal")
    assert st.load(path, check=not_private).status == "invalid" and st.load(path, check=not_private).titles is False


def test_a_save_retries_a_replace_a_reader_blocks_then_gives_up(tmp_path, monkeypatch):
    """Fix round 3: on Windows os.replace raises PermissionError while server.py has the file open for its read; the
    save tries again (bounded), and leaves no temp file behind when it gives up."""
    path = tmp_path / st.SETTINGS_FILE
    real, calls = os.replace, []
    monkeypatch.setattr(st.time, "sleep", lambda s: calls.append(("sleep", s)))

    def flaky(src, dst, fails):
        calls.append("replace")
        if calls.count("replace") <= fails:
            raise PermissionError(13, "in use")
        real(src, dst)

    monkeypatch.setattr(st.os, "replace", lambda a, b: flaky(a, b, 4))
    st.save(path, st.AgentsSettings({HASH_A: "Mine"}, False, "file"))
    assert dict(st.load(path).labels) == {HASH_A: "Mine"}
    assert calls.count("replace") == 5 and calls.count(("sleep", st.REPLACE_WAIT_S)) == 4
    calls.clear()
    monkeypatch.setattr(st.os, "replace", lambda a, b: flaky(a, b, 99))
    with pytest.raises(PermissionError):
        st.save(path, st.AgentsSettings({HASH_A: "Other"}, False, "file"))
    assert calls.count("replace") == st.REPLACE_TRIES == 5
    assert dict(st.load(path).labels) == {HASH_A: "Mine"} and not list(tmp_path.glob("*.tmp"))
    calls.clear()
    monkeypatch.setattr(st.os, "replace", lambda a, b: (calls.append("replace"), (_ for _ in ()).throw(OSError(5, "x"))))
    with pytest.raises(OSError):
        st.save(path, st.AgentsSettings({HASH_A: "Other"}, False, "file"))
    assert calls == ["replace"]  # only a PermissionError is waited out


def test_a_link_or_a_folder_in_its_place_is_refused(tmp_path):
    target = write_settings(tmp_path / "elsewhere.json", {"version": 1, "labels": {HASH_A: "X"}, "titles": True})
    link = tmp_path / st.SETTINGS_FILE
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("symlinks need a privilege here")
    assert st.load(link).status == "invalid"
    folder = tmp_path / "dir" / st.SETTINGS_FILE
    folder.mkdir(parents=True)
    assert st.load(folder).status == "invalid"


def test_a_file_reported_as_a_link_is_refused_without_following_it(tmp_path, monkeypatch):
    path = write_settings(tmp_path / st.SETTINGS_FILE, {"version": 1, "labels": {HASH_A: "X"}, "titles": True})
    monkeypatch.setattr(st.os.path, "islink", lambda _p: True)
    assert st.load(path).status == "invalid"


def test_the_settings_path_is_under_localappdata_only(tmp_path):
    assert st.settings_path({"LOCALAPPDATA": str(tmp_path)}) == tmp_path / "MissionControl" / "agents" / st.SETTINGS_FILE
    assert st.settings_path({}) is None


@pytest.mark.parametrize("body, error", [
    ({}, st.ShapeError), ({"titles": 1}, st.ShapeError), ({"titles": True, "x": 1}, st.ShapeError),
    ({"project_hash": HASH_A}, st.ShapeError), ({"project_hash": HASH_A, "label": 5}, st.ShapeError),
    ({"project_hash": HASH_A, "label": "ok", "titles": True}, st.ShapeError), ([], st.ShapeError), (None, st.ShapeError),
    ({"project_hash": "h:x", "label": "ok"}, st.SettingsError), ({"project_hash": HASH_A, "label": "a/b"}, st.SettingsError),
])
def test_a_change_is_exactly_one_of_two_shapes(body, error):
    with pytest.raises(error):
        st.apply_change(st.DEFAULTS, body)


# --- 2/3. the fold and the canonical project key ---------------------------------------------------------------------------
@pytest.mark.parametrize("a, b", [
    ("C:" + B + "Users" + B + "Someone" + B + "Proj", "c:/users/someone/proj/"),
    ("C:" + B + "Users" + B + "Someone" + B + "Proj", "C:" + B * 2 + "Users" + B + "Someone" + B + "Proj" + B),
    ("C:" + B + "Users" + B + "Someone" + B + "Proj", "C:/Users\\Someone//Proj"),
])
def test_case_and_separators_do_not_split_a_project(a, b):
    assert projects.project_key(a) == projects.project_key(b) is not None


ROOT_P = "C:" + B + "Users" + B + "Someone" + B + "Proj"


@pytest.mark.parametrize("path", [
    ROOT_P + B + ".claude" + B + "worktrees" + B + "wt-1",
    ROOT_P + B + ".Claude" + B + "WORKTREES" + B + "wt-1",
    ROOT_P + "/.claude/worktrees/wt-1/sub/deeper",
    ROOT_P.lower() + "/.claude/worktrees/other-name",
])
def test_a_side_session_worktree_at_any_depth_folds_to_its_project(path):
    key, folded = projects.project_key_info(path)
    assert folded and key == projects.project_key(ROOT_P)
    assert "wt-1" not in key and "worktrees" not in key and "other-name" not in key


@pytest.mark.parametrize("path", [
    ROOT_P + B + "claude" + B + "worktrees" + B + "wt",      # no dot: a lookalike
    ROOT_P + B + ".claude" + B + "worktree" + B + "wt",      # singular
    ROOT_P + B + ".claude" + B + "worktrees",                # no name after it
    ROOT_P + B + ".claude-x" + B + "worktrees" + B + "wt",
    ROOT_P + B + "worktrees" + B + ".claude" + B + "wt",
])
def test_a_lookalike_folder_outside_claude_worktrees_never_folds(path):
    key, folded = projects.project_key_info(path)
    assert not folded and key == path.lower()


@pytest.mark.parametrize("path", [
    ROOT_P + B + ".claude" + B + "worktrees" + B + ".." + B + "x", ROOT_P + B + "." + B + "x", "/a/../b", "rel" + B + "path",
    B + "rooted" + B + "no-drive", "C:drive-relative", "relative/posix", "", None, 5, "x" * 5000, "C:" + B + "a\x00b",
    "C:" + B + "a\u202eb",
])
def test_an_unusable_path_names_no_project(path):
    assert projects.project_key_info(path) == (None, False)


def test_posix_and_unc_paths_and_drive_roots():
    assert projects.project_key_info("/home/someone/Proj/.claude/worktrees/w") == ("/home/someone/Proj", True)  # case kept on POSIX
    assert projects.project_key(B * 2 + "srv" + B + "share" + B + "p") == B * 2 + "srv" + B + "share" + B + "p"
    assert projects.project_key("//srv/share/p") == projects.project_key(B * 2 + "SRV" + B + "share" + B + "p")
    assert projects.project_key("C:") == projects.project_key("c:" + B) == "c:" + B
    # fix round 4: a worktree directly under a root (drive, /, UNC share) has no project folder above it: never folded
    drive = "C:" + B + ".claude" + B + "worktrees" + B + "w"
    assert projects.project_key_info(drive) == (drive.lower(), False)
    unc = B * 2 + "srv" + B + "share" + B + ".claude" + B + "worktrees" + B + "x"
    assert projects.project_key_info(unc) == (unc, False)
    assert projects.project_key_info(B * 2 + "srv" + B + ".claude" + B + "worktrees" + B + "x")[1] is False  # share = .claude
    assert projects.project_key_info("/.claude/worktrees/x") == ("/.claude/worktrees/x", False)
    # one folder below each root folds into that folder
    assert projects.project_key_info("C:" + B + "p" + B + ".claude" + B + "worktrees" + B + "w") == ("c:" + B + "p", True)
    assert projects.project_key_info(B * 2 + "srv" + B + "share" + B + "p" + B + ".claude" + B + "worktrees" + B + "x")         == (B * 2 + "srv" + B + "share" + B + "p", True)
    assert projects.project_key_info("/p/.claude/worktrees/x") == ("/p", True)


def test_the_fold_never_touches_the_file_system(monkeypatch, tmp_path):
    def forbidden(*_a, **_k):
        raise AssertionError("the file system was consulted")
    real = tmp_path / "proj" / ".claude" / "worktrees" / "wt"
    real.mkdir(parents=True)
    for name in ("stat", "lstat", "readlink", "scandir", "listdir", "open"):
        monkeypatch.setattr(os, name, forbidden)
    monkeypatch.setattr(os.path, "realpath", forbidden)
    monkeypatch.setattr(Path, "resolve", forbidden)
    assert projects.project_key_info(str(real)) == (str(tmp_path / "proj").lower(), True)


# --- 4. Antigravity workspaces ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value", [
    "file:///c%3A/Users/Someone/Proj", "file:///C:/Users/Someone/Proj", ["file:///c:/users/someone/proj"],
    '["file:///c:/users/someone/proj", "file:///d:/other"]', "file:///c:/users/someone/proj,file:///d:/other",
    "file://c:/Users/Someone/Proj", "file:///c:/Users/Someone/Proj/.claude/worktrees/w1",
])
def test_a_workspace_uri_hashes_like_the_claude_cwd_of_the_same_folder(value):
    assert projects.project_key(projects.workspace_path(value)) == projects.project_key(ROOT_P)


@pytest.mark.parametrize("value", [
    "https://example.test/x", "file:///c:/bad%zz", "file:///c:/x?q=1", "file:///c:/x#f", "", "[", "[]", [], None, 5,
    "[1, 2]", "vscode-remote://x/y", "file:///c:/" + "x" * 5000, {"uri": "file:///c:/x"},
])
def test_a_workspace_value_that_is_not_a_usable_file_uri_names_no_project(value):
    path = projects.workspace_path(value)
    assert path is None or projects.project_key(path) is None


def test_a_unc_workspace_uri():
    assert projects.workspace_path("file://srv/share/p") == B * 2 + "srv" + B + "share" + B + "p"


def ag_tree(root: Path, uri: str, *, db=True, title=None) -> Path:
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT", source="USER_EXPLICIT"),
                                    ag.step(1, "PLANNER_RESPONSE", tokens=(10, 20, 3))])
    ag.write_subagent(root, ag.CONV1, ag.CONV2, workspaceUris=[uri])
    if db:
        row = ag.summary_row(ag.CONV1)
        row["workspace_uris"] = uri
        if title is not None:
            row["title"] = title
        ag.write_db(root, [row, ag.summary_row(ag.CONV2, parent=ag.CONV1, depth=1) | {"workspace_uris": uri}])
    return root


def ag_ingest(root, salt, store, *, titles=False):
    flag = lambda: titles  # noqa: E731
    t = agm.AntigravityTranscriptAdapter(root, salt, clock=lambda: NOW, titles=flag)
    s = agm.AntigravitySummariesAdapter(root, salt, clock=lambda: NOW, titles=flag)
    ingest_once(t, store)
    ingest_once(s, store)
    return t, s


def test_antigravity_runs_carry_the_folded_project_hash_and_the_raw_uri_is_never_stored(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(agm, "DB_ONLY_GRACE_S", 0, raising=False)
    caplog.set_level(logging.DEBUG)
    salt = Salt.fixed()
    uri = "file:///c:/Users/someone/canary/secret-project/.claude/worktrees/CANARYworktree"
    root = ag_tree(tmp_path / "ag", uri)
    with Store(tmp_path / "s.sqlite3", salt) as store:
        t, s = ag_ingest(root, salt, store)
        expected = salt.hash(projects.project_key("C:" + B + "Users" + B + "someone" + B + "canary" + B + "secret-project"))
        started = {e["run_id"]: e["data"].get("project_label") for e in store.iter_events() if e["type"] == "run.started"}
        assert started and set(started.values()) == {expected}
        assert t.stats.project_folded + s.stats.project_folded > 0
        raw = (tmp_path / "s.sqlite3").read_bytes() + b"".join(
            p.read_bytes() for p in tmp_path.glob("s.sqlite3*") if p.is_file())
    for marker in ("secret-project", "CANARYworktree", "worktrees", "file:", "canary"):
        assert marker.encode() not in raw and marker not in caplog.text


def test_a_subagent_file_alone_names_its_child_run_project(tmp_path, monkeypatch):
    """Fix round 8: with no DB row for it, a child's project comes from its subagent file's workspaceUris only."""
    monkeypatch.setattr(agm, "DB_ONLY_GRACE_S", 0, raising=False)
    salt = Salt.fixed()
    root = ag_tree(tmp_path / "ag", "file:///c:/Users/Someone/ChildProj", db=False)
    # the parent's step that spawns CONV2 (spawnStepIndex 1)
    spawn = ag.step(1, "PLANNER_RESPONSE", tokens=(10, 20, 3), tool_calls=[ag.invoke("flash")])
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT", source="USER_EXPLICIT"), spawn])
    with Store(":memory:", salt) as store:
        ingest_once(agm.AntigravityTranscriptAdapter(root, salt, clock=lambda: NOW), store)
        child = agm.run_id_of(ag.CONV2)
        labels = {e["data"].get("project_label") for e in store.iter_events()
                  if e["type"] == "run.started" and e["run_id"] == child}
    assert labels == {salt.hash(projects.project_key("C:" + B + "Users" + B + "Someone" + B + "ChildProj"))}


def test_an_unusable_workspace_uri_is_counted_and_gives_no_project(tmp_path, monkeypatch):
    monkeypatch.setattr(agm, "DB_ONLY_GRACE_S", 0, raising=False)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        t, s = ag_ingest(ag_tree(tmp_path / "ag", "https://example.test/not-a-folder"), salt, store)
        assert all("project_label" not in e["data"] for e in store.iter_events() if e["type"] == "run.started")
        assert t.stats.project_unusable + s.stats.project_unusable > 0


# --- 5. titles: opt-in, collection and purge ----------------------------------------------------------------------------------
def transcript_store(tmp_path, *, titles: bool):
    root = tmp_path / "claude"
    fx.build_tree(root)
    salt = Salt.fixed()
    store = Store(tmp_path / f"t-{titles}.sqlite3", salt)
    adapter = ClaudeTranscriptAdapter(root, salt, titles=lambda: titles)
    ingest_once(adapter, store, force_flush=True)
    return store, adapter


def test_transcript_titles_are_collected_only_while_opted_in(tmp_path):
    off, a_off = transcript_store(tmp_path, titles=False)
    on, a_on = transcript_store(tmp_path, titles=True)
    with off, on:
        assert not [e for e in off.iter_events() if e["type"] == "run.title"] and a_off.stats.titles_kept == 0
        titles = [e for e in on.iter_events() if e["type"] == "run.title"]
        # the standard tree has two sessions, each renamed once, and (hand checks) a subagent with a task description
        sub = [e for e in titles if e["data"]["title_source"] == "subagent-description"]
        titles = [e for e in titles if e not in sub]
        assert [e["data"] for e in sub] == [{"title": fx.SYNTH_TEXT, "title_source": "subagent-description"}]
        assert sub[0]["run_id"] == schema.make_run_id("claude-code", fx.SESSION, fx.AGENT)
        assert [e["data"] for e in titles] == [{"title": "SYNTHETIC TITLE", "title_source": "custom-title"}] * 2
        assert {e["run_id"] for e in titles} == {schema.make_run_id("claude-code", s) for s in (fx.SESSION, fx.SESSION2)}
        assert titles[0]["content_level"] == schema.TITLE_LEVEL and a_on.stats.titles_kept == 3
        assert all("SYNTHETIC" not in json.dumps({k: v for k, v in e.items() if k != "data"}) for e in titles)  # key: a hash
        assert all(e["content_level"] == "none" for e in on.iter_events() if e["type"] != "run.title")


def test_desktop_index_titles_ride_on_run_info_only_while_opted_in(tmp_path):
    salt = Salt.fixed()
    a2.write_desktop(tmp_path / "cdata", 1, fx.SESSION)
    flag = {"on": False}
    adapter = di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW, wall=lambda: 4e9,
                                           titles=lambda: flag["on"])
    with Store(":memory:", salt) as store:
        ingest_once(adapter, store)
        assert all("title" not in e["data"] for e in store.iter_events())
        flag["on"] = True
        ingest_once(adapter, store)  # the switch drops the adapter's cache: the unchanged file is read again, with its title
        infos = [e for e in store.iter_events() if e["type"] == "run.info"]
        assert infos[-1]["data"]["title"] == a2.TITLE and infos[-1]["content_level"] == schema.TITLE_LEVEL
        assert "AcmeOld" not in json.dumps(list(store.iter_events()))  # previousTitles: never


def test_antigravity_db_titles_only_while_opted_in(tmp_path, monkeypatch):
    monkeypatch.setattr(agm, "DB_ONLY_GRACE_S", 0, raising=False)
    salt = Salt.fixed()
    root = ag_tree(tmp_path / "ag", "file:///c:/Users/Someone/Proj", title="Synthetic star map")
    with Store(":memory:", salt) as off:
        ag_ingest(root, salt, off)
        assert not [e for e in off.iter_events() if e["type"] == "run.title"]
    with Store(":memory:", salt) as on:
        ag_ingest(root, salt, on, titles=True)
        titles = [e["data"] for e in on.iter_events() if e["type"] == "run.title"]
        assert {"title": "Synthetic star map", "title_source": "antigravity-db"} in titles


def test_a_comma_inside_one_workspace_uri_is_part_of_its_path():
    """Review R5: only a list of file: URIs is split; a comma in one URI's path keeps it whole (never merged with c:/a)."""
    assert projects.workspace_path("file:///c:/a,b") == "c:/a,b"
    assert projects.workspace_path("file:///c:/a, file:///d:/b") == "c:/a"
    assert projects.workspace_path("file:///c:/a,b") != projects.workspace_path("file:///c:/a")
    assert projects.project_key(projects.workspace_path("file:///c:/a,b")) != projects.project_key("C:\a")


def test_a_title_is_cleaned_cut_and_redacted():
    title, hits = projects.clean_title("  Fix\u200b the\tparser\n " + fx.CANARIES["openai"] + " " + "x" * 200)
    assert len(title) <= projects.TITLE_MAX and hits >= 1 and "CANARY" not in title and "\u200b" not in title
    assert "  " not in title and title.startswith("Fix the parser")
    assert projects.clean_title("\x00\x01 \u200b") == (None, 0) and projects.clean_title(7) == (None, 0)
    assert projects.clean_title(title) == (title, 0)  # idempotent: what the API checks a stored title against


def title_events():
    return [da.started(R1, at(-100), project=HASH_A), da.info(R1, at(-90), da.demo_desktop_id(1), title="Desktop Name"),
            da.title_event(R2, at(-80), "Gemini Name"), da.started(R2, at(-81), kind="antigravity", model=None),
            da.status(R1, at(-10), "working")]


def test_the_purge_deletes_and_rewrites_every_title_in_one_generation(tmp_path):
    path = tmp_path / "events.sqlite3"
    with Store(path, Salt.fixed()) as store:
        store.append(title_events())
        before_gen, before_count = store.rewrite_gen(), store.count()
        assert collector.purge_titles(store) == 2
        assert store.rewrite_gen() == before_gen + 1 and store.count() == before_count - 1  # the run.title row is gone
        events = list(store.iter_events())
        assert not [e for e in events if e["type"] == "run.title"]
        assert all("title" not in e["data"] and e["content_level"] == "none" for e in events)
        for e in events:
            schema.validate_event(e)
        assert collector.purge_titles(store) == 0 and store.rewrite_gen() == before_gen + 1  # nothing left: no new gen
    raw = b"".join(p.read_bytes() for p in tmp_path.iterdir() if p.is_file())
    assert b"Desktop Name" not in raw and b"Gemini Name" not in raw  # secure_delete + the checkpoint: the bytes are gone


def test_strip_titles_keeps_everything_but_the_titles():
    out = collector.strip_titles(title_events())
    assert [e["type"] for e in out] == ["run.started", "run.info", "run.started", "run.status"]
    assert all("title" not in e["data"] and e["content_level"] == "none" for e in out)
    assert out[1]["event_id"] == title_events()[1]["event_id"]


def a_collector(tmp_path, *, settings=None):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    path = tmp_path / st.SETTINGS_FILE
    return collector.Collector(store, {}, settings_path=path, settings=settings), path


def test_the_collector_settings_command_writes_the_file_and_turning_titles_off_purges(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    c, path = a_collector(tmp_path)
    with c.store:
        assert c._settings_command({"titles": True})[0] == 200 and c.titles_on()
        c.store.append(title_events())
        status, body = c._settings_command({"project_hash": HASH_A, "label": "Orion"})
        assert (status, body) == (200, {"ok": True, "titles": True, "labels": 1, "hidden": 0, "purged": 0})
        assert st.load(path).labels == {HASH_A: "Orion"}
        gen = c.store.rewrite_gen()
        status, body = c._settings_command({"titles": False})
        assert status == 200 and body["purged"] == 2 and c.store.rewrite_gen() == gen + 1 and not c.titles_on()
        assert st.load(path) == st.AgentsSettings({HASH_A: "Orion"}, False, "file")
        assert c._settings_command({"titles": False})[1]["purged"] == 0  # off -> off purges nothing
        assert c.counts["rebuilds"] >= 1
    assert "Orion" not in caplog.text and HASH_A not in caplog.text


@pytest.mark.parametrize("body, answer", [
    ({"titles": "on"}, (400, {"error": "invalid request"})), ([], (400, {"error": "invalid request"})),
    ({"project_hash": HASH_A, "label": "bad/one"}, (400, {"error": "invalid label"})),
    ({"project_hash": "h:short", "label": "Fine"}, (400, {"error": "invalid label"})),
])
def test_the_collector_refuses_a_bad_change_and_writes_nothing(tmp_path, body, answer):
    c, path = a_collector(tmp_path)
    with c.store:
        assert c._settings_command(body) == answer and not path.exists()


def test_a_failed_save_changes_nothing_in_the_collector(tmp_path, monkeypatch):
    c, path = a_collector(tmp_path)

    def broken(*_a, **_k):
        raise OSError("synthetic")
    monkeypatch.setattr(st, "save", broken)
    with c.store:
        assert c._settings_command({"titles": True}) == (500, {"error": "settings not saved"}) and not c.titles_on()


def test_no_settings_path_is_503(tmp_path):
    store = Store(tmp_path / "e.sqlite3", Salt.fixed())
    c = collector.Collector(store, {}, settings_path=None, settings=st.DEFAULTS)
    with store:
        assert c._settings_command({"titles": True}) == (503, {"error": "no settings file"})


def test_at_start_with_titles_off_a_planted_title_is_purged(tmp_path):
    c, _ = a_collector(tmp_path, settings=st.DEFAULTS)
    with c.store:
        c.store.append(title_events())
        assert c.purge_titles_if_off() == 2
    c, _ = a_collector(tmp_path, settings=st.AgentsSettings({}, True, "file"))
    with c.store:
        c.store.append(title_events())
        assert c.purge_titles_if_off() == 0  # titles on: kept


def test_with_titles_off_a_batch_is_stored_without_titles(tmp_path):
    c, _ = a_collector(tmp_path, settings=st.DEFAULTS)
    with c.store:
        c._store_batch(di.Batch(title_events(), None))
        events = list(c.store.iter_events())
        assert len(events) == 4 and all("title" not in e["data"] for e in events)


# --- the channel route, end to end (a real collector process; its own temp folders) -------------------------------------------
@pytest.mark.parametrize("include_salt", [False, True])
def test_a_wipe_with_the_salt_reset_deletes_the_labels_and_keeps_the_titles_switch(tmp_path, include_salt):
    """Review R3: the names the user typed name hashes a salt reset makes meaningless; a plain wipe keeps them (the same
    salt hashes the same projects again)."""
    c, path = a_collector(tmp_path)
    with c.store:
        assert c._settings_command({"titles": True})[0] == 200
        assert c._settings_command({"project_hash": HASH_A, "label": "Customer Name"})[0] == 200
        assert c._command(collector.Command("wipe", {"include_salt": include_salt}))[0] == 200
        loaded = st.load(path)
        if include_salt:
            assert dict(c.settings.labels) == {} and dict(loaded.labels) == {} and "Customer Name" not in path.read_text()
        else:
            assert dict(loaded.labels) == {HASH_A: "Customer Name"}
        assert c.titles_on() and loaded.titles


def test_a_purge_under_an_open_reader_truncates_the_wal_once_the_reader_lets_go(tmp_path):
    """Review R4: server.py's reader can hold a snapshot while titles are turned off; the WAL still holds the titled pages
    until a TRUNCATE checkpoint completes, so the collector retries it (bounded) until the reader lets go."""
    from core.agents.store import StoreReader
    now = {"t": 1000.0}
    salt = Salt.fixed()
    path = tmp_path / "events.sqlite3"
    store = Store(path, salt)
    c = collector.Collector(store, {}, clock=lambda: now["t"], settings_path=tmp_path / st.SETTINGS_FILE,
                            settings=st.AgentsSettings({}, True, "file"))
    with store:
        store.append([da.started(R1, at(0)), da.info(R1, at(1), da.demo_desktop_id(1), title="CANARYheldtitle")])
        reader = StoreReader.open(path)
        reader._conn.execute("BEGIN")
        assert reader._conn.execute("SELECT count(*) FROM events").fetchone()[0] == 2  # a snapshot is held
        # fix round 5, load-proof: no clock. The SQL the writer runs is traced, and every TRUNCATE checkpoint must come
        # right after `busy_timeout = 0` (a try, never a wait on the writer thread). A short store timeout keeps a
        # regression (a real wait) quick to fail.
        store._conn.execute("PRAGMA busy_timeout = 2000")
        trace: list[str] = []
        store._conn.set_trace_callback(trace.append)
        try:
            assert c._settings_command({"titles": False})[1]["purged"] == 1
        finally:
            store._conn.set_trace_callback(None)
        truncates = [i for i, sql in enumerate(trace) if "wal_checkpoint(TRUNCATE)" in sql]
        assert len(truncates) >= 2  # the purge's own try and the collector's first retry check
        assert all(i > 0 and trace[i - 1] == "PRAGMA busy_timeout = 0" for i in truncates)
        assert store._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 2000  # restored after each try
        assert c._truncate is not None  # the reader blocked the truncate: a retry is due
        c._maintenance()  # not due yet: nothing happens
        assert c._truncate is not None
        reader._conn.execute("COMMIT")
        reader._conn.close()
        now["t"] += collector.TRUNCATE_RETRY_S
        c._maintenance()
        assert c._truncate is None
        raw = b"".join(q.read_bytes() for q in tmp_path.glob("events.sqlite3*") if q.is_file())
        assert b"CANARYheldtitle" not in raw


def test_the_wal_truncate_retry_gives_up_after_its_bound(tmp_path, caplog):
    now = {"t": 0.0}
    c = collector.Collector(Store(tmp_path / "events.sqlite3", Salt.fixed()), {}, clock=lambda: now["t"],
                            settings_path=tmp_path / st.SETTINGS_FILE, settings=st.DEFAULTS)
    with c.store:
        c._truncate = (0.0, collector.TRUNCATE_GIVE_UP_S)
        import unittest.mock as um
        with um.patch.object(collector, "truncate_wal", return_value=False):
            c._maintenance()
            assert c._truncate == (collector.TRUNCATE_RETRY_S, collector.TRUNCATE_GIVE_UP_S)
            now["t"] = collector.TRUNCATE_GIVE_UP_S
            c._maintenance()
        assert c._truncate is None and "gave up" in caplog.text


def test_an_unreadable_settings_file_is_never_purged_for_nor_written_over(tmp_path, caplog):
    """Fix round 2: a file that exists but fails to load (an antivirus lock, an ACL glitch, corruption) is not "titles
    off": stored titles stay, and no change is saved over it until it reads again (one fresh try per change)."""
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.AgentsSettings({HASH_A: "Mine"}, True, "file"))
    good = path.read_bytes()
    path.write_bytes(b"{not json")
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    with store:
        store.append([da.started(R1, at(0)), da.info(R1, at(1), da.demo_desktop_id(1), title="Kept title")])
        c = collector.Collector(store, {}, settings_path=path)  # loads the file itself, as at start
        assert c.settings.status == "invalid" and not c.titles_on()
        assert c.purge_titles_if_off() == 0 and "not purged" in caplog.text
        assert [e["data"].get("title") for e in store.iter_events() if e["type"] == "run.info"] == ["Kept title"]
        for change in ({"project_hash": HASH_B, "label": "Other"}, {"titles": False}):
            assert c._settings_command(change) == (503, {"error": "settings unreadable"})
        assert path.read_bytes() == b"{not json"  # never written over
        assert c._command(collector.Command("wipe", {"include_salt": True}))[0] == 200
        assert path.read_bytes() == b"{not json"  # nor by a salt-reset wipe
        path.write_bytes(good)  # the glitch passed (or the user fixed it): the next change reads it again
        assert c._settings_command({"project_hash": HASH_B, "label": "Other"})[0] == 200
        assert dict(st.load(path).labels) == {HASH_A: "Mine", HASH_B: "Other"} and st.load(path).titles


def test_a_missing_settings_file_is_still_the_defaults_and_purges_at_start(tmp_path):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    with store:
        store.append([da.started(R1, at(0)), da.info(R1, at(1), da.demo_desktop_id(1), title="Planted")])
        c = collector.Collector(store, {}, settings_path=tmp_path / st.SETTINGS_FILE)
        assert c.settings.status == "defaults" and c.purge_titles_if_off() == 1
        assert c._settings_command({"project_hash": HASH_A, "label": "First"})[0] == 200


def start_on_a_free_port(tmp_path, tc, tries=5):
    """Fix round 5: a free port is only free until someone binds it; the collector never falls back to another port, so
    a lost race exits with EXIT_PORT: pick another and start again (bounded)."""
    for _ in range(tries):
        port = tc.free_port()
        proc = a2.start_collector(tmp_path, "--start-wait", "0", port=port)  # 5.2 CH: a lost race: try another port
        if a2.wait_for(lambda: proc.poll() is not None or tc.health(port) == {"ok": True}, timeout=30)                 and proc.poll() is None:
            return proc, port
        a2.stop(proc)
        if proc.returncode != collector.EXIT_PORT:
            raise AssertionError(f"the collector did not start (exit {proc.returncode})")
    raise AssertionError("no free port after retries")


def test_the_collector_settings_route_is_signed_both_ways_and_writes_a_private_file(tmp_path):
    import test_agents_collector as tc
    proc, port = start_on_a_free_port(tmp_path, tc)
    try:
        key = tc.key_of(tmp_path)
        import urllib.error
        with pytest.raises(urllib.error.HTTPError) as refused:
            tc.call(port, None, "POST", "/settings", {"titles": True})
        assert refused.value.code == 401
        refused.value.close()
        with pytest.raises(urllib.error.HTTPError) as refused:
            tc.call(port, bytes(32), "POST", "/settings", {"titles": True})  # the wrong key
        assert refused.value.code == 401
        refused.value.close()
        status, body = tc.call(port, key, "POST", "/settings", {"project_hash": HASH_A, "label": "Orion"})
        assert (status, body) == (200, {"ok": True, "titles": False, "labels": 1, "hidden": 0, "purged": 0})
        with pytest.raises(urllib.error.HTTPError) as refused:
            tc.call(port, key, "POST", "/settings", {"project_hash": HASH_A, "label": "C:" + B + "x"})
        assert refused.value.code == 400
        refused.value.close()
        settings_file = tc.store_path(tmp_path).parent / st.SETTINGS_FILE
        winsec.check_private(settings_file)
        assert st.load(settings_file).labels == {HASH_A: "Orion"}
        tc.call(port, key, "POST", "/shutdown", {})
        out, _ = proc.communicate(timeout=20)
    finally:
        a2.stop(proc)
    log = (tc.store_path(tmp_path).parent / collector.LOG_FILE).read_text(encoding="utf-8")
    assert proc.returncode == 0 and "settings changed" in log
    for text in (log, out):
        assert "Orion" not in text and HASH_A not in text


def _run_once(tmp_path, tc):
    proc, port = start_on_a_free_port(tmp_path, tc)
    try:
        tc.call(port, tc.key_of(tmp_path), "POST", "/shutdown", {})
        proc.communicate(timeout=20)
    finally:
        a2.stop(proc)
    assert proc.returncode == 0


def _titles_in(path):
    with Store(path, Salt.load_or_create(path.parent)) as store:
        return [e["data"]["title"] for e in store.iter_events() if e["type"] == "run.info" and e["data"].get("title")]


def test_a_real_start_purges_planted_titles_unless_the_settings_file_is_unreadable(tmp_path):
    """Fix round 8: the collector's start runs purge_titles_if_off: with titles off (no file) a planted title goes; with
    an unreadable settings file, which may say titles on, it stays (and the file is left as it was)."""
    import test_agents_collector as tc
    _run_once(tmp_path, tc)  # makes the private folder, the salt, the secret and the store
    path = tc.store_path(tmp_path)
    with Store(path, Salt.load_or_create(path.parent)) as store:
        store.append([da.started(R1, at(0)), da.info(R1, at(1), da.demo_desktop_id(1), title="Planted one")])
    settings_file = path.parent / st.SETTINGS_FILE
    settings_file.write_bytes(b"{corrupt")
    _run_once(tmp_path, tc)
    assert _titles_in(path) == ["Planted one"] and settings_file.read_bytes() == b"{corrupt"
    settings_file.unlink()  # the user deleted it: the defaults (titles off)
    _run_once(tmp_path, tc)
    assert _titles_in(path) == []


# --- server.py: the signed settings route and the projects route ---------------------------------------------------------------
class FakeCollector:
    def __init__(self, answer=None):
        self.answer = answer or api.CollectorAnswer("ok", {"ok": True, "titles": True, "labels": 1, "purged": 0}, 200)
        self.changes = []

    def health(self):
        return api.CollectorAnswer("ok", {"ok": True}, 200)

    def settings(self, change):
        self.changes.append(change)
        return self.answer


def make_store(path, events=None):
    with Store(path, Salt.fixed()) as store:
        store.append(da.demo_events(NOW) if events is None else events)
    return path


def app_for(tmp_path, *, collector=None, settings=None, events=None):
    path = make_store(tmp_path / "agents" / "events.sqlite3", events)
    holder = {"settings": settings if settings is not None else da.demo_settings()}
    # the real A6 pricing (run classes, assumed models); billing.json from this test's folder (absent: the defaults)
    config = api.AgentsConfig(KEY, path, collector, stream_poll_s=0.05, local_tz=timezone.utc,
                              load_agents_settings=lambda: holder["settings"],
                              **api.a6_pricing(billing_path=tmp_path / "billing.json"))
    return make_app(agents=config, clock=lambda: NOW), holder


def signed(client, method, path, body=None, key=KEY):
    raw = b"" if body is None else json.dumps(body).encode()
    auth = api.sign_api_request(key, method, path, raw)
    headers = {"X-MC-Auth": auth}
    if body is not None:
        headers["Content-Type"] = "application/json"
    response = client.request(method, path, content=raw if body is not None else None, headers=headers)
    response.verified = api.verify_api_response(key, auth, response.status_code, response.content,
                                                response.headers.get("X-MC-Auth-Response"))
    return response


def test_a_secret_found_after_start_serves_labels_from_the_file_next_to_the_store(tmp_path, monkeypatch):
    """Fix round 1 and 7: server.py builds its AgentsView once, from the config it had at start. With the app secret
    missing then, the view must still be wired to the settings file (next to the store, where the collector writes it)
    and to pricing, so that once the secret appears a rename shows."""
    from core.agents import channel
    monkeypatch.setattr(api, "REFRESH_MIN_S", 0.0)  # each request refreshes (and reads the settings file)
    env = {"LOCALAPPDATA": str(tmp_path)}
    config = api.config_from_environment(env, check=lambda p: None)
    assert config.key is None and config.retry is not None
    assert config.load_agents_settings is not None and config.pricer is not None and config.assumed is not None
    config.store_path.parent.mkdir(parents=True)
    make_store(config.store_path)
    app = make_app(agents=config, clock=lambda: NOW)
    key = bytes.fromhex("cd" * 32)
    (tmp_path / "MissionControl" / channel.SECRET_FILE).write_text("cd" * 32, encoding="ascii")
    config.retry.mono = lambda: 1e12  # the throttle has passed
    settings_file = config.store_path.parent / st.SETTINGS_FILE
    with TestClient(app) as client:
        before = signed(client, "GET", "/api/agents/live?privacy=off", key=key)
        assert before.status_code == 200 and before.verified and "Fresh Name" not in before.text
        st.save(settings_file, st.AgentsSettings({da.DEMO_HASHES[0]: "Fresh Name"}, False, "file"))  # the rename
        after = signed(client, "GET", "/api/agents/live?privacy=off", key=key)
    assert after.status_code == 200 and "Fresh Name" in after.text


def test_the_settings_route_forwards_one_change_and_answers_signed(tmp_path):
    (tmp_path / "agents").mkdir()
    fake = FakeCollector()
    app, _ = app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        response = signed(client, "POST", "/api/agents/settings", {"project_hash": HASH_A, "label": "Orion"})
        assert response.status_code == 200 and response.verified
        assert response.json() == {"ok": True, "titles": True, "labels": 1, "hidden": None, "purged": 0}
        assert fake.changes == [{"project_hash": HASH_A, "label": "Orion"}]


@pytest.mark.parametrize("body", [{}, {"titles": "yes"}, {"label": "x"}, {"project_hash": HASH_A, "label": 3},
                                  {"titles": True, "project_hash": HASH_A, "label": None}, [], "x"])
def test_the_settings_route_refuses_a_bad_shape_without_calling_the_collector(tmp_path, body):
    (tmp_path / "agents").mkdir()
    fake = FakeCollector()
    app, _ = app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        response = signed(client, "POST", "/api/agents/settings", body)
        assert response.status_code == 400 and response.verified and fake.changes == []


def test_the_settings_route_needs_a_signature(tmp_path):
    (tmp_path / "agents").mkdir()
    fake = FakeCollector()
    app, _ = app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        unsigned = client.post("/api/agents/settings", json={"titles": True})
        wrong = signed(client, "POST", "/api/agents/settings", {"titles": True}, key=bytes(32))
        assert unsigned.status_code == 401 and wrong.status_code == 401 and fake.changes == []
        assert "X-MC-Auth-Response" not in unsigned.headers


@pytest.mark.parametrize("answer, status, code", [
    (api.CollectorAnswer("down"), 503, "collector down"),
    (api.CollectorAnswer("error", {"error": "invalid label"}, 400), 400, "invalid label"),
    (api.CollectorAnswer("error", {"error": "invalid request"}, 400), 400, "invalid request"),  # fix round 6: distinct
    (api.CollectorAnswer("error", {"error": "settings unreadable"}, 503), 503, "settings unreadable"),  # fix round 2
    (api.CollectorAnswer("error", {"error": "no settings file"}, 503), 502, "collector refused"),
    (api.CollectorAnswer("error", {"error": "settings not saved"}, 500), 502, "collector refused"),
    (api.CollectorAnswer("unverified"), 502, "collector unverified"),
    (api.CollectorAnswer("ok", {"ok": False}, 200), 502, "collector unverified"),
])
def test_the_settings_route_maps_every_collector_refusal(tmp_path, answer, status, code):
    (tmp_path / "agents").mkdir()
    app, _ = app_for(tmp_path, collector=FakeCollector(answer))
    with TestClient(app) as client:
        response = signed(client, "POST", "/api/agents/settings", {"titles": False})
        assert response.status_code == status and response.verified
        assert response.json()["detail"]["error"] == code


def test_no_collector_is_503(tmp_path):
    (tmp_path / "agents").mkdir()
    app, _ = app_for(tmp_path, collector=None)
    with TestClient(app) as client:
        assert signed(client, "POST", "/api/agents/settings", {"titles": False}).status_code == 503


def runs_of(live):
    out = []

    def walk(nodes):
        for n in nodes:
            out.append(n)
            walk(n["children"])
    for g in live["groups"]:
        walk(g["runs"])
    return out


def test_a_label_change_shows_on_the_next_answer_without_touching_the_store(tmp_path):
    (tmp_path / "agents").mkdir()
    fake = FakeCollector()
    app, holder = app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        before = signed(client, "GET", "/api/agents/live?privacy=off").json()
        assert {r["project"] for r in runs_of(before)} >= set(da.DEMO_PROJECTS[:2])
        holder["settings"] = st.with_label(holder["settings"], da.DEMO_HASHES[0], "Renamed")  # what the collector wrote
        signed(client, "POST", "/api/agents/settings", {"project_hash": da.DEMO_HASHES[0], "label": "Renamed"})
        after = signed(client, "GET", "/api/agents/live?privacy=off").json()
        named = {r["project_hash"]: r["project"] for r in runs_of(after) if r["project_hash"]}
        assert named[da.DEMO_HASHES[0]] == "Renamed" and named[da.DEMO_HASHES[1]] == da.DEMO_PROJECTS[1]


def test_masking_at_all_three_levels(tmp_path):
    (tmp_path / "agents").mkdir()
    app, _ = app_for(tmp_path)
    with TestClient(app) as client:
        off = signed(client, "GET", "/api/agents/live?privacy=off").json()
        semi = signed(client, "GET", "/api/agents/live?privacy=semi").json()
        full = signed(client, "GET", "/api/agents/live?privacy=full").json()
        runs = runs_of(off)
        assert any(r["title"] == da.DEMO_TITLES[0] for r in runs) and any(r["project"] == "#9f8e7d"
                                                                           for r in off["older"])
        assert all(r["project_hash"] is None or st.valid_project_hash(r["project_hash"]) for r in runs)
        for answer in (semi, full):
            text = json.dumps(answer)
            for secret in da.DEMO_PRIVATE + da.DEMO_HASHES + ("#9f8e7d", "#a1b2c3"):
                assert secret not in text
            assert all(r["project"] is None and r["title"] is None and r["project_hash"] is None
                       for r in runs_of(answer) + answer["older"])
            assert any(r["project_masked"] for r in runs_of(answer))
        assert all(r["model"] is None and r["run_class"] is None for r in runs_of(full))
        assert any(r["run_class"] == "orchestrator" for r in runs_of(semi))  # the class is not a name
        for level in ("off", "semi", "full"):
            attention = signed(client, "GET", f"/api/agents/attention?privacy={level}").json()
            text = json.dumps(attention)
            assert (da.DEMO_PROJECTS[1] in text) == (level == "off")


def test_a_title_is_served_only_while_the_opt_in_is_on(tmp_path):
    for titles in (True, False):
        folder = tmp_path / str(titles)
        (folder / "agents").mkdir(parents=True)
        app, _ = app_for(folder, settings=st.AgentsSettings(dict(da.DEMO_LABELS), titles, "file"))
        with TestClient(app) as client:
            live = signed(client, "GET", "/api/agents/live?privacy=off").json()
            served = {r["title"] for r in runs_of(live) + live["older"]} - {None}
            attention = json.dumps(signed(client, "GET", "/api/agents/attention?privacy=off").json())
        assert served == ({da.DEMO_TITLES[0], da.DEMO_TITLES[1], da.DEMO_TITLES[2]} if titles else set())
        if not titles:
            assert not any(t in attention for t in da.DEMO_TITLES)  # the store still holds them: never served while off


def test_a_title_without_its_content_level_is_never_served():
    good = da.info(R1, at(0), da.demo_desktop_id(1), title="Kept")
    assert api._event_title(good) == "Kept"
    bad = json.loads(json.dumps(good))
    bad["content_level"] = "none"
    assert api._event_title(bad) is None
    dirty = json.loads(json.dumps(good))
    dirty["data"]["title"] = "two  spaces\tand a tab"
    assert api._event_title(dirty) is None  # not what an adapter writes (clean_title is idempotent on that)
    assert api._event_title({"content_level": "opt-in:title", "data": {"title": 5}}) is None
    # a planted opt-in level that names another field (only the field list check refuses it)
    assert api._event_title({"content_level": "opt-in:prompt", "data": {"title": "Kept"}}) is None
    assert api._event_title({"content_level": "opt-in:titles", "data": {"title": "Kept"}}) is None


def test_a_planted_label_text_or_hash_is_never_served():
    settings = st.AgentsSettings({HASH_A: "bad/label"})
    assert api._project_text(HASH_A, settings) == "#aaaaaa"  # the label fails the rule: the short hash instead
    assert api._project_text("l:Mine", settings) == "Mine"
    for planted in ("C:" + B + "x", "h:XYZ", "", None, 5, "l:bad/label"):
        assert api._project_text(planted, settings) is None


def test_the_projects_route_lists_hashes_names_and_runs_at_privacy_off_only(tmp_path):
    (tmp_path / "agents").mkdir()
    settings = st.with_label(da.demo_settings(), HASH_B, "Unused")  # a label for a project with no runs yet
    app, _ = app_for(tmp_path, settings=settings)
    with TestClient(app) as client:
        off = signed(client, "GET", "/api/agents/projects?privacy=off")
        assert off.status_code == 200 and off.verified
        body = off.json()
        by_hash = {p["project_hash"]: p for p in body["projects"]}
        assert set(by_hash) >= set(da.DEMO_HASHES) | {da.DEMO_UNNAMED, HASH_B}
        assert by_hash[da.DEMO_HASHES[0]]["label"] == da.DEMO_PROJECTS[0] and by_hash[da.DEMO_HASHES[0]]["runs"] >= 3
        assert by_hash[da.DEMO_UNNAMED]["label"] is None and by_hash[da.DEMO_UNNAMED]["name"] == "#9f8e7d"
        assert by_hash[HASH_B]["runs"] == 0 and body["titles"] is True and body["masked"] is False
        for level in ("semi", "full"):
            masked = signed(client, "GET", f"/api/agents/projects?privacy={level}").json()
            assert masked["projects"] == [] and masked["masked"] is True
            assert not any(s in json.dumps(masked) for s in da.DEMO_PROJECTS + da.DEMO_HASHES)
        unsigned = client.get("/api/agents/projects?privacy=off")
        assert unsigned.status_code == 401


def test_a_subagent_inherits_its_parents_project(tmp_path):
    (tmp_path / "agents").mkdir()
    app, _ = app_for(tmp_path)
    with TestClient(app) as client:
        live = signed(client, "GET", "/api/agents/live?privacy=off").json()
        sub = next(r for r in runs_of(live) if r["link"] == "subagent" and r["kind"] == "claude-code")
        assert sub["project"] == da.DEMO_PROJECTS[0] and sub["project_hash"] == da.DEMO_HASHES[0]


def test_an_antigravity_run_has_its_class_and_assumed_model(tmp_path):
    (tmp_path / "agents").mkdir()
    app, _ = app_for(tmp_path)
    with TestClient(app) as client:
        live = signed(client, "GET", "/api/agents/live?privacy=off").json()
        gem = [r for r in runs_of(live) if r["kind"] == "antigravity"]
        assert {r["run_class"] for r in gem} <= set(api.RUN_CLASSES) and gem
        assert all(r["assumed_model"] and r["assumed_basis"] in api.ASSUMED_BASES for r in gem)
        claude = [r for r in runs_of(live) if r["kind"] == "claude-code"]
        assert all(r["run_class"] is None and r["assumed_model"] is None for r in claude)


# --- 6. stale ---------------------------------------------------------------------------------------------------------------
def snapshot(events, seconds):
    return pj.StatusTracker().feed(events).snapshot(moment(seconds), relevant_only=True)


def test_stale_starts_strictly_after_stale_idle_s():
    events = [da.started(R1, at(0)), da.status(R1, at(0), "idle")]
    exactly = snapshot(events, pj.STALE_IDLE_S)[R1]
    after = snapshot(events, pj.STALE_IDLE_S + 0.001)[R1]
    under = snapshot(events, pj.STALE_IDLE_S - 1)[R1]
    assert (under.stale, exactly.stale, after.stale) == (False, False, True)
    assert after.status == "idle"  # stale is not ended
    assert pj.live_board(snapshot(events, pj.STALE_IDLE_S + 1)) == []
    assert [r.run_id for r in pj.older_idle(snapshot(events, pj.STALE_IDLE_S + 1))] == [R1]


def test_any_activity_revives_a_stale_run():
    events = [da.started(R1, at(0)), da.status(R1, at(0), "idle")]
    later = pj.STALE_IDLE_S + 600
    revived = events + [da.usage(R1, at(later - 5), 1)]
    row = snapshot(revived, later)[R1]
    assert not row.stale and row.status == "working"  # newer activity overtakes the old idle
    idle_again = revived + [da.turn_ended(R1, at(later - 4))]
    row = snapshot(idle_again, later)[R1]
    assert not row.stale and row.status == "idle"


def test_only_idle_goes_stale_never_waiting_or_working():
    for value in ("working", "waiting_input", "waiting_approval"):
        events = [da.started(R1, at(0)), da.status(R1, at(0), value, "input needed" if value == "waiting_input" else None)]
        row = snapshot(events, pj.STALE_IDLE_S * 3)[R1]
        assert not row.stale and row.status == value


def test_a_stale_parent_shows_with_its_live_child_and_is_not_counted():
    child = da.run_id("claude-code", 101, "agent01")
    events = [da.started(R1, at(0)), da.status(R1, at(0), "idle"),
              da.started(child, at(pj.STALE_IDLE_S + 10), parent=R1, link="subagent"),
              da.status(child, at(pj.STALE_IDLE_S + 10), "working")]
    rows = snapshot(events, pj.STALE_IDLE_S + 20)
    board = pj.live_board(rows)
    assert len(board) == 1 and board[0]["runs"][0]["run_id"] == R1 and board[0]["runs"][0]["stale"] is True
    assert [c["run_id"] for c in board[0]["runs"][0]["children"]] == [child]
    assert pj.older_idle(rows) == []


def test_attention_is_never_hidden_by_the_stale_rule():
    events = [da.started(R1, at(0)), da.status(R1, at(0), "waiting_input", "input needed")]
    rows = snapshot(events, pj.STALE_IDLE_S * 4)
    assert [i["run_id"] for i in pj.needs_attention(rows, moment(pj.STALE_IDLE_S * 4))] == [R1]


def test_the_live_answer_counts_and_lists_older_idle_runs(tmp_path):
    (tmp_path / "agents").mkdir()
    app, _ = app_for(tmp_path)
    with TestClient(app) as client:
        live = signed(client, "GET", "/api/agents/live?privacy=off").json()
        assert live["counts"]["older_idle"] == len(live["older"]) == 2 and live["stale_after_s"] == pj.STALE_IDLE_S
        assert all(r["stale"] and r["status"] == "idle" for r in live["older"])
        assert not any(r["stale"] for r in runs_of(live))
        assert live["older"][0]["seconds_in_status"] < live["older"][1]["seconds_in_status"]  # most recent first


# --- 7. "Idle while working" ------------------------------------------------------------------------------------------------
def test_idle_while_working_repro_an_old_registry_idle_loses_to_newer_activity():
    """The bug: a desktop session's registry file said idle (written before the session's next turn) and nothing updated
    it, while the transcript kept growing; the observed idle outranked the activity, so the widget said Idle."""
    events = [da.started(R1, at(0)), da.turn_ended(R1, at(1)), da.status(R1, at(2), "idle"), da.usage(R1, at(30), 1),
              da.usage(R1, at(50), 2)]
    row = snapshot(events, 60)[R1]
    assert (row.status, row.source) == ("working", "transcript")
    assert row.since == at(30)  # working since the turn began (the first activity after the turn ended), not the last record
    no_turn_end = [da.started(R1, at(0)), da.status(R1, at(2), "idle"), da.usage(R1, at(30), 1)]
    assert snapshot(no_turn_end, 40)[R1].since == at(2)  # busy since the start: never earlier than the idle it overrides
    ended = events + [da.turn_ended(R1, at(55))]
    assert (snapshot(ended, 60)[R1].status, snapshot(ended, 60)[R1].source) == ("idle", "observed")
    quiet = snapshot(events, 50 + pj.ACTIVE_WINDOW_S + 1)[R1]
    assert (quiet.status, quiet.source) == ("idle", "observed")  # the activity went quiet: the observation stands
    newer_idle = events + [da.status(R1, at(55), "idle")]
    assert (snapshot(newer_idle, 60)[R1].status, snapshot(newer_idle, 60)[R1].source) == ("idle", "observed")


def test_only_a_registry_idle_gives_way_to_newer_activity():
    """Fix round: a hook's idle (Stop) is never overridden. A PostToolUse that arrives just after a Stop is held by
    hook_ingest, but its tool.ended is still stored 1 ms later; that must not turn the run back to Working."""
    hook_idle = da.status(R1, at(2), "idle")
    hook_idle["source"]["kind"] = "claude.hook"
    events = [da.started(R1, at(0)), da.turn_ended(R1, at(1)), hook_idle, da.usage(R1, at(3), 1)]
    assert (snapshot(events, 10)[R1].status, snapshot(events, 10)[R1].source) == ("idle", "observed")
    registry = [da.started(R1, at(0)), da.turn_ended(R1, at(1)), da.status(R1, at(2), "idle"), da.usage(R1, at(3), 1)]
    assert snapshot(registry, 10)[R1].status == "working"


def test_a_transcript_rename_is_not_activity():
    """Review R1: with titles on, renaming an idle session (a custom-title line) never makes it working, and never revives
    a stale one."""
    events = [da.started(R1, at(0)), da.turn_ended(R1, at(1)), da.status(R1, at(2), "idle"),
              da.title_event(R1, at(30), "Renamed", kind="claude-code", source="custom-title")]
    assert (snapshot(events, 40)[R1].status, snapshot(events, 40)[R1].source) == ("idle", "observed")
    late = events[:3] + [da.title_event(R1, at(pj.STALE_IDLE_S + 100), "Renamed", kind="claude-code",
                                        source="custom-title")]
    assert snapshot(late, pj.STALE_IDLE_S + 110)[R1].stale is True


def test_a_turn_ended_at_the_same_moment_as_activity_wins():
    events = [da.status(R1, at(0), "idle"), da.usage(R1, at(30), 1), da.turn_ended(R1, at(30))]
    assert snapshot(events, 40)[R1].status == "idle"


# --- 3. the --refold backfill ---------------------------------------------------------------------------------------------
def worktree_tree(root: Path) -> Path:
    cwd = "C:" + B + "synthetic" + B + "project" + B + ".claude" + B + "worktrees" + B + "CANARYwt"
    records = [fx.envelope("user", 1, 1, cwd=cwd, message={"role": "user", "content": fx.SYNTH_TEXT}),
               fx.assistant(2, 2, "msg_01XFDUDYJgAACzvnptvVoYEL", stop="end_turn")]
    for r in records:
        r["cwd"] = cwd
    fx.write_jsonl(fx.main_path(root), records)
    return root


def test_refold_rewrites_old_project_hashes_in_place_and_bumps_the_generation(tmp_path):
    home = worktree_tree(tmp_path / "claude")
    salt = Salt.fixed()
    path = tmp_path / "events.sqlite3"
    with Store(path, salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt), store, force_flush=True)
        started = next(e for e in store.iter_events() if e["type"] == "run.started")
        folded = started["data"]["project_label"]
        assert folded == salt.hash(projects.project_key("C:" + B + "synthetic" + B + "project"))
        old = salt.hash("C:" + B + "synthetic" + B + "project" + B + ".claude" + B + "worktrees" + B + "CANARYwt")
        store._conn.execute("UPDATE events SET body = json_set(body, '$.data.project_label', ?) WHERE type = 'run.started'",
                            (old,))  # what adapter 1.2.0 stored
        seq_before = [r[0] for r in store._conn.execute("SELECT seq FROM events ORDER BY seq")]
        gen = store.rewrite_gen()
        dry = bf.refold(store, home, salt, dry_run=True)
        assert dry["to_refold"] == 1 and dry["refolded"] == 0 and store.rewrite_gen() == gen
        counts = bf.refold(store, home, salt, dry_run=False)
        assert counts["refolded"] == 1 and store.rewrite_gen() == gen + 1
        assert next(e for e in store.iter_events() if e["type"] == "run.started")["data"]["project_label"] == folded
        assert [r[0] for r in store._conn.execute("SELECT seq FROM events ORDER BY seq")] == seq_before
        again = bf.refold(store, home, salt, dry_run=False)
        assert again["to_refold"] == 0 and again["unchanged"] == 1 and store.rewrite_gen() == gen + 1
    assert b"CANARYwt" not in b"".join(p.read_bytes() for p in tmp_path.glob("events.sqlite3*"))


def test_refold_never_inserts_a_run_the_store_does_not_hold(tmp_path):
    home = worktree_tree(tmp_path / "claude")
    salt = Salt.fixed()
    with Store(tmp_path / "events.sqlite3", salt) as store:
        counts = bf.refold(store, home, salt, dry_run=False)
        assert counts["not_in_store"] == 1 and counts["refolded"] == 0 and store.count() == 0


# --- the hard limit: no path, URI or worktree name in the store or the logs, through every adapter ------------------------------
def test_worktree_names_and_paths_never_reach_the_store_or_logs(tmp_path, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(agm, "DB_ONLY_GRACE_S", 0, raising=False)
    salt = Salt.fixed()
    home = worktree_tree(tmp_path / "claude")
    a2.write_desktop(tmp_path / "cdata", 1, fx.SESSION)
    root = ag_tree(tmp_path / "ag", "file:///c:/synthetic/project/.claude/worktrees/CANARYwt", title="CANARYwt title")
    path = tmp_path / "events.sqlite3"
    with Store(path, salt) as store:
        ingest_once(ClaudeTranscriptAdapter(home, salt, titles=lambda: True), store, force_flush=True)
        ingest_once(di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW, wall=lambda: 4e9,
                                                 titles=lambda: False), store)
        ag_ingest(root, salt, store)  # titles off: the DB title is never read
        assert store.count() > 0
    raw = b"".join(p.read_bytes() for p in tmp_path.glob("events.sqlite3*"))
    for marker in ("CANARYwt", "worktrees", "synthetic\\project", "synthetic/project", "file:", a2.TITLE):
        assert marker.encode() not in raw and marker not in caplog.text


# --- gaps the a3b mutants found ------------------------------------------------------------------------------------------
def test_a_purged_antigravity_title_comes_back_when_titles_are_turned_on_again(tmp_path, monkeypatch):
    monkeypatch.setattr(agm, "DB_ONLY_GRACE_S", 0, raising=False)
    salt = Salt.fixed()
    root = ag_tree(tmp_path / "ag", "file:///c:/Users/Someone/Proj", title="Synthetic star map")
    flag = {"on": True}
    conv1 = agm.run_id_of(ag.CONV1)

    def titles(store):  # the parent's (the child row holds the fixture's canary text, redacted)
        return [e["data"]["title"] for e in store.iter_events() if e["type"] == "run.title" and e["run_id"] == conv1]
    s = agm.AntigravitySummariesAdapter(root, salt, clock=lambda: NOW, titles=lambda: flag["on"])
    with Store(tmp_path / "events.sqlite3", salt) as store:
        ingest_once(s, store)
        assert titles(store) == ["Synthetic star map"]
        flag["on"] = False
        assert collector.purge_titles(store) >= 1
        ingest_once(s, store)
        assert not [e for e in store.iter_events() if e["type"] == "run.title"]  # off: none read, none stored
        flag["on"] = True
        ingest_once(s, store)  # the state cursor never remembers a run.title: it is yielded again
        assert titles(store) == ["Synthetic star map"]


@pytest.mark.parametrize("poll_while_off", [True, False], ids=["a poll while off", "no poll while off"])
def test_titles_turned_off_then_on_again_come_back_from_every_db_source(tmp_path, monkeypatch, poll_while_off):
    """The purge rewrites a titled run.info in place (same event id) and deletes run.title rows; turning titles on again,
    with or without a poll in between, must bring both the desktop and the Antigravity titles back."""
    monkeypatch.setattr(agm, "DB_ONLY_GRACE_S", 0, raising=False)
    salt = Salt.fixed()
    a2.write_desktop(tmp_path / "cdata", 1, fx.SESSION)
    root = ag_tree(tmp_path / "ag", "file:///c:/Users/Someone/Proj", title="Synthetic star map")
    holder = {}
    on = lambda: holder["c"].titles_on()  # noqa: E731 - what the real collector wires in
    desk = di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW, wall=lambda: 4e9, titles=on)
    summ = agm.AntigravitySummariesAdapter(root, salt, clock=lambda: NOW, titles=on)
    path = tmp_path / st.SETTINGS_FILE
    with Store(tmp_path / "events.sqlite3", salt) as store:
        c = holder["c"] = collector.Collector(store, {"claude.desktop-index": desk, "antigravity.summaries": summ},
                                              settings_path=path, settings=st.DEFAULTS)
        conv1 = agm.run_id_of(ag.CONV1)

        def titles():
            desktop = [e["data"].get("title") for e in store.iter_events() if e["type"] == "run.info"]
            db = [e["data"]["title"] for e in store.iter_events() if e["type"] == "run.title" and e["run_id"] == conv1]
            return [t for t in desktop if t], db

        def poll():  # through the collector's own store path (strip while off, restore while on)
            for adapter in (desk, summ):
                for batch in adapter.poll(store.get_cursor):
                    c._store_batch(batch)

        assert c._settings_command({"titles": True})[0] == 200
        poll()
        assert titles() == ([a2.TITLE], ["Synthetic star map"])
        assert c._settings_command({"titles": False})[1]["purged"] >= 2
        assert titles() == ([], [])
        if poll_while_off:
            poll()
            assert titles() == ([], [])
        gen = store.rewrite_gen()
        assert c._settings_command({"titles": True})[0] == 200
        poll()
        assert titles() == ([a2.TITLE], ["Synthetic star map"])
        assert store.rewrite_gen() > gen  # a fill-in in place: readers by seq rebuild
        stored = [e for e in store.iter_events() if e["type"] == "run.info" and e["data"].get("title")]
        assert all(e["content_level"] == schema.TITLE_LEVEL for e in stored)


def test_restoring_a_title_never_overwrites_one_or_touches_another_run(tmp_path):
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        kept = da.info(R1, at(0), da.demo_desktop_id(1), title="Kept")
        store.append([kept])
        other = json.loads(json.dumps(kept))
        other["data"]["title"] = "Other"
        assert collector.restore_titles(store, [other]) == 0  # a stored title is never changed
        assert collector.purge_titles(store) == 1
        moved = json.loads(json.dumps(kept))
        moved["run_id"] = da.run_id("claude-code", 99)
        gen = store.rewrite_gen()
        assert collector.restore_titles(store, [moved]) == 0 and store.rewrite_gen() == gen  # not that run's row
        assert collector.restore_titles(store, [kept]) == 1 and store.rewrite_gen() > gen
        (info,) = [e for e in store.iter_events() if e["type"] == "run.info"]
        assert info["data"]["title"] == "Kept" and info["content_level"] == schema.TITLE_LEVEL
        assert collector.restore_titles(store, [kept]) == 0  # once


def test_the_live_answer_shows_a_kept_stale_parent_but_never_counts_it(tmp_path):
    (tmp_path / "agents").mkdir()
    parent, child = da.run_id("claude-code", 201), da.run_id("claude-code", 201, "agent01")
    events = [da.started(parent, at(-pj.STALE_IDLE_S - 600), project=HASH_A),
              da.status(parent, at(-pj.STALE_IDLE_S - 600), "idle"),
              da.started(child, at(-60), parent=parent, link="subagent"), da.status(child, at(-60), "working")]
    app, _ = app_for(tmp_path, events=events, settings=st.AgentsSettings({HASH_A: "Kept"}, False, "file"))
    with TestClient(app) as client:
        live = signed(client, "GET", "/api/agents/live?privacy=off").json()
    top = live["groups"][0]["runs"][0]
    assert top["stale"] is True and top["children"][0]["stale"] is False
    assert live["counts"] == {"working": 1, "waiting": 0, "idle": 0, "older_idle": 0} and live["older"] == []


def test_a_settings_change_marks_the_status_snapshot_for_its_next_quick_refresh(tmp_path):
    # A Seen pressed on the Agents page reaches the status counts (the editor panel's Your turn) within SNAPSHOT_MIN_S,
    # not only at the SNAPSHOT_MAX_S refresh; a refused change marks nothing.
    c, _path = a_collector(tmp_path)
    with c.store:
        c._dirty = False
        assert c._settings_command({"project_hash": HASH_A, "label": "Orion"})[0] == 200
        assert c._dirty
        c._dirty = False
        assert c._settings_command({"nonsense": 1})[0] == 400
        assert not c._dirty
