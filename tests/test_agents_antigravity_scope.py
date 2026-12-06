"""Stage 3 A6: what the Antigravity adapter may open (exact globs, an instrumented open / Path.open / os.open /
sqlite3.connect / the shared handle / scandir), links refused, no path from agent data, and the collector's --once on a tree
holding both Claude and Antigravity sources."""

import builtins
import contextlib
import importlib.util
import io
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
import children

import agents_a2_fixtures as a2
import agents_antigravity_fixtures as ag
import pytest
from helpers import ROOT

from core.agents import collector, prices, schema
from core.agents.adapters import _fileio
from core.agents.adapters import antigravity as agm
from core.agents.adapters.antigravity import AntigravitySummariesAdapter, AntigravityTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

spec = importlib.util.spec_from_file_location("agents_dry_run", ROOT / "tools" / "agents_dry_run.py")
dry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dry)


class Recorder:
    def __init__(self):
        self.opened: list[str] = []
        self.listed: list[str] = []
        self.connected: list[str] = []

    @staticmethod
    def norm(path) -> str:
        return os.fspath(path).replace("\\", "/")


@pytest.fixture
def recorder(monkeypatch):
    rec = Recorder()
    real_open, real_io_open, real_os_open, real_scandir = builtins.open, io.open, os.open, os.scandir
    real_path_open, real_shared, real_connect = Path.open, _fileio.open_shared_read, sqlite3.connect

    def wrap(fn):
        def inner(file, *args, **kwargs):
            if isinstance(file, (str, bytes, os.PathLike)):
                rec.opened.append(rec.norm(os.fsdecode(file)))
            return fn(file, *args, **kwargs)
        return inner

    def connect(database, *args, **kwargs):
        rec.connected.append(rec.norm(os.fsdecode(database)) if isinstance(database, (str, bytes, os.PathLike)) else "?")
        return real_connect(database, *args, **kwargs)

    def scandir(path="."):
        rec.listed.append(rec.norm(path))
        return real_scandir(path)

    monkeypatch.setattr(builtins, "open", wrap(real_open))
    monkeypatch.setattr(io, "open", wrap(real_io_open))
    monkeypatch.setattr(os, "open", wrap(real_os_open))
    monkeypatch.setattr(_fileio, "open_shared_read", wrap(real_shared))
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: (rec.opened.append(rec.norm(self)), real_path_open(self, *a, **k))[1])
    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(os, "scandir", scandir)
    return rec


FORBIDDEN_RX = re.compile(r"daemon/|conversations/|/messages/|/steps/|antigravity_state\.pbtxt|transcript_full|/chunks/|"
                          r"presence/|config/|scratch/|annotations/|decoy|evil-host")


