"""Stage 3 A2, fix round 1 (second reviewer, S1-S10): a test per finding; each fails on the code before its fix."""

import json
import os
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agents_a2_fixtures as a2
import agents_fixtures as fx
import pytest

from core.agents import channel, collector, projections, schema
from core.agents.adapters import claude_desktop_index as di
from core.agents.adapters import claude_registry as reg
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.sanitize import Sanitizer
from core.agents.store import Store

NOW = datetime(2026, 11, 15, 12, 30, tzinfo=timezone.utc)
RUN1 = schema.make_run_id("claude-code", fx.SESSION)


class Clock:
    def __init__(self, moment=NOW):
        self.moment = moment

    def __call__(self):
        return self.moment

    def advance(self, seconds):
        self.moment += timedelta(seconds=seconds)


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


def registry(tmp_path, salt, alive, clock=None, **kw):
    live = a2.FakeLiveness(alive)
    return reg.ClaudeRegistryAdapter(tmp_path / "claude", salt, clock=clock or Clock(), liveness=live, **kw), live


def ended(store):
    return [(e["run_id"], e["data"]["exit_reason"]) for e in store.iter_events() if e["type"] == "run.ended"]


def status_of(store, now=NOW):
    return projections.current_status(list(store.iter_events()), now)


# --- S1: a failed listing, a single missed poll --------------------------------------------------------------------------------
def test_s1_a_listing_error_skips_the_poll_and_ends_nothing(tmp_path, salt, store, monkeypatch):
    a2.write_registry(tmp_path / "claude", 31, fx.SESSION)
    ad, _ = registry(tmp_path, salt, {31: str(a2.FT0 + 31)})
    ingest_once(ad, store)
    real = os.scandir

    def failing(path="."):
        if str(path).endswith("sessions"):
            raise PermissionError(13, "denied")
        return real(path)
    monkeypatch.setattr(os, "scandir", failing)
    for _ in range(3):
        assert ingest_once(ad, store).batches == 0
    assert ended(store) == [] and ad.stats.listing_errors == 3
    assert ad.stats.as_counts()["listing_errors"] == 3  # visible in /health drift


def test_s1_one_missed_poll_with_a_live_process_does_not_end_the_run(tmp_path, salt, store):
    path = a2.write_registry(tmp_path / "claude", 31, fx.SESSION)
    body = path.read_bytes()
    ad, _ = registry(tmp_path, salt, {31: str(a2.FT0 + 31)})
    ingest_once(ad, store)
    path.unlink()  # a non-atomic rewrite: the file is briefly missing
    ingest_once(ad, store)
    assert ended(store) == [] and ad.stats.missed_once == 1
    path.write_bytes(body)
    ingest_once(ad, store)
    path.unlink()
    ingest_once(ad, store)
    ingest_once(ad, store)  # missing twice in a row: now it ends
    assert ended(store) == [(RUN1, "entry_removed")]


def test_s1_a_missed_file_whose_process_is_gone_ends_at_once(tmp_path, salt, store):
    path = a2.write_registry(tmp_path / "claude", 31, fx.SESSION)
    ad, live = registry(tmp_path, salt, {31: str(a2.FT0 + 31)})
    ingest_once(ad, store)
    path.unlink()
    live.alive.clear()
    ingest_once(ad, store)
    assert ended(store) == [(RUN1, "entry_removed")]


# --- S2: an instance ended by a blip reopens ---------------------------------------------------------------------------------
def test_s2_a_vanished_then_returned_instance_reopens(tmp_path, salt, store):
    clock = Clock()
    path = a2.write_registry(tmp_path / "claude", 31, fx.SESSION, status="busy")
    body = path.read_bytes()
    ad, _ = registry(tmp_path, salt, {31: str(a2.FT0 + 31)}, clock)
    ingest_once(ad, store)
    path.unlink()
    for _ in range(2):
        clock.advance(2)
        ingest_once(ad, store)
    assert status_of(store, clock.moment)[RUN1].status == "ended"
    clock.advance(2)
    path.write_bytes(body)  # the same process, the same (old) statusUpdatedAt
    ingest_once(ad, store)
    row = status_of(store, clock.moment)[RUN1]
    assert row.status == "working" and row.since == "2026-11-15T12:30:06.000Z"  # reopened at the observed time
    reopen = [e for e in store.iter_events() if e["type"] == "run.status" and e["data"].get("reason") == "reopened"]
    assert len(reopen) == 1 and ad.stats.reopened == 1
    clock.advance(2)
    ingest_once(ad, store)
    assert len([e for e in store.iter_events() if e["data"].get("reason") == "reopened"]) == 1  # once


