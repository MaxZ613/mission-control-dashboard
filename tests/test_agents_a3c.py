"""Stage 3 A3c: folder-name suggestions (memory only, privacy off only), the transcript start pass, the /suggestions route
and its forwarding in server.py, the hidden list in the agents settings file, and the new projects fields.
Synthetic data only; every path is under the test's own temp folder, and the one collector process started here runs on a
temp tree with its own LOCALAPPDATA (agents_a2_fixtures)."""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agents_a2_fixtures as a2
import agents_antigravity_fixtures as ag
import agents_fixtures as fx
import pytest
from fastapi.testclient import TestClient
from helpers import make_app

from core.agents import agents_settings as st
from core.agents import api, collector, projects, suggestions as sg
from core.agents.adapters import _fileio
from core.agents.adapters import antigravity as agm
from core.agents.adapters import claude_desktop_index as di
from core.agents.adapters import claude_transcript as ct
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

KEY = bytes(range(32))
NOW = datetime(2026, 11, 17, 15, 0, tzinfo=timezone.utc)
B = "\\"
HASH_A, HASH_B, HASH_C = "h:" + "a" * 16, "h:" + "b" * 16, "h:" + "c" * 16
SECRET_SEGMENT = "sk" "-ant-api03-" + "Zq7" * 8  # secret-shaped (redaction's key rule)


@pytest.fixture(autouse=True)
def temp_homes(tmp_path, monkeypatch):
    """Every home-like variable points into this test's temp folder (never the real profile)."""
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "home" / name.lower()))
    return tmp_path


def win(*parts: str) -> str:
    return B.join(parts)


# --- 1. what a folder suggests (pure text) ----------------------------------------------------------------------------------
@pytest.mark.parametrize("path, name", [
    (win("C:", "Users", "alice", "Projects", "Dashboard Project"), "Dashboard Project"),
    (win("c:", "work", "Dashboard Project", ".claude", "worktrees", "fix-x"), "Dashboard Project"),  # the fold
    (win("C:", "work", "Dashboard Project", ".CLAUDE", "Worktrees", "fix-x", "deep", "er"), "Dashboard Project"),
    ("C:/work/demo-notes/", "demo-notes"),
    ("/srv/code/demo-notes", "demo-notes"),
    ("/home/someone/code/v1.2_beta-3", "v1.2_beta-3"),
    (B * 2 + win("server", "share", "Team Repo"), "Team Repo"),
    (B * 2 + win("server", "share", "Team Repo", ".claude", "worktrees", "w1"), "Team Repo"),
    (win("C:", "Users", "alice", SECRET_SEGMENT, "Dashboard Project"), "Dashboard Project"),  # only the last segment
    (win("C:", "x", ".claude", "worktrees"), "worktrees"),  # no worktree name after it: not a side session
])
def test_a_folder_suggests_the_last_segment_of_its_folded_root(path, name):
    assert sg.derive(path) == name


@pytest.mark.parametrize("path", [
    "C:" + B, "C:", "/", B * 2 + win("server", "share"), B * 2 + win("server", "share", ""),  # roots: no folder of its own
    win("C:", "Users", "alice"), win("c:", "USERS", "Alice", ""), "/home/someone", "/Users/someone",  # a home: a user name
    win("C:", "work", "név"), win("C:", "work", "a;b"), win("C:", "work", "x" * 41), win("C:", "work", " "),
    win("C:", "work", " padded"), win("C:", "work", "trailing "),  # clean_label would strip it: not the folder's name
    win("C:", "work", SECRET_SEGMENT), win("C:", "work", "9f3a7c1e5b2d8f604a1c" "3e5b7d9f0a2c4e6b8d1f"),  # secret-shaped
    "relative" + B + "x", B + "rooted", "C:drive-relative", win("C:", "a", "..", "b"), win("C:", "a\x00b"),
    win("C:", "zw\u200bsp"), "", None, 5, ["C:" + B + "x"],
    # review R2: homes at any depth, UNC, WSL, the long-path prefix, old Windows
    B * 2 + win("srv", "users$", "alice"), B * 2 + win("wsl$", "Ubuntu", "home", "alice"), "/mnt/c/Users/someone",
    B * 2 + win("?", "C:", "Users", "alice"), win("C:", "Documents and Settings", "alice"), "/var/home/someone",
    # review R3: a worktree directly under a share or drive root is not folded: its own name is no project name
    B * 2 + win("srv", "share", ".claude", "worktrees", "side-a"), win("C:", ".claude", "worktrees", "side-b"),
])
def test_roots_homes_unclean_or_secret_shaped_names_suggest_nothing(path):
    assert sg.derive(path) is None


@pytest.mark.parametrize("path", [
    win("C:", "Users", "alice", "Projects", "Dashboard Project"),
    win("C:", "work", "Dashboard Project", ".claude", "worktrees", "fix-x"),
    "/srv/code/demo-notes", B * 2 + win("server", "share", "Team Repo", ".claude", "worktrees", "w1", "x"),
])
def test_a_suggestion_names_exactly_the_folder_the_project_hash_is_made_from(path):
    key = projects.project_key(path)
    name = sg.derive(path)
    assert key is not None and name is not None
    last = key.rstrip("/" + B).replace("/", B).split(B)[-1]
    assert last == (name.casefold() if B in key else name)