@pytest.mark.timing_budget  # 5.3 E4 fix 1: load-sensitive; mutation_check leaves it out
def test_only_the_three_globs_are_opened_from_a_tree_full_of_forbidden_neighbours(tmp_path, recorder):
    root = ag.build_tree(tmp_path / "antigravity")
    decoy = tmp_path / "decoy-from-record.txt"
    decoy.write_text("DECOY")
    # paths planted in agent data: a workspaceUri, a tool's Cwd, a UNC path. Never opened, never stat-ed into.
    ag.write_subagent(root, ag.CONV1, ag.CONV2, workspaceUris=[decoy.as_uri(), "file://evil-host/share/x"])
    ag.write_steps(root, ag.CONV5, ag.CONV5_STEPS + [ag.step(2, "GENERIC", second=42, workspaceUris=[str(decoy)],
                                                             tool_calls=[{"name": "x", "args": {"Cwd": str(decoy)}}])])
    salt = Salt.fixed()
    store_file = tmp_path / "store" / "events.sqlite3"
    store_file.parent.mkdir()
    with Store(store_file, salt) as store:
        recorder.opened.clear()
        recorder.listed.clear()
        recorder.connected.clear()
        t = AntigravityTranscriptAdapter(root, salt)
        s = AntigravitySummariesAdapter(root, salt, grace_s=0)
        ingest_once(t, store)
        ingest_once(s, store)
        ingest_once(t, store)
        ingest_once(s, store)
    base = Recorder.norm(root) + "/"
    under = [p for p in recorder.opened if p.startswith(base)]
    assert under, "the adapter must have opened its fixture files"
    kinds = set()
    for path in under:
        rel = path[len(base):]
        kind = "summaries_wal" if rel == agm.SUMMARIES_WAL else agm.scope_kind(rel)  # SQLite's side file, copied with the DB
        assert kind is not None, path
        kinds.add(kind)
    assert kinds == {"transcript", "subagent", "summaries"}  # the DB is opened only to copy it (shared read)
    # SQLite runs only on the private copy: never on a file under the antigravity folder (review R1)
    assert recorder.connected and not [p for p in recorder.connected if base in p or p.startswith("file:")]
    assert all("/mc-antigravity-db-" in p and p.endswith("/summaries.db") for p in recorder.connected
               if "summaries" in p), recorder.connected
    assert not [p for p in recorder.opened + recorder.connected if FORBIDDEN_RX.search(p)]
    listed = [p[len(base):] for p in recorder.listed if p.startswith(base)]
    assert listed and all(re.fullmatch(r"brain|brain/[0-9a-f-]{36}/\.system_generated/subagents", p) for p in listed), listed
    assert t.stats.scope_violations == 0 and s.stats.scope_violations == 0


def test_the_open_guard_refuses_anything_outside_the_globs(tmp_path):
    t = AntigravityTranscriptAdapter(tmp_path, Salt.fixed())
    bad = ["daemon/hub_1.json", f"brain/{ag.CONV1}/.system_generated/logs/transcript_full.jsonl",
           f"brain/{ag.CONV1}/.system_generated/logs/chunks/0/00000001.jsonl", f"brain/{ag.CONV1}/.system_generated/messages/m.json",
           "antigravity_state.pbtxt", f"conversations/{ag.CONV1}.db", "brain/../daemon/.system_generated/logs/transcript.jsonl",
           f"brain/{ag.CONV1}/.system_generated/logs/transcript.jsonl\n", "conversation_summaries.db-wal"]
    for rel in bad:
        with pytest.raises(PermissionError):
            t._open(rel, tmp_path / "anything")
    assert t.stats.scope_violations == len(bad)
    assert agm.scope_kind("conversation_summaries.db") == "summaries"
    assert agm.scope_kind(f"brain/{ag.CONV1}/.system_generated/subagents/{ag.CONV2}.json") == "subagent"


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows feature")
def test_junctions_on_the_way_are_refused(tmp_path):
    import subprocess
    root = tmp_path / "antigravity"
    elsewhere = tmp_path / "elsewhere"
    ag.write_steps(elsewhere, ag.CONV1, ag.CONV1_STEPS)
    (root / "brain" / ag.CONV2).mkdir(parents=True)
    target = elsewhere / "brain" / ag.CONV1 / ".system_generated"
    link = root / "brain" / ag.CONV2 / ".system_generated"
    made = children.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("cannot create a junction here")
    folder = root / "brain" / ag.CONV1
    made = children.run(["cmd", "/c", "mklink", "/J", str(folder), str(elsewhere / "brain" / ag.CONV1)], capture_output=True,
                          check=False)
    assert made.returncode == 0
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        t = AntigravityTranscriptAdapter(root, salt)
        assert ingest_once(t, store).events == 0
    assert t.stats.files_seen == 0