def test_s2_a_liveness_blip_reopens(tmp_path, salt, store):
    clock = Clock()
    a2.write_registry(tmp_path / "claude", 31, fx.SESSION, status="waiting", waiting="permission prompt")
    ad, live = registry(tmp_path, salt, {31: str(a2.FT0 + 31)}, clock)
    ingest_once(ad, store)
    live.alive.clear()  # one failed liveness read
    clock.advance(2)
    ingest_once(ad, store)
    assert status_of(store, clock.moment)[RUN1].status == "ended"
    live.alive = {31: str(a2.FT0 + 31)}
    clock.advance(2)
    ingest_once(ad, store)
    row = status_of(store, clock.moment)[RUN1]
    assert row.status == "waiting_approval" and row.waiting_for == "permission prompt"
    assert projections.needs_attention(status_of(store, clock.moment), clock.moment)[0]["run_id"] == RUN1
    live.alive.clear()  # and it can end again later
    clock.advance(2)
    ingest_once(ad, store)
    assert status_of(store, clock.moment)[RUN1].status == "ended"


# --- S3: a revert is a new observation; the tracker holds exactly what the store holds ------------------------------------------
def test_s3_an_a_b_a_revert_in_the_desktop_index_is_stored(tmp_path, salt, store):
    data = tmp_path / "cdata"
    ad = di.ClaudeDesktopIndexAdapter(data, salt, clock=lambda: NOW, wall=lambda: time.time() + 10)
    path = a2.write_desktop(data, 1, fx.SESSION, permissionMode="default")
    ingest_once(ad, store)
    for mode, mtime in (("plan", 2_000_000_000), ("default", 2_000_000_100)):
        a2.write_desktop(data, 1, fx.SESSION, permissionMode=mode)
        os.utime(path, ns=(mtime * 10 ** 9, mtime * 10 ** 9))
        ingest_once(ad, store)
    infos = [e for e in store.iter_events() if e["type"] == "run.info"]
    assert [e["data"]["permission_mode"] for e in infos] == ["default", "plan", "default"]
    assert status_of(store)[RUN1].permission_mode == "default"


def test_s3_the_live_tracker_equals_a_rebuild_from_the_store(tmp_path, salt):
    data = tmp_path / "cdata"
    path = a2.write_desktop(data, 1, fx.SESSION, permissionMode="default")
    with Store(tmp_path / "s" / "e.sqlite3", salt) as store:
        ad = di.ClaudeDesktopIndexAdapter(data, salt, clock=lambda: NOW, wall=lambda: time.time() + 10)
        c = collector.Collector(store, {"claude.desktop-index": ad})
        c.run_once()
        for mode, mtime in (("plan", 2_000_000_000), ("default", 2_000_000_100), ("plan", 2_000_000_200)):
            a2.write_desktop(data, 1, fx.SESSION, permissionMode=mode)
            os.utime(path, ns=(mtime * 10 ** 9, mtime * 10 ** 9))
            c.run_once()
        oldest_info = next(e for e in store.iter_events() if e["type"] == "run.info")
        c._store_batch(di.Batch([oldest_info]))  # an old duplicate through the writer: the store drops it, so must the tracker
        live = c.tracker.snapshot(NOW)
        rebuilt = projections.StatusTracker().feed(store.iter_events()).snapshot(NOW)
        assert live == rebuilt and live[RUN1].permission_mode == "plan"


def test_s3_append_reports_the_inserted_ids(store):
    event = schema.build_event("run.status", agent_kind="claude-code", native_key=f"{RUN1}:x", ts="2026-11-15T12:00:00.000Z",
                               observed_ts="2026-11-15T12:00:00.000Z", run_id=RUN1, data={"status": "idle"},
                               source_kind="claude.registry", adapter_version="1.0.0")
    first = store.append([event])
    assert first.inserted_ids == (event["event_id"],)
    again = store.append([event])
    assert again.inserted == 0 and again.inserted_ids == ()