def test_derivation_never_touches_the_file_system(monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("the file system was touched")

    for name in ("stat", "lstat", "scandir", "listdir", "open", "readlink"):
        monkeypatch.setattr(os, name, refuse)
    monkeypatch.setattr(Path, "resolve", refuse)
    assert sg.derive(win("C:", "work", "Dashboard Project")) == "Dashboard Project"


# --- 2. the book (memory only, bounded) -------------------------------------------------------------------------------------
def test_the_book_is_bounded_and_drops_the_oldest_first():
    book = sg.SuggestionBook(cap=3)
    for n in range(5):
        book.note(f"h:{n:016x}", win("C:", "w", f"p{n}"))
    assert book.answer("off") == {f"h:{n:016x}": f"p{n}" for n in (2, 3, 4)} and book.stats["evicted"] == 2
    book.note("h:" + "2".zfill(16), win("C:", "w", "renamed"))  # noted again: newest, kept
    book.note("h:" + "5".zfill(16), win("C:", "w", "p5"))
    assert list(book.answer("off")) == ["h:" + f"{n:016x}" for n in (4, 2, 5)]
    assert len(book) == 3


@pytest.mark.parametrize("privacy", ["semi", "full", None, "OFF", "", "off ", 0])
def test_the_book_answers_nothing_unless_privacy_is_off(privacy):
    book = sg.SuggestionBook()
    book.note(HASH_A, win("C:", "w", "Zebra Atlas"))
    assert book.answer(privacy) == {}
    assert book.answer("off") == {HASH_A: "Zebra Atlas"}


def test_the_book_ignores_a_bad_hash_counts_an_unclean_folder_and_caps_its_answer(monkeypatch):
    book = sg.SuggestionBook(cap=sg.MAX_ENTRIES)
    book.note("not-a-hash", win("C:", "w", "x"))
    book.note(HASH_A, "/home/someone")
    assert book.answer("off") == {} and book.stats["unclean"] == 1
    monkeypatch.setattr(sg, "MAX_ANSWER", 2)
    for n in range(4):
        book.note(f"h:{n:016x}", win("C:", "w", f"p{n}"))
    assert book.answer("off") == {f"h:{n:016x}": f"p{n}" for n in (2, 3)}
    book.clear()
    assert book.answer("off") == {} and len(book) == 0


def test_an_answer_stays_well_under_the_channel_clients_read_limit():
    book = sg.SuggestionBook()
    for n in range(sg.MAX_ENTRIES + 50):
        book.note(f"h:{n:016x}", win("C:", "w", f"{n:04d}" + "x" * 36))  # 40 characters, the longest a label may be
    body = json.dumps({"ok": True, "suggestions": book.answer("off")}, separators=(",", ":"), sort_keys=True)
    assert len(book.answer("off")) == sg.MAX_ANSWER and len(body.encode()) < 65536


# --- 3. the adapters feed the book; nothing reaches an event ----------------------------------------------------------------
def tree_with_cwd(root: Path, cwd: str, *, session=fx.SESSION, project=fx.PROJECT) -> Path:
    records = [r | {"cwd": cwd} if isinstance(r, dict) and "cwd" in r else r for r in fx.session_records(session)]
    return fx.write_jsonl(fx.main_path(root, session, project), records)


def test_the_transcript_adapter_notes_its_runs_folder_and_stores_only_the_hash(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    cwd = win("C:", "Users", "alice", SECRET_SEGMENT, "Zebra Atlas", ".claude", "worktrees", "side-1")
    tree_with_cwd(tmp_path / "claude", cwd)
    salt, book = Salt.fixed(), sg.SuggestionBook()
    adapter = ct.ClaudeTranscriptAdapter(tmp_path / "claude", salt, suggest=book.note)
    with Store(tmp_path / "s.sqlite3", salt) as store:
        ingest_once(adapter, store, force_flush=True)
        stored = json.dumps(list(store.iter_events()))
    project = salt.hash(projects.project_key(cwd))
    assert book.answer("off") == {project: "Zebra Atlas"} and project in stored
    for text in ("Zebra Atlas", "zebra atlas", "alice", SECRET_SEGMENT, "side-1"):
        assert text not in stored and text not in caplog.text


def instrument_opens(monkeypatch):
    """Every open the adapters make, with how many bytes each read asked for."""
    opened: list[tuple[str, list]] = []
    real = _fileio.open_shared_read

    class Counting:
        def __init__(self, handle, sizes):
            self.handle, self.sizes = handle, sizes

        def read(self, size=-1):
            self.sizes.append(size)
            return self.handle.read(size)

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

    def counted(path):
        sizes: list = []
        opened.append((Path(path).as_posix(), sizes))
        return Counting(real(path), sizes)

    monkeypatch.setattr(_fileio, "open_shared_read", counted)
    return opened


def test_the_start_pass_reads_a_bounded_head_of_main_transcripts_only(tmp_path, monkeypatch):
    root = tmp_path / "claude"
    fx.build_tree(root)  # a session with a subagent, a second session, and neighbours that must never be opened
    tree_with_cwd(root, win("C:", "w", "Zebra Atlas"), session=fx.SESSION3)
    (root / "projects" / fx.PROJECT / "notes.txt").write_text(json.dumps({"cwd": "C:" + B + "never"}), encoding="utf-8")
    salt, book = Salt.fixed(), sg.SuggestionBook()
    adapter = ct.ClaudeTranscriptAdapter(root, salt, suggest=book.note)
    opened = instrument_opens(monkeypatch)
    found = list(adapter.scan_heads(max_bytes=4096))
    assert found == [True, True, True] and adapter.stats.head_scanned == 3
    assert sorted(p.rsplit("/", 1)[-1] for p, _ in opened) == sorted(
        f"{s}.jsonl" for s in (fx.SESSION, fx.SESSION2, fx.SESSION3))  # never a subagent, a neighbour or notes.txt
    assert all(sizes == [4096] for _, sizes in opened)  # one bounded read each
    assert set(book.answer("off").values()) == {"project", "Zebra Atlas"}  # the fixture's C:\synthetic\project
    assert adapter.stats.files_read == 0 and adapter._seen == {}  # no cursor, no poll, the skip cache untouched


def test_the_start_pass_reads_head_scan_bytes_by_default_and_counts_no_run_project(tmp_path, monkeypatch):
    root = tmp_path / "claude"
    tree_with_cwd(root, win("C:", "w", "Zebra Atlas", ".claude", "worktrees", "side-1"))
    adapter = ct.ClaudeTranscriptAdapter(root, Salt.fixed(), suggest=sg.SuggestionBook().note)
    opened = instrument_opens(monkeypatch)
    assert list(adapter.scan_heads()) == [True]
    assert [sizes for _, sizes in opened] == [[ct.HEAD_SCAN_BYTES]]
    assert adapter.stats.project_folded == 0 and adapter.stats.project_unusable == 0  # not a run's project


def test_a_first_prompt_longer_than_the_read_limit_still_gives_its_cwd(tmp_path):
    """Review R1: the first line with a cwd is often the first prompt, which can pass the limit. Claude Code writes `cwd`
    before `message`, so the cut line's cwd literal is whole: it alone is decoded. A cwd cut in its own literal, a value
    that is no string, a lookalike inside a string and a line that is not an object give nothing."""
    root = tmp_path / "claude"
    big = {"type": "user", "cwd": win("C:", "w", "Long Prompt"), "message": {"content": "x" * 50_000}}
    fx.write_jsonl(fx.main_path(root, fx.SESSION), [json.dumps(big)])
    inside = json.dumps({"type": "user", "message": {"content": 'see "cwd": "C:\\\\evil" ' + "y" * 9000}})
    fx.write_jsonl(fx.main_path(root, fx.SESSION2), [inside])
    fx.write_jsonl(fx.main_path(root, fx.SESSION3), ['["cwd": "C:\\\\w\\\\NotAnObject"' + " " * 9000 + "]"])
    book = sg.SuggestionBook()
    adapter = ct.ClaudeTranscriptAdapter(root, Salt.fixed(), suggest=book.note)
    found = dict(zip((fx.SESSION, fx.SESSION2, fx.SESSION3), adapter.scan_heads(max_bytes=4096)))
    assert found == {fx.SESSION: True, fx.SESSION2: False, fx.SESSION3: False}
    assert list(book.answer("off").values()) == ["Long Prompt"]
    assert ct._first_cwd(b'{"cwd": "C:\\\\w\\\\Cut Insi', complete=False) is None  # the literal itself is cut
    assert ct._first_cwd(b'{"cwd": 5, "message": "' + b"z" * 100, complete=False) is None
    assert ct._first_cwd(b'{"cwd": "' + b"q" * 2000 + b'"', complete=False) is None  # longer than the bounded literal
    assert ct._first_cwd(b'{"a": 1, "cwd" : "C:\\\\w\\\\Zebra Atlas", "message": {"x', complete=False) == (
        "C:" + B + "w" + B + "Zebra Atlas")


def test_the_start_pass_notes_the_newest_transcripts_last_so_they_survive_the_cap(tmp_path):
    root = tmp_path / "claude"
    paths = []
    for n, session in enumerate((fx.SESSION, fx.SESSION2, fx.SESSION3)):
        paths.append(tree_with_cwd(root, win("C:", "w", f"p{n}"), session=session))
    for age, path in zip((10, 30, 20), paths):  # p0 newest, then p2, then p1
        os.utime(path, ns=(1_700_000_000_000_000_000 - age * 10**9,) * 2)
    book = sg.SuggestionBook(cap=2)
    adapter = ct.ClaudeTranscriptAdapter(root, Salt.fixed(), suggest=book.note)
    assert list(adapter.scan_heads()) == [True, True, True]
    assert list(book.answer("off").values()) == ["p2", "p0"]  # the oldest (p1) went first


def test_the_start_pass_takes_only_complete_lines_and_counts_a_file_without_a_cwd(tmp_path):
    root = tmp_path / "claude"
    lead = json.dumps({"type": "summary", "summary": "x" * 300})
    late = json.dumps({"type": "user", "cwd": win("C:", "w", "Too Late")})
    fx.write_jsonl(fx.main_path(root, fx.SESSION), [lead, late])  # the cwd starts inside the limit, ends beyond it
    fx.write_jsonl(fx.main_path(root, fx.SESSION2), ['{not json "cwd"', json.dumps({"cwd": 5}),
                                                     json.dumps(["cwd"])])  # read whole: no usable cwd at all
    fx.write_jsonl(fx.main_path(root, fx.SESSION3), [json.dumps({"cwd": win("C:", "w", "Whole File")})],
                   final_newline=False)  # read to its end: its one line is complete
    book = sg.SuggestionBook()
    adapter = ct.ClaudeTranscriptAdapter(root, Salt.fixed(), suggest=book.note)
    found = dict(zip((fx.SESSION, fx.SESSION2, fx.SESSION3), adapter.scan_heads(max_bytes=len(lead) + 20)))
    assert found == {fx.SESSION: False, fx.SESSION2: False, fx.SESSION3: True}
    assert list(book.answer("off").values()) == ["Whole File"] and adapter.stats.head_no_cwd == 2


def test_the_start_pass_refuses_a_file_outside_its_scope_and_never_runs_without_a_book(tmp_path, monkeypatch):
    root = tmp_path / "claude"
    tree_with_cwd(root, win("C:", "w", "Zebra Atlas"))
    assert list(ct.ClaudeTranscriptAdapter(root, Salt.fixed()).scan_heads()) == []  # no suggest: nothing is read
    adapter = ct.ClaudeTranscriptAdapter(root, Salt.fixed(), suggest=sg.SuggestionBook().note)
    monkeypatch.setattr(ct, "scope_kind", lambda rel: None)  # as if discovery had listed something out of scope
    assert list(adapter.scan_heads()) == [False] and adapter.stats.scope_violations == 1


def test_the_start_pass_leaves_the_polls_listing_alone(tmp_path):
    """The pass lists the folder too, between poll slices: the poll's skip cache must keep the listing IT made."""
    root = tmp_path / "claude"
    tree_with_cwd(root, win("C:", "w", "Zebra Atlas"))
    adapter = ct.ClaudeTranscriptAdapter(root, Salt.fixed(), suggest=sg.SuggestionBook().note)
    adapter.discover()
    before = dict(adapter._listing)
    assert before  # discovery itself fills the poll's skip cache
    tree_with_cwd(root, win("C:", "w", "Other"), session=fx.SESSION2)  # a new file the pass will see
    list(adapter.scan_heads())
    assert adapter._listing == before


def test_the_desktop_index_notes_its_cwd_and_worktree_but_never_keeps_them(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    salt, book = Salt.fixed(), sg.SuggestionBook()
    a2.write_desktop(tmp_path / "cdata", 1, fx.SESSION, cwd=win("C:", "w", "Zebra Atlas"),
                     worktreePath=win("D:", "src", "Other Repo", ".claude", "worktrees", "wt-1"))
    adapter = di.ClaudeDesktopIndexAdapter(tmp_path / "cdata", salt, clock=lambda: NOW, wall=lambda: 4e9,
                                           suggest=book.note)
    with Store(":memory:", salt) as store:
        ingest_once(adapter, store)
        stored = json.dumps(list(store.iter_events()))
    assert sorted(book.answer("off").values()) == ["Other Repo", "Zebra Atlas"]
    assert book.answer("off")[salt.hash(projects.project_key(win("D:", "src", "Other Repo")))] == "Other Repo"
    for text in ("Zebra Atlas", "Other Repo", "wt-1"):
        assert text not in stored and text not in caplog.text


def test_antigravity_notes_its_workspace_uri_from_the_db_it_already_reads(tmp_path):
    uri = "file:///c%3A/work/Zebra%20Atlas/.claude/worktrees/w1"
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT", source="USER_EXPLICIT")])
    ag.write_db(root, [ag.summary_row(ag.CONV1) | {"workspace_uris": uri}])
    salt, book = Salt.fixed(), sg.SuggestionBook()
    adapter = agm.AntigravitySummariesAdapter(root, salt, clock=lambda: NOW, suggest=book.note)
    with Store(":memory:", salt) as store:
        ingest_once(adapter, store)
        stored = json.dumps(list(store.iter_events()))
    assert book.answer("off") == {salt.hash(projects.project_key("c:/work/Zebra Atlas")): "Zebra Atlas"}
    assert "Zebra" not in stored


# --- 4. the collector: the start pass in slices, the route, the salt reset ---------------------------------------------------
def a_collector(tmp_path, adapters=None, *, settings=None, clock=None):
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    kw = {"clock": clock} if clock is not None else {}
    c = collector.Collector(store, adapters or {}, settings_path=tmp_path / st.SETTINGS_FILE, settings=settings, **kw)
    return c


def test_the_collector_runs_the_start_pass_and_reports_counts_only(tmp_path):
    root = tmp_path / "claude"
    tree_with_cwd(root, win("C:", "w", "Zebra Atlas"))
    tree_with_cwd(root, win("C:", "w", "Other"), session=fx.SESSION2)
    fx.write_jsonl(fx.main_path(root, fx.SESSION3), [json.dumps({"type": "summary"})])  # no cwd: read, not found
    c = a_collector(tmp_path)
    adapter = ct.ClaudeTranscriptAdapter(root, c.store.salt, suggest=c.suggestions.note)
    c.adapters, c.sources = {"claude.transcript": adapter}, {"claude.transcript": collector.SourceState()}
    with c.store:
        c.start_scan()
        c.run_once()
        health = json.dumps(c.health())
    assert c.scan["done"] and (c.scan["files"], c.scan["found"], c.scan["runs"]) == (3, 2, 1)
    assert sorted(c.suggestions.answer("off").values()) == ["Other", "Zebra Atlas"]
    assert '"suggestions": 2' in health and "Zebra" not in health


def test_the_start_pass_runs_in_bounded_slices_and_a_failure_ends_it(tmp_path, caplog):
    ticks = iter(range(10_000))
    c = a_collector(tmp_path, clock=lambda: next(ticks) * 0.01)
    adapter = ct.ClaudeTranscriptAdapter(tmp_path, c.store.salt, suggest=c.suggestions.note)

    def endless():
        while True:
            yield True

    adapter.scan_heads = endless
    c.adapters = {"claude.transcript": adapter}
    with c.store:
        c.start_scan()
        c._scan_slice(0.05)  # each clock read is 10 ms: a 50 ms slice reads a handful of files, then gives way
        assert c._scan is not None and 1 <= c.scan["files"] <= 5

        def broken():
            yield True
            raise ValueError("C:\\Users\\someone\\leak")  # the message is never logged

        adapter.scan_heads = broken
        c.start_scan()
        c._scan_slice(None)
    assert c._scan is None and c.scan["done"] and c.scan["runs"] == 2
    assert "start pass error ValueError" in caplog.text and "alice" not in caplog.text


def test_no_start_pass_without_a_book_hook_or_a_transcript_adapter(tmp_path):
    c = a_collector(tmp_path)
    with c.store:
        c.start_scan()
        assert c._scan is None
        c.adapters = {"claude.transcript": ct.ClaudeTranscriptAdapter(tmp_path, c.store.salt)}  # no suggest
        c.start_scan()
        assert c._scan is None


class _Request:
    def __init__(self, body):
        self.json = body


def suggestions_handler(c):
    routes = {(r.method, r.path): r for r in collector.build_routes(c, KEY)}
    route = routes[("POST", "/suggestions")]
    assert type(route.principal) is collector.channel.AppPrincipal  # signed, never optional
    return route.handler


@pytest.mark.parametrize("body, answer", [
    ({"privacy": "off"}, (200, {"ok": True, "suggestions": {HASH_A: "Zebra Atlas"}})),
    ({"privacy": "semi"}, (200, {"ok": True, "suggestions": {}})),
    ({"privacy": "full"}, (200, {"ok": True, "suggestions": {}})),
    ({}, (200, {"ok": True, "suggestions": {}})),
    (None, (200, {"ok": True, "suggestions": {}})),
    ({"privacy": "off", "hashes": [HASH_A]}, (400, {"error": "invalid request"})),
])
def test_the_suggestions_route_answers_at_privacy_off_only(tmp_path, body, answer):
    c = a_collector(tmp_path)
    c.suggestions.note(HASH_A, win("C:", "w", "Zebra Atlas"))
    with c.store:
        assert suggestions_handler(c)(_Request(body)) == answer


@pytest.mark.parametrize("include_salt", [True, False])
def test_a_salt_reset_forgets_every_suggestion_and_hidden_hash_and_scans_again(tmp_path, include_salt):
    root = tmp_path / "claude"
    tree_with_cwd(root, win("C:", "w", "Zebra Atlas"))
    c = a_collector(tmp_path)
    adapter = ct.ClaudeTranscriptAdapter(root, c.store.salt, suggest=c.suggestions.note)
    c.adapters, c.sources = {"claude.transcript": adapter}, {"claude.transcript": collector.SourceState()}
    c.suggestions.note(HASH_A, win("C:", "w", "Old Name"))
    with c.store:
        assert c._settings_command({"project_hash": HASH_B, "hidden": True})[0] == 200
        assert c._settings_command({"project_hash": HASH_C, "label": "Typed"})[0] == 200
        assert c._command(collector.Command("wipe", {"include_salt": include_salt}))[0] == 200
        loaded = st.load(tmp_path / st.SETTINGS_FILE)
        if include_salt:
            assert c.suggestions.answer("off") == {} and c._scan is not None and c.scan["runs"] == 1
            assert loaded.hidden == frozenset() and dict(loaded.labels) == {} and c.settings.hidden == frozenset()
            c._scan_slice(None)
            assert list(c.suggestions.answer("off").values()) == ["Zebra Atlas"]  # found again, under the new salt
        else:
            assert c.suggestions.answer("off") == {HASH_A: "Old Name"} and c._scan is None
            assert loaded.hidden == {HASH_B} and dict(loaded.labels) == {HASH_C: "Typed"}


def test_a_salt_reset_clears_a_hidden_list_even_with_no_label(tmp_path):
    c = a_collector(tmp_path)
    with c.store:
        assert c._settings_command({"project_hash": HASH_B, "hidden": True})[0] == 200
        assert c._command(collector.Command("wipe", {"include_salt": True}))[0] == 200
    assert st.load(tmp_path / st.SETTINGS_FILE).hidden == frozenset() and c.settings.hidden == frozenset()


# --- 5. the hidden list in the settings file ------------------------------------------------------------------------------
def test_hide_and_unhide_through_the_settings_command_write_the_file(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    c = a_collector(tmp_path)
    path = tmp_path / st.SETTINGS_FILE
    with c.store:
        assert c._settings_command({"project_hash": HASH_A, "label": "Orion"})[0] == 200
        status, body = c._settings_command({"project_hash": HASH_B, "hidden": True})
        assert (status, body) == (200, {"ok": True, "titles": False, "labels": 1, "hidden": 1, "purged": 0})
        assert c._settings_command({"project_hash": HASH_B, "hidden": True})[1]["hidden"] == 1  # again: no change
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc == {"version": 1, "labels": {HASH_A: "Orion"}, "titles": False, "hidden": [HASH_B]}
        assert c._settings_command({"project_hash": HASH_A, "label": "Renamed"})[0] == 200  # a rename keeps it hidden
        assert st.load(path).hidden == {HASH_B}
        assert c._settings_command({"project_hash": HASH_B, "hidden": False})[1]["hidden"] == 0
        assert st.load(path).hidden == frozenset()
    assert "settings changed labels=1 hidden=1" in caplog.text and HASH_B not in caplog.text


@pytest.mark.parametrize("body", [
    {"project_hash": "h:short", "hidden": True}, {"project_hash": HASH_A, "hidden": "yes"},
    {"project_hash": HASH_A, "hidden": 1}, {"project_hash": HASH_A, "hidden": None},
    {"project_hash": HASH_A, "hidden": True, "label": "x"}, {"hidden": True},
])
def test_a_bad_hide_change_is_refused_and_writes_nothing(tmp_path, body):
    c = a_collector(tmp_path)
    with c.store:
        assert c._settings_command(body) == (400, {"error": "invalid request"})
    assert not (tmp_path / st.SETTINGS_FILE).exists()


def test_the_hidden_list_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "MAX_HIDDEN", 3)
    c = a_collector(tmp_path)
    with c.store:
        for n in range(3):
            assert c._settings_command({"project_hash": f"h:{n:016x}", "hidden": True})[0] == 200
        assert c._settings_command({"project_hash": HASH_A, "hidden": True}) == (400, {"error": "too many hidden"})
        assert c._settings_command({"project_hash": "h:" + "0" * 16, "hidden": True})[0] == 200  # already hidden: fine
        assert c._settings_command({"project_hash": "h:" + "0" * 16, "hidden": False})[0] == 200
        assert c._settings_command({"project_hash": HASH_A, "hidden": True})[0] == 200  # room again
    assert len(st.load(tmp_path / st.SETTINGS_FILE).hidden) == 3


@pytest.mark.parametrize("hidden", [
    "h:" + "a" * 16, ["h:short"], [HASH_A, HASH_A], [5], [None], [["x"]], {"h": 1},
    ["h:" + f"{n:016x}" for n in range(st.MAX_HIDDEN + 1)],
])
def test_a_file_with_a_bad_hidden_list_is_refused_whole(hidden):
    with pytest.raises(st.SettingsError):
        st.validate({"version": 1, "labels": {HASH_A: "Orion"}, "titles": True, "hidden": hidden})


def test_an_a3b_file_without_a_hidden_list_still_loads_and_keeps_its_labels(tmp_path):
    path = tmp_path / st.SETTINGS_FILE
    path.write_text(json.dumps({"version": 1, "labels": {HASH_A: "Orion"}, "titles": True}), encoding="utf-8")
    loaded = st.load(path, check=lambda _p: None)
    assert (dict(loaded.labels), loaded.titles, loaded.hidden, loaded.status) == ({HASH_A: "Orion"}, True,
                                                                                  frozenset(), "file")
    assert st.with_titles(st.with_label(st.with_hidden(loaded, HASH_B, True), HASH_C, "X"), False).hidden == {HASH_B}
    assert not st.DEFAULTS.is_hidden(HASH_A) and not st.with_hidden(loaded, HASH_B, True).is_hidden(5)


# --- 6. the projects answer and server.py's forwarding ----------------------------------------------------------------------
class FakeCollector:
    def __init__(self, offered=None, state="ok"):
        self.offered = offered if offered is not None else {}
        self.state = state
        self.calls = 0
        self.changes = []

    def health(self):
        return api.CollectorAnswer("ok", {"ok": True}, 200)

    def suggestions(self):
        self.calls += 1
        if self.state == "raise":
            raise RuntimeError("C:\\Users\\someone")
        if self.state != "ok":  # a body that looks fine: only the state says it must not be used
            return api.CollectorAnswer(self.state, None if self.state == "down" else {"ok": True,
                                                                                    "suggestions": self.offered}, 0)
        return api.CollectorAnswer("ok", {"ok": True, "suggestions": self.offered}, 200)

    def settings(self, change):
        self.changes.append(change)
        return api.CollectorAnswer("ok", {"ok": True, "titles": True, "labels": 3, "hidden": 1, "purged": 0}, 200)


def app_for(tmp_path, *, collector_=None, settings=None):
    path = tmp_path / "agents" / "events.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    with Store(path, Salt.fixed()) as store:
        store.append(da.all_demo_events(NOW))
    holder = {"settings": settings if settings is not None else da.demo_settings()}
    config = api.AgentsConfig(KEY, path, collector_, stream_poll_s=0.05, local_tz=timezone.utc,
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


def by_hash(body):
    return {p["project_hash"]: p for p in body["projects"]}


def test_projects_carry_kinds_hidden_and_a_suggestion_merged_at_privacy_off_only(tmp_path):
    fake = FakeCollector({da.DEMO_RECENT: "Demo Atlas", da.DEMO_HASHES[0]: "Shadowed", da.DEMO_OLD[0]: "demo-archive"})
    app, _ = app_for(tmp_path, collector_=fake)
    with TestClient(app) as client:
        off = signed(client, "GET", "/api/agents/projects?privacy=off")
        assert off.status_code == 200 and off.verified and fake.calls == 1
        rows = by_hash(off.json())
        assert rows[da.DEMO_RECENT]["suggestion"] == "Demo Atlas" and rows[da.DEMO_OLD[0]]["suggestion"] == "demo-archive"
        assert rows[da.DEMO_HASHES[0]]["suggestion"] is None  # it has a name: no suggestion is offered
        assert rows[da.DEMO_UNNAMED]["suggestion"] is None  # the collector knows no folder for it
        assert rows[da.DEMO_HASHES[0]]["kinds"] == ["claude-code", "antigravity"]
        assert rows[da.DEMO_RECENT]["kinds"] == ["claude-code", "antigravity"] and rows[da.DEMO_OLD[1]]["kinds"] == [
            "claude-code"]
        assert {h for h, p in rows.items() if p["hidden"]} == set(da.DEMO_HIDDEN)
        for level in ("semi", "full"):
            masked = signed(client, "GET", f"/api/agents/projects?privacy={level}").json()
            assert masked["projects"] == [] and "Demo Atlas" not in json.dumps(masked)
        assert fake.calls == 1  # never asked at semi or full


@pytest.mark.parametrize("offered", [
    {da.DEMO_RECENT: "C:" + B + "Users" + B + "alice"}, {da.DEMO_RECENT: "x" * 41}, {da.DEMO_RECENT: 5},
    {da.DEMO_RECENT: " padded"}, {"h:" + "e" * 16: "Unknown Project"}, {"not-a-hash": "Demo Atlas"}, ["Demo Atlas"],
    "Demo Atlas", None,
])
def test_a_planted_or_unknown_suggestion_is_never_served(tmp_path, offered):
    fake = FakeCollector()
    fake.offered = offered
    app, _ = app_for(tmp_path, collector_=fake)
    with TestClient(app) as client:
        body = signed(client, "GET", "/api/agents/projects?privacy=off").json()
    assert all(p["suggestion"] is None for p in body["projects"]) and body["total"] > 0
    assert "alice" not in json.dumps(body) and "Unknown Project" not in json.dumps(body)


@pytest.mark.parametrize("state", ["down", "unverified", "error", "raise"])
def test_a_collector_that_is_down_or_unverified_leaves_the_list_without_suggestions(tmp_path, state):
    app, _ = app_for(tmp_path, collector_=FakeCollector({da.DEMO_RECENT: "Demo Atlas"}, state=state))
    with TestClient(app) as client:
        response = signed(client, "GET", "/api/agents/projects?privacy=off")
    assert response.status_code == 200 and response.verified
    assert all(p["suggestion"] is None for p in response.json()["projects"])


def test_no_collector_still_lists_projects(tmp_path):
    app, _ = app_for(tmp_path, collector_=None)
    with TestClient(app) as client:
        body = signed(client, "GET", "/api/agents/projects?privacy=off").json()
    assert body["total"] > 0 and all(p["suggestion"] is None for p in body["projects"])


def test_the_collector_is_not_asked_when_every_project_has_a_name(tmp_path):
    first = FakeCollector({da.DEMO_RECENT: "Demo Atlas"})
    app, _ = app_for(tmp_path / "a", collector_=first)
    with TestClient(app) as client:
        rows = signed(client, "GET", "/api/agents/projects?privacy=off").json()["projects"]
    assert first.calls == 1
    labels = {r["project_hash"]: f"Named {n}" for n, r in enumerate(rows)}
    fake = FakeCollector({da.DEMO_RECENT: "Demo Atlas"})
    app, _ = app_for(tmp_path / "b", collector_=fake,
                     settings=st.AgentsSettings(labels, True, "file", frozenset(da.DEMO_HIDDEN)))
    with TestClient(app) as client:
        named = signed(client, "GET", "/api/agents/projects?privacy=off").json()["projects"]
    assert fake.calls == 0 and len(named) == len(rows) and all(r["suggestion"] is None for r in named)


def test_hidden_rows_are_never_cut_from_the_list(tmp_path, monkeypatch):
    """Review R4: hidden-only rows have no runs and sort last; the cut keeps them so they can always be unhidden."""
    monkeypatch.setattr(api, "MAX_PROJECTS", 3)
    app, _ = app_for(tmp_path, collector_=FakeCollector())
    with TestClient(app) as client:
        body = signed(client, "GET", "/api/agents/projects?privacy=off").json()
    rows = body["projects"]
    assert len(rows) == 3 and body["total"] > 3
    assert {r["project_hash"] for r in rows if r["hidden"]} == set(da.DEMO_HIDDEN)
    seen = [r["last_seen"] or "" for r in rows]
    assert seen == sorted(seen, reverse=True)  # still in last-seen order


def test_the_suggestion_cap_counts_only_projects_in_the_list(monkeypatch):
    monkeypatch.setattr(api, "MAX_PROJECTS", 2)
    raw = {f"h:{n:016x}": f"p{n}" for n in range(6)}
    assert api._suggestions_of(raw, {"h:" + f"{n:016x}" for n in (4, 5)}) == {"h:" + f"{n:016x}": f"p{n}"
                                                                                for n in (4, 5)}
    assert len(api._suggestions_of(raw, set(raw))) == 2


def test_a_hidden_project_with_no_runs_is_still_listed_so_it_can_be_unhidden(tmp_path):
    settings = st.with_hidden(da.demo_settings(), HASH_C, True)
    app, _ = app_for(tmp_path, collector_=FakeCollector(), settings=settings)
    with TestClient(app) as client:
        rows = by_hash(signed(client, "GET", "/api/agents/projects?privacy=off").json())
    assert rows[HASH_C] == {"project_hash": HASH_C, "label": None, "name": "#cccccc", "last_seen": None, "runs": 0,
                            "kinds": [], "hidden": True, "suggestion": None}


def test_the_settings_route_forwards_a_hide_change_and_refuses_a_bad_one(tmp_path):
    fake = FakeCollector()
    app, _ = app_for(tmp_path, collector_=fake)
    with TestClient(app) as client:
        ok = signed(client, "POST", "/api/agents/settings", {"project_hash": HASH_A, "hidden": True})
        assert ok.status_code == 200 and ok.verified
        assert ok.json() == {"ok": True, "titles": True, "labels": 3, "hidden": 1, "purged": 0}
        for bad in ({"project_hash": HASH_A, "hidden": "true"}, {"project_hash": 5, "hidden": True},
                    {"project_hash": HASH_A, "hidden": True, "titles": True}):
            refused = signed(client, "POST", "/api/agents/settings", bad)
            assert refused.status_code == 400 and refused.verified
    assert fake.changes == [{"project_hash": HASH_A, "hidden": True}]


def test_the_settings_route_maps_too_many_hidden(tmp_path):
    fake = FakeCollector()
    fake.settings = lambda change: api.CollectorAnswer("error", {"error": "too many hidden"}, 400)
    app, _ = app_for(tmp_path, collector_=fake)
    with TestClient(app) as client:
        response = signed(client, "POST", "/api/agents/settings", {"project_hash": HASH_A, "hidden": True})
    assert response.status_code == 400 and response.json()["detail"]["error"] == "too many hidden"


# --- 7. end to end: a real collector process on a temp tree (the hard limits) -----------------------------------------------
def test_a_real_collector_serves_only_the_clean_name_and_writes_it_nowhere(tmp_path):
    """The planted path holds a user name, a share and a secret-shaped segment: only the clean last segment can reach the
    answer, only at privacy off, and nothing reaches the store, the log, the settings file or any other file."""
    import test_agents_collector as tc
    from test_agents_a3b import start_on_a_free_port
    share = B * 2 + win("corp-fileserver", "eng-share", "alice.smith", SECRET_SEGMENT, "Zebra Atlas",
                        ".claude", "worktrees", "side-7")
    tree_with_cwd(tmp_path / "claude", share)
    tree_with_cwd(tmp_path / "claude", win("C:", "Users", "alice.smith"), session=fx.SESSION2)  # a home: nothing
    proc, port = start_on_a_free_port(tmp_path, tc)
    try:
        key = tc.key_of(tmp_path)
        assert a2.wait_for(lambda: (tc.call(port, key, "GET", "/health")[1].get("start_pass") or {}).get("done"),
                           timeout=30)
        import urllib.error
        with pytest.raises(urllib.error.HTTPError) as refused:
            tc.call(port, None, "POST", "/suggestions", {"privacy": "off"})
        assert refused.value.code == 401
        refused.value.close()
        assert tc.call(port, key, "POST", "/suggestions", {"privacy": "semi"}) == (200, {"ok": True, "suggestions": {}})
        answer = api.CollectorClient(key, port).suggestions()  # server.py's own client: signed, its answer verified
        assert answer.state == "ok" and list(answer.body["suggestions"].values()) == ["Zebra Atlas"]
        health = tc.call(port, key, "GET", "/health")[1]
        assert health["start_pass"]["files"] == 2 and health["suggestions"] == 1
        tc.call(port, key, "POST", "/shutdown", {})
        out, _ = proc.communicate(timeout=20)
    finally:
        a2.stop(proc)
    assert proc.returncode == 0
    leaks = ("Zebra", "zebra", "alice", "corp-fileserver", "eng-share", SECRET_SEGMENT, "side-7")
    assert not any(text in out for text in leaks)
    for path in tmp_path.rglob("*"):
        if path.is_file() and (tmp_path / "claude") not in path.parents:  # every file but the planted transcripts
            data = path.read_bytes()
            for text in leaks:
                assert text.encode() not in data and text.encode("utf-16-le") not in data, (path.name, text)


def test_the_start_pass_over_many_transcripts_stays_bounded(tmp_path):
    """The start-up side of the A7 budget, small (the 1500-transcript numbers are in the A3c report, from
    tools/collector_budget.py): each transcript is larger than HEAD_SCAN_BYTES, and the pass still finds every cwd and
    keeps one suggestion per project."""
    root = tmp_path / "claude"
    filler = [json.dumps({"type": "queue-operation", "content": "y" * 900})] * 20
    for n in range(300):
        session = f"{n:08x}-0000-4000-8000-{n:012x}"
        fx.write_jsonl(fx.main_path(root, session, f"C--p{n % 40}"),
                       [*filler[:n % 3], json.dumps({"type": "user", "cwd": win("C:", "w", f"Project {n % 40}")}),
                        *filler])
    c = a_collector(tmp_path)
    adapter = ct.ClaudeTranscriptAdapter(root, c.store.salt, suggest=c.suggestions.note)
    c.adapters, c.sources = {"claude.transcript": adapter}, {"claude.transcript": collector.SourceState()}
    import time as _time
    with c.store:
        c.start_scan()
        started = _time.perf_counter()
        c._scan_slice(None)
        elapsed = _time.perf_counter() - started
    assert c.scan["files"] == 300 and c.scan["found"] == 300 and len(c.suggestions) == 40
    assert adapter.stats.head_scanned == 300 and elapsed < 20, elapsed