def test_a_linked_db_is_refused(tmp_path, monkeypatch):
    root = ag.build_tree(tmp_path / "antigravity", forbidden=False)
    real = _fileio.lstat_file

    def as_link(path):
        if str(path).endswith("conversation_summaries.db"):
            raise PermissionError("not a regular file")
        return real(path)
    monkeypatch.setattr(_fileio, "lstat_file", as_link)
    connects = []
    real_connect = sqlite3.connect

    def connect(database, *args, **kwargs):  # only the adapter's DB is refused (coverage keeps its own sqlite data file)
        if "summaries" in str(database):
            connects.append(database)
            raise AssertionError("the linked DB must not be opened")
        return real_connect(database, *args, **kwargs)
    monkeypatch.setattr(sqlite3, "connect", connect)
    opened = []
    real_shared = _fileio.open_shared_read
    monkeypatch.setattr(_fileio, "open_shared_read", lambda path: opened.append(path) or real_shared(path))
    s = AntigravitySummariesAdapter(root, Salt.fixed())
    assert list(s.poll(lambda cid: None)) == [] and s.stats.read_errors == 1 and connects == [] and opened == []


def test_a_linked_wal_is_refused_and_nothing_is_copied(tmp_path, monkeypatch):
    root = ag.build_tree(tmp_path / "antigravity", forbidden=False)
    (root / agm.SUMMARIES_WAL).write_bytes(b"")
    real = _fileio.lstat_file

    def as_link(path):
        if str(path).endswith("-wal"):
            raise PermissionError("not a regular file")
        return real(path)
    monkeypatch.setattr(_fileio, "lstat_file", as_link)
    opened = []
    real_shared = _fileio.open_shared_read
    monkeypatch.setattr(_fileio, "open_shared_read", lambda path: opened.append(path) or real_shared(path))
    s = AntigravitySummariesAdapter(root, Salt.fixed())
    assert list(s.poll(lambda cid: None)) == [] and s.stats.read_errors == 1 and opened == [] and s.stats.db_copies == 0


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows feature")
def test_a_junction_at_brain_itself_is_refused(tmp_path):
    import subprocess
    root = tmp_path / "antigravity"
    elsewhere = tmp_path / "elsewhere"
    ag.write_steps(elsewhere, ag.CONV1, ag.CONV1_STEPS)
    root.mkdir()
    made = children.run(["cmd", "/c", "mklink", "/J", str(root / "brain"), str(elsewhere / "brain")], capture_output=True,
                          check=False)
    if made.returncode != 0:
        pytest.skip("cannot create a junction here")
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        t = AntigravityTranscriptAdapter(root, salt)
        assert ingest_once(t, store).events == 0
    assert t.stats.files_seen == 0 and t.discover() == []


# --- the planted-secrets check across both adapters, and the dry-run store checks -------------------------------------------
def test_planted_secrets_through_both_adapters_pass_the_store_checks(tmp_path):
    root = ag.build_tree(tmp_path / "antigravity")
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        t = AntigravityTranscriptAdapter(root, salt)
        s = AntigravitySummariesAdapter(root, salt)
        ingest_once(t, store)
        ingest_once(s, store)
        assert dry.check_store_clean(store._conn) == {"at_sign": 0, "path_separator": 0, "content_fields": 0,
                                                      "invalid_events": 0}
        text = "\n".join(str(v) for (table,) in store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                         .fetchall() for row in store._conn.execute(f"SELECT * FROM {table}").fetchall() for v in row)
    for marker in ag.MARKERS + ("FORBIDDEN", "csrf", "gemini-3.1-pro-preview"):
        assert marker not in text, marker