# --- S4: a wipe stays wiped (history), live status comes back -------------------------------------------------------------------
def test_s4_a_wipe_keeps_history_wiped_and_brings_back_only_live_runs(tmp_path, salt):
    claude, data = tmp_path / "claude", tmp_path / "cdata"
    a2.write_registry(claude, 31, fx.SESSION, status="busy")  # alive
    a2.write_registry(claude, 32, fx.SESSION2, status="idle")  # a stale dead file
    a2.write_desktop(data, 1, fx.SESSION)  # the live run's desktop session
    a2.write_desktop(data, 2, fx.SESSION2)  # history
    a2.write_desktop(data, 3, fx.SESSION3)  # history
    with Store(tmp_path / "s" / "e.sqlite3", salt) as store:
        registry_ad = reg.ClaudeRegistryAdapter(claude, salt, clock=lambda: NOW,
                                                liveness=a2.FakeLiveness({31: str(a2.FT0 + 31)}))
        desk = di.ClaudeDesktopIndexAdapter(data, salt, clock=lambda: NOW, wall=lambda: time.time() + 10)
        c = collector.Collector(store, {"claude.registry": registry_ad, "claude.desktop-index": desk})
        c.run_once()
        assert store.count() > 0
        c.submit("wipe")
        c.run_once()  # adapters first (nothing new), then the wipe
        c.run_once()
        c.run_once()
        back = list(store.iter_events())
    runs = {e["run_id"] for e in back}
    assert runs == {RUN1}, "only the live run comes back"
    assert {e["type"] for e in back} == {"run.started", "run.status", "run.info"}
    assert not any(e["type"] == "run.ended" for e in back)


# --- S5 is tested in test_agents_channel.py (the slots come back while idle sockets stay open) ------------------------------------
# --- S6: same-size in-place rewrites ------------------------------------------------------------------------------------------
def test_s6_a_same_size_rewrite_within_the_racy_window_is_seen(tmp_path, salt, store):
    path = a2.write_registry(tmp_path / "claude", 31, fx.SESSION, status="busy", status_at=a2.T0_MS + 1000)
    ad, _ = registry(tmp_path, salt, {31: str(a2.FT0 + 31)})
    ingest_once(ad, store)
    st = path.stat()
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["status"], doc["statusUpdatedAt"] = "idle", a2.T0_MS + 2000  # "busy" -> "idle": the same length
    path.write_text(json.dumps(doc), encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))  # the same mtime: the stat signature cannot tell
    assert path.stat().st_size == st.st_size
    ingest_once(ad, store)
    assert status_of(store)[RUN1].status == "idle"


def test_s6_an_old_unchanged_file_is_trusted_but_reread_every_so_often(tmp_path, salt, store):
    path = a2.write_registry(tmp_path / "claude", 31, fx.SESSION, status="busy")
    mono = [0.0]
    ad, _ = registry(tmp_path, salt, {31: str(a2.FT0 + 31)}, wall=lambda: time.time() + 10, mono=lambda: mono[0])
    ingest_once(ad, store)
    st = path.stat()
    ingest_once(ad, store)
    assert ad.stats.unchanged_files == 1 and ad.stats.files_read == 1
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc["status"], doc["statusUpdatedAt"] = "idle", a2.T0_MS + 2000
    path.write_text(json.dumps(doc), encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    ingest_once(ad, store)  # trusted (signature equal, old mtime): still "working"
    assert status_of(store)[RUN1].status == "working"
    mono[0] += reg.REREAD_S
    ingest_once(ad, store)  # re-read anyway
    assert status_of(store)[RUN1].status == "idle" and ad.stats.files_read == 2


def test_s6_the_desktop_index_applies_the_same_rule(tmp_path, salt, store):
    data = tmp_path / "cdata"
    path = a2.write_desktop(data, 1, fx.SESSION, permissionMode="default")
    ad = di.ClaudeDesktopIndexAdapter(data, salt, clock=lambda: NOW)  # real wall clock: the file is "racy"
    ingest_once(ad, store)
    st = path.stat()
    text = path.read_text(encoding="utf-8").replace('"default"', '"plan"   ', 1)  # same size
    path.write_text(text, encoding="utf-8")
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    ingest_once(ad, store)
    assert ad.stats.files_read == 2


# --- S7: Content-Length must be ASCII digits -----------------------------------------------------------------------------------
@pytest.fixture
def server():
    srv = channel.ChannelServer(0, [channel.Route("POST", "/wipe", channel.AppPrincipal(b"k" * 32), lambda r: (200, {}))])
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("length", ["²", "٢", "1²", "+2", "2.0", "1234567890"])
def test_s7_a_non_ascii_or_overlong_content_length_is_400_not_500(server, length):
    p = server.port
    head = (f"POST /wipe HTTP/1.1\r\nHost: 127.0.0.1:{p}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {length}\r\n\r\n").encode("latin-1", "replace") + b"{}"  # http.server decodes latin-1
    with socket.create_connection(("127.0.0.1", p), timeout=5) as sock:
        sock.sendall(head)
        reply = sock.recv(4096)
    assert reply.split(b" ")[1] == b"400"


# --- S8: version strings -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value, kept", [
    ("2.1.321", True), ("2.1.309", True), ("1.0", True), ("3", True), ("2.1.321-beta.2", True), ("2.0.0-rc1", True),
    ("1.0-AcmeMergerCodename", False), ("1.0+acme", False), ("1.0.acmesecret", False), ("2.1.321-beta.2x", False),
    ("1.0-", False), ("v1.0", False),
])
def test_s8_versions_with_a_free_text_suffix_are_other(value, kept):
    san = Sanitizer(Salt.fixed())
    assert (san.text(value, schema.VERSION_RX, "agent.version") == value) is kept


def test_s8_a_word_in_a_version_never_reaches_the_store(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 31, fx.SESSION, version="1.0-AcmeMergerCodename")
    ad, _ = registry(tmp_path, salt, {31: str(a2.FT0 + 31)})
    ingest_once(ad, store)
    dump = "\n".join(body for (body,) in store._conn.execute("SELECT body FROM events"))
    assert "Acme" not in dump and ad.sanitizer.other_by_field["agent.version"] == 1


# --- S9: hard links, the live pid after a resume, two live claimants ------------------------------------------------------------
def test_s9a_a_hard_linked_registry_file_is_refused(tmp_path, salt, store):
    folder = tmp_path / "claude" / "sessions"
    folder.mkdir(parents=True)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(a2.registry_doc(31, fx.SESSION)), encoding="utf-8")
    try:
        os.link(target, folder / "31.json")
    except OSError:
        pytest.skip("hard links are not available here")
    ad, _ = registry(tmp_path, salt, {31: str(a2.FT0 + 31)})
    ingest_once(ad, store)
    assert list(store.iter_events()) == [] and ad.stats.hardlinked == 1


def test_s9b_the_live_pid_after_a_resume_is_readable(tmp_path, salt, store):
    clock = Clock()
    path = a2.write_registry(tmp_path / "claude", 31, fx.SESSION)
    ad, live = registry(tmp_path, salt, {31: str(a2.FT0 + 31)}, clock)
    ingest_once(ad, store)
    path.unlink()
    live.alive = {32: str(a2.FT0 + 32)}
    clock.advance(5)
    ingest_once(ad, store)
    a2.write_registry(tmp_path / "claude", 32, fx.SESSION, status_at=a2.T0_MS + 1000)
    clock.advance(5)
    ingest_once(ad, store)
    row = status_of(store, clock.moment)[RUN1]
    assert row.status == "working" and row.pid == 32
    started = [e for e in store.iter_events() if e["type"] == "run.started"]
    assert started[0]["data"]["pid"] == 31  # run.started keeps the first pid: the observation carries the live one


def test_s9c_two_live_claimants_pick_the_newest_process_every_time(tmp_path, salt, store):
    a2.write_registry(tmp_path / "claude", 40, fx.SESSION, status="busy", proc_start=a2.FT0 + 100,
                      updated=a2.T0_MS + 9000)
    a2.write_registry(tmp_path / "claude", 41, fx.SESSION, status="idle", proc_start=a2.FT0 + 200,
                      updated=a2.T0_MS + 1000)
    ad, _ = registry(tmp_path, salt, {40: str(a2.FT0 + 100), 41: str(a2.FT0 + 200)})
    for _ in range(3):
        ingest_once(ad, store)
    statuses = [e["data"]["status"] for e in store.iter_events() if e["type"] == "run.status"]
    assert statuses == ["idle"]  # the newer process (41) wins, despite the older file's later write; no alternation


# --- S10: a valid shape hash on a started run is not drift -----------------------------------------------------------------------
def test_s10_valid_shape_hashes_are_not_counted_as_other(tmp_path, salt, store):
    root = tmp_path / "claude"
    path = fx.write_jsonl(fx.main_path(root), fx.session_records())
    adapter = ClaudeTranscriptAdapter(root, salt)
    ingest_once(adapter, store, force_flush=True)  # the run has started (with its shape hash)
    assert any(e["type"] == "run.started" and e["link"] is None for e in store.iter_events())
    before = adapter.sanitizer.other_by_field["harness_shape_hash"]
    later = [fx.api_request(800 + i, 40 + i, shape="ab" * 32) for i in range(5)]  # valid hashes AFTER the start
    fx.append_jsonl(path, later + [fx.api_request(900, 60, shape="NOT-A-HASH")])
    ingest_once(adapter, store, force_flush=True)
    assert adapter.sanitizer.other_by_field["harness_shape_hash"] - before == 1  # only the malformed one