# --- the collector: --once over Claude and Antigravity together ----------------------------------------------------------------
def test_collector_once_stores_claude_and_antigravity_and_no_content(tmp_path):
    from test_agents_collector import fixture_tree, read_events, store_path
    fixture_tree(tmp_path)
    ag.build_tree(tmp_path / "antigravity")  # a2.collector_env points MC_ANTIGRAVITY_DIR here
    result = a2.run_collector(tmp_path, "--once", channel=False)
    assert result.returncode == 0, result.stdout
    events = read_events(store_path(tmp_path))
    kinds = {e["source"]["kind"] for e in events}
    assert {"claude.transcript", "claude.registry", "antigravity.transcript", "antigravity.summaries"} <= kinds
    ag_events = [e for e in events if e["agent"]["kind"] == "antigravity"]
    assert {e["type"] for e in ag_events} >= {"run.started", "usage", "tool.started", "error", "run.status", "run.ended"}
    assert len([e for e in ag_events if e["type"] == "usage"]) == 7
    with contextlib.closing(sqlite3.connect(f"{store_path(tmp_path).as_uri()}?mode=ro", uri=True)) as conn:
        assert dry.check_store_clean(conn) == {"at_sign": 0, "path_separator": 0, "content_fields": 0, "invalid_events": 0}
        text = "\n".join(str(v) for t in ("events", "cursors", "meta") for row in conn.execute(f"SELECT * FROM {t}") for v in row)
    log = (store_path(tmp_path).parent / collector.LOG_FILE).read_text(encoding="utf-8")
    for marker in a2.ALL_MARKERS + ag.MARKERS + ("FORBIDDEN",):
        assert marker not in text and marker not in log and marker not in result.stdout, marker
    assert "@" not in log and "\\" not in log and "/" not in log
    copies = store_path(tmp_path).parent / "tmp"  # the DB copies' folder: private, and empty once the run is over (S6)
    from core.agents import winsec
    winsec.check_private(copies)
    assert list(copies.iterdir()) == []


def test_the_collector_registers_antigravity_on_its_cadence_and_health_counts_it(tmp_path):
    root = ag.build_tree(tmp_path / "antigravity")
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        c = collector.Collector(store, {"antigravity.transcript": AntigravityTranscriptAdapter(root, salt),
                                        "antigravity.summaries": AntigravitySummariesAdapter(root, salt)},
                                cadence={"antigravity.transcript": 5.0, "antigravity.summaries": 10.0})
        c.run_once()
        health = c.health()
    sources = health["sources"]
    assert sources["antigravity.transcript"]["drift"]["events.usage"] == 7
    assert sources["antigravity.summaries"]["drift"]["db_rows"] == 5
    assert sources["antigravity.transcript"]["errors"] == 0 and sources["antigravity.summaries"]["errors"] == 0
    text = json.dumps(health)
    assert "unknown_types" not in text and "CANARY" not in text and "/" not in text.replace("lag_s", "")
    assert c.cadence["antigravity.transcript"] == 5.0 and c.cadence["antigravity.summaries"] == 10.0


def test_the_test_environment_never_points_the_collector_at_the_real_antigravity_folder(tmp_path):
    env = a2.collector_env(tmp_path)
    assert env["MC_ANTIGRAVITY_DIR"] == str(tmp_path / "antigravity")
    assert ".gemini" not in env["MC_ANTIGRAVITY_DIR"]


def test_ingest_stays_price_free(tmp_path):
    root = ag.build_tree(tmp_path / "antigravity", forbidden=False)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        ingest_once(AntigravityTranscriptAdapter(root, salt), store)
        usage = [e for e in store.iter_events() if e["type"] == "usage"]
    assert usage and all(e["data"]["cost_basis"] == "unknown" and "cost_usd" not in e["data"] for e in usage)
    assert all(e["data"]["billing"] == prices.DEFAULT_BILLING["antigravity"] == "api" for e in usage)
    assert all(prices.price_usage(e["data"], e["ts"], kind="antigravity") == prices.UNKNOWN_PRICE for e in usage)  # model other
    assert schema.COST_BASIS_RX.fullmatch("unknown")


def test_a_linked_subagent_file_is_refused_and_not_read(tmp_path, monkeypatch):
    root = ag.build_tree(tmp_path / "antigravity", forbidden=False)
    real = _fileio.lstat_file

    def as_link(path):
        if "subagents" in str(path):
            raise PermissionError("not a regular file")
        return real(path)
    monkeypatch.setattr(_fileio, "lstat_file", as_link)
    t = AntigravityTranscriptAdapter(root, Salt.fixed())
    list(t.poll(lambda cid: None))
    assert t.stats.subagent_errors >= 1 and t.children == {}
    assert t.stats.subagent_files == 0  # refused at the first look, before it counts as read (the open re-checks too)
