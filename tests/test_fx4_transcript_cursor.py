"""Stage 5.2 FX4, the transcript cursor (docs/briefs/s5-2-fx-d9-fixes.md, FX4; source: the D9 chaos report, case C/C2).

Before FX4 every read window's cursor carried the WHOLE file's size and mtime though only part of the file was read, so a
pass cut short between two windows (a kill, a crash, a restart, a failed store write, a clean stop) left a cursor that said
"unchanged": the rest of a finished transcript was never stored. Now only the window that reaches the file's end says the
file's size; a window short of the end says the offset it reached. A cursor stored before the fix (offset short of its
stamp) is read on from its offset once per process, which heals the gaps already stored. A partial last line still waits.

The first two tests are copied from the chaos run (`tests/test_d9_chaos.py` in its worktree), unchanged in substance.
Synthetic transcripts only (shape: counts, order, field names). Only test collectors (port 8790, temp secret dirs and
homes); every child goes through tests/children.py (via agents_a2_fixtures).
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

import agents_a2_fixtures as a2
import agents_antigravity_fixtures as ag
import agents_fixtures as fx
from core.agents import collector
from core.agents.adapters import antigravity as agm
from core.agents.adapters import claude_transcript as ct
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store, StoreReader

pytestmark = pytest.mark.timeout(400)
CH_PORT = 8790  # the chaos run's test collector port: never the real collector's


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


# --- realistic transcript shapes: long sessions, many turns, unique ids and times (shape only, synthetic text) -----------
def session_lines(session: str, turns: int, base: int = 0) -> list[dict]:
    """One long session: `turns` repeats of the fixture turn (prompt, request, a response split over three records, a tool
    call with a permission decision, two API retries, the final answer, ignored record types), each with its own message
    ids, tool id and minute, so nothing collapses into one event."""
    out = []
    for turn in range(turns):
        for rec in fx.session_records(session, base=base + turn * 20):
            if rec.get("type") == "assistant":
                rec = dict(rec, message=dict(rec["message"], id=f"{rec['message']['id']}_{turn}"))
                rec["requestId"] = fx.req_id(rec["message"]["id"])
            text = json.dumps(rec).replace("T12:00:", f"T{12 + turn // 60:02d}:{turn % 60:02d}:").replace(
                "toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5", f"toolu_01Hx7kQ2mN9pR4sT6vW8yZ{turn:04d}")
            out.append(json.loads(text))
    return out


def _unsalted(value, key=None):
    """Two collectors with their own temp secret dirs have their own salts: salted values (an "h:" hash, the transcript's
    salted cursor id) differ between them and are compared as placeholders."""
    if key == "transcript":
        return "*"
    if isinstance(value, dict):
        return {k: _unsalted(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_unsalted(v) for v in value]
    if isinstance(value, str) and value.startswith("h:"):
        return "h:*"
    return value


def shape(events) -> Counter:
    return Counter((e["type"], e["ts"], e["run_id"], json.dumps(_unsalted(e["data"]), sort_keys=True)) for e in events)


def store_path(tmp: Path) -> Path:
    return tmp / "mc" / "agents" / "events.sqlite3"


def stored_events(tmp: Path) -> list[dict]:
    reader = StoreReader.open(store_path(tmp))
    if reader is None:
        return []
    with reader:
        return list(reader.iter_events())


# --- 1. the chaos cases, copied ---------------------------------------------------------------------------------------------
def test_a_collector_killed_part_way_through_a_long_transcript_stores_the_rest_after_its_restart(tmp_path):
    """The chaos case as it happened: a test collector (port 8790, temp secret dir) killed while it backfills one long,
    finished session (600 turns: several read windows), then started again. A clean run of the same tree stores 4801
    events (1200 usage); before FX4 the restarted one stayed at what it had at the kill, on every later pass."""
    ref, chaos = tmp_path / "ref", tmp_path / "chaos"
    fx.write_jsonl(fx.main_path(ref / "claude", fx.uid(0x7000)), session_lines(fx.uid(0x7000), 600))
    shutil.copytree(ref / "claude", chaos / "claude")
    done = a2.run_collector(ref, "--once", channel=False, timeout=200)
    assert done.returncode == 0, done.stdout[-1500:]
    want = shape(stored_events(ref))
    total = sum(want.values())

    proc = a2.start_collector(chaos, port=CH_PORT)
    try:
        a2.wait_for(lambda: 0 < len(stored_events(chaos)) < total, timeout=60, interval=0.002)
        proc.kill()  # by its own handle
        proc.wait(timeout=10)
    finally:
        a2.stop(proc)
    at_kill = len(stored_events(chaos))  # counted after the kill: a kill that came too late fails here, never passes
    assert 0 < at_kill < total, f"the kill did not land part way through the transcript ({at_kill} of {total})"
    for _ in range(2):  # the restart, and one more pass: the file has not changed since
        again = a2.run_collector(chaos, "--once", channel=False, timeout=200)
        assert again.returncode == 0, again.stdout[-1500:]
    got = shape(stored_events(chaos))
    missing = want - got
    assert not missing, (f"{sum(missing.values())} of {total} events never stored after the restart "
                         f"({dict(Counter(k[0] for k in missing.elements()))})")
    assert got == want  # and nothing twice


@pytest.mark.parametrize("fail_at", [3, 15])
def test_a_store_write_that_fails_part_way_through_a_transcript_loses_no_events(tmp_path, fail_at):
    """The same root cause in process, without a kill: the store refuses one batch ("database or disk is full") in the
    middle of a file (batch 3 or 15 of a 30-session tree, 40 lines a batch), then has room again. Every later pass must
    store what that batch held; before FX4 the rest of that file was never stored."""
    claude = tmp_path / "claude"
    for n in range(30):
        fx.write_jsonl(fx.main_path(claude, fx.uid(0x5000 + n)), session_lines(fx.uid(0x5000 + n), 8, base=n * 1000))

    def build(folder: Path):
        salt = Salt.fixed()
        store = Store(folder / "events.sqlite3", salt)
        adapter = ClaudeTranscriptAdapter(claude, salt, batch_lines=40, batch_bytes=64 * 1024)
        return collector.Collector(store, {"claude.transcript": adapter}), store

    ref_c, ref_store = build(tmp_path / "ref")
    ref_c.run_once()
    chaos_c, chaos_store = build(tmp_path / "chaos")
    real = chaos_store.append
    calls = {"n": 0}

    def disk_full_once(events, cursor=None, **kw):
        calls["n"] += 1
        if calls["n"] == fail_at:
            raise sqlite3.OperationalError("database or disk is full")
        return real(events, cursor, **kw)
    chaos_store.append = disk_full_once
    chaos_c.run_once()
    assert calls["n"] == fail_at  # the failure happened (and ended that pass: the next pass starts from the cursors)
    chaos_store.append = real
    for _ in range(3):
        chaos_c.run_once()
    want, got = shape(ref_store.iter_events()), shape(chaos_store.iter_events())
    missing = want - got
    try:
        assert not missing, (f"{sum(missing.values())} events never stored "
                             f"({dict(Counter(k[0] for k in missing.elements()))})")
        assert got == want
    finally:
        ref_store.close()
        chaos_store.close()


# --- 2. in process: a kill inside a pass, replayed window by window ---------------------------------------------------------
def cut_pass(adapter, store, keep: int) -> int:
    """One pass that stores the first `keep` batches of real windows and then stops, as a kill between two windows does:
    the generator is closed, nothing after it is stored. Returns how many batches were stored."""
    stored = 0
    gen = adapter.poll(store.get_cursor)
    try:
        for batch in gen:
            if batch.cursor is None:  # a pause between files (5.2 HL), not a window
                continue
            if stored == keep:
                break
            store.append(batch.events, batch.cursor)
            stored += 1
    finally:
        gen.close()
    return stored


def claude_tree(root: Path, sessions: int = 2, turns: int = 30) -> Path:
    claude = root / "claude"
    for n in range(sessions):
        fx.write_jsonl(fx.main_path(claude, fx.uid(0x6100 + n)), session_lines(fx.uid(0x6100 + n), turns, base=n * 1000))
    return claude


def claude_adapter(claude: Path, salt):
    return ClaudeTranscriptAdapter(claude, salt, batch_lines=25, batch_bytes=64 * 1024)


def claude_reference(claude: Path) -> Counter:
    salt = Salt.fixed()
    with Store(":memory:", salt) as ref:
        ingest_once(claude_adapter(claude, salt), ref)
        return shape(ref.iter_events())


@pytest.mark.parametrize("keep", [1, 2, 7])
@pytest.mark.parametrize("restart", [True, False], ids=["restart", "same-process"])
def test_a_pass_killed_between_two_windows_stores_the_rest_on_the_next_pass(tmp_path, keep, restart):
    """A pass stopped after window 1, 2 or 7 of a 300-line session (25 lines a window), then the next pass: by a new
    adapter (a restart: nothing in memory) or the same one (a clean stop and the next poll). Every event a clean pass
    stores is stored once, and a third pass reads nothing more."""
    claude = claude_tree(tmp_path)
    want = claude_reference(claude)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        first = claude_adapter(claude, salt)
        assert cut_pass(first, store, keep) == keep
        assert 0 < sum(shape(store.iter_events()).values()) < sum(want.values())
        again = claude_adapter(claude, salt) if restart else first
        ingest_once(again, store)
        assert shape(store.iter_events()) == want
        read_before = again.stats.files_read
        ingest_once(again, store)
        assert again.stats.files_read == read_before  # settled: not read again
        assert shape(store.iter_events()) == want


def test_a_cursor_cut_short_says_the_offset_it_reached_and_a_finished_one_the_files_size(tmp_path):
    """The stamp contract the next pass compares against: a window short of the end is stamped with its own offset (so the
    file reads as changed), the window that reaches the end with the file's own size (so it reads as unchanged)."""
    claude = claude_tree(tmp_path, sessions=1)
    path = fx.main_path(claude, fx.uid(0x6100))
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        adapter = claude_adapter(claude, salt)
        cut_pass(adapter, store, 2)
        (cur,) = list(_cursors(store))
        assert 0 < cur.offset == cur.size < path.stat().st_size
        ingest_once(adapter, store)
        (cur,) = list(_cursors(store))
        assert cur.offset == cur.size == path.stat().st_size


def _cursors(store):
    ids = [row[0] for row in store._conn.execute("SELECT cursor_id FROM cursors")]
    return [store.get_cursor(i) for i in ids]


# --- 3. the partial last line still waits -----------------------------------------------------------------------------------
def test_a_partial_last_line_after_several_windows_waits_without_a_reread_and_is_stored_once_complete(tmp_path):
    """A 300-line session whose last line is half-written: the pass reads every window and holds the half line back.
    The same process's next pass does not open the file again (unchanged); a restart reads on from the offset once
    (one tail read, no event) and then waits too; the finished line is stored once, as one more record."""
    claude = claude_tree(tmp_path, sessions=1)
    path = fx.main_path(claude, fx.uid(0x6100))
    whole = path.read_bytes()
    last_start = whole.rstrip(b"\n").rfind(b"\n") + 1
    half = len(whole) - (len(whole) - last_start) // 2
    path.write_bytes(whole[:half])  # the last record cut in the middle: no newline at the end
    want = claude_reference_from(path, whole, claude)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        adapter = claude_adapter(claude, salt)
        ingest_once(adapter, store, force_flush=True)
        stored = sum(shape(store.iter_events()).values())
        (cur,) = _cursors(store)
        assert cur.offset == last_start and cur.size == half  # held back, stamped with the whole size
        for _ in range(3):
            read = adapter.stats.files_read
            ingest_once(adapter, store, force_flush=True)
            assert adapter.stats.files_read == read  # waits: no re-read in a loop
        restarted = claude_adapter(claude, salt)
        ingest_once(restarted, store, force_flush=True)
        assert restarted.stats.files_read == 1 and restarted.stats.malformed_lines == 0  # the one tail read
        ingest_once(restarted, store, force_flush=True)
        assert restarted.stats.files_read == 1  # then waits as well
        assert sum(shape(store.iter_events()).values()) == stored
        path.write_bytes(whole)  # the writer finishes the line
        ingest_once(restarted, store, force_flush=True)
        assert shape(store.iter_events()) == want


def claude_reference_from(path: Path, whole: bytes, claude: Path) -> Counter:
    """What a clean pass stores from the finished file (the half file is put back afterwards)."""
    half = path.read_bytes()
    path.write_bytes(whole)
    try:
        salt = Salt.fixed()
        with Store(":memory:", salt) as ref:
            ingest_once(claude_adapter(claude, salt), ref, force_flush=True)
            return shape(ref.iter_events())
    finally:
        path.write_bytes(half)


# --- 4. a cursor stored before FX4: the gap heals after the update ----------------------------------------------------------
def test_a_cursor_stored_before_the_fix_with_the_whole_files_stamp_is_read_on_after_a_restart(tmp_path):
    """The gap an old collector left: a cut pass whose cursor carries the whole file's size and mtime with a part-way
    offset (what every window stored before FX4). The updated adapter's first pass reads on from that offset once and
    stores the rest; nothing twice."""
    claude = claude_tree(tmp_path)
    want = claude_reference(claude)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        cut_pass(claude_adapter(claude, salt), store, 3)
        for cur in _cursors(store):  # rewrite each stored cursor as the old code stamped it
            st = _path_of(claude, cur, salt).stat()
            store.append([], replace(cur, size=st.st_size, mtime_ns=st.st_mtime_ns))
        assert sum(shape(store.iter_events()).values()) < sum(want.values())
        ingest_once(claude_adapter(claude, salt), store)
        assert shape(store.iter_events()) == want


def _path_of(claude: Path, cur, salt) -> Path:
    adapter = claude_adapter(claude, salt)
    for src in adapter.discover():
        if adapter.cursor_id(src) == cur.cursor_id:
            return Path(src.path)
    raise AssertionError("no file for the cursor")


# --- 5. the Antigravity transcript adapter: the same rule -------------------------------------------------------------------
def ag_tree(root: Path, steps: int = 120) -> Path:
    tree = root / "ag"
    ag.write_steps(tree, ag.CONV1, [ag.step(0, "USER_INPUT")] + [
        ag.step(i, "PLANNER_RESPONSE", second=i % 60, tokens=(i, 0, i)) for i in range(1, steps)])
    return tree


def ag_adapter(tree: Path, salt):
    return agm.AntigravityTranscriptAdapter(tree, salt, batch_lines=10)


def ag_reference(tree: Path) -> Counter:
    salt = Salt.fixed()
    with Store(":memory:", salt) as ref:
        ingest_once(ag_adapter(tree, salt), ref)
        return shape(ref.iter_events())


@pytest.mark.parametrize("keep", [1, 5])
@pytest.mark.parametrize("restart", [True, False], ids=["restart", "same-process"])
def test_an_antigravity_pass_killed_between_two_windows_stores_the_rest_on_the_next_pass(tmp_path, keep, restart):
    """Antigravity's transcript reader stamped every window with the whole file too: a 120-step transcript (10 lines a
    window) cut after window 1 or 5 is stored whole by the next pass, nothing twice, then left alone."""
    tree = ag_tree(tmp_path)
    want = ag_reference(tree)
    assert sum(1 for k in want.elements() if k[0] == "usage") == 119
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        first = ag_adapter(tree, salt)
        assert cut_pass(first, store, keep) == keep
        assert sum(shape(store.iter_events()).values()) < sum(want.values())
        again = ag_adapter(tree, salt) if restart else first
        ingest_once(again, store)
        assert shape(store.iter_events()) == want
        read = again.stats.files_read
        ingest_once(again, store)
        assert again.stats.files_read == read


def test_an_antigravity_cursor_cut_short_says_the_offset_it_reached_and_a_finished_one_the_files_size(tmp_path):
    """The stamp contract on the Antigravity reader too (the one-time read-on would otherwise hide an old whole-file stamp
    until the process has spent it)."""
    tree = ag_tree(tmp_path)
    path = ag.transcript_path(tree, ag.CONV1)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        adapter = ag_adapter(tree, salt)
        cut_pass(adapter, store, 4)
        (cur,) = _cursors(store)
        assert 0 < cur.offset == cur.size < path.stat().st_size
        ingest_once(adapter, store)
        (cur,) = _cursors(store)
        assert cur.offset == cur.size == path.stat().st_size


def test_an_antigravity_store_write_that_fails_part_way_loses_no_events(tmp_path):
    """A failed store write in the middle of an Antigravity transcript (batch 4 of 12), then room again."""
    tree = ag_tree(tmp_path)
    want = ag_reference(tree)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        adapter = ag_adapter(tree, salt)
        real, calls = store.append, {"n": 0}

        def disk_full_once(events, cursor=None, **kw):
            calls["n"] += 1
            if calls["n"] == 4:
                raise sqlite3.OperationalError("database or disk is full")
            return real(events, cursor, **kw)
        store.append = disk_full_once
        with pytest.raises(sqlite3.OperationalError):
            ingest_once(adapter, store)
        store.append = real
        for _ in range(2):
            ingest_once(adapter, store)
        assert shape(store.iter_events()) == want


def test_an_antigravity_cursor_stored_before_the_fix_is_read_on_and_a_partial_line_waits(tmp_path):
    """An old Antigravity cursor (whole-file stamp, part-way offset) is read on from once after the update; then a half
    line at the end waits (the same process does not read it again) and is stored once complete."""
    tree = ag_tree(tmp_path)
    want = ag_reference(tree)
    path = ag.transcript_path(tree, ag.CONV1)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        cut_pass(ag_adapter(tree, salt), store, 3)
        (cur,) = _cursors(store)
        st = path.stat()
        store.append([], replace(cur, size=st.st_size, mtime_ns=st.st_mtime_ns))
        adapter = ag_adapter(tree, salt)
        ingest_once(adapter, store)
        assert shape(store.iter_events()) == want
        done = json.dumps(ag.step(120, "PLANNER_RESPONSE", second=0, tokens=(7, 0, 7))).encode()
        with open(path, "ab") as handle:
            handle.write(done[:30])
        ingest_once(adapter, store)
        read = adapter.stats.files_read
        for _ in range(2):
            ingest_once(adapter, store)
        assert adapter.stats.files_read == read  # the half line waits
        assert adapter.stats.malformed_lines == 0
        with open(path, "ab") as handle:
            handle.write(done[30:] + b"\n")
        ingest_once(adapter, store)
        usage = [e for e in store.iter_events() if e["type"] == "usage"]
        assert len(usage) == 120 and sum(1 for e in usage if e["data"]["input"] == 7) == 2  # step 7 and step 120


def test_an_antigravity_partial_last_line_read_by_this_process_is_not_read_again_until_it_grows(tmp_path):
    """A transcript first seen with a half-written last line: read once to its end, then left alone (no tail re-read)
    while it stays the same; a new process reads that tail once (no event)."""
    tree = ag_tree(tmp_path, steps=30)
    path = ag.transcript_path(tree, ag.CONV1)
    done = json.dumps(ag.step(30, "PLANNER_RESPONSE", second=0, tokens=(7, 0, 7))).encode()
    with open(path, "ab") as handle:
        handle.write(done[:30])
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        adapter = ag_adapter(tree, salt)
        for _ in range(3):
            ingest_once(adapter, store)
        assert adapter.stats.files_read == 1 and adapter.stats.unchanged_files == 2
        restarted = ag_adapter(tree, salt)
        for _ in range(2):
            ingest_once(restarted, store)
        assert restarted.stats.files_read == 1 and restarted.stats.malformed_lines == 0
        assert len([e for e in store.iter_events() if e["type"] == "usage"]) == 29


# --- 6. self-review additions: a failed read-on, a settled store, a window that ends at the file's end, a subagent -------
def _make_pre_fix(store, files_of):
    """Rewrite every stored cursor as the code before FX4 stamped it: the whole file's size and mtime."""
    for cur in _cursors(store):
        st = files_of(cur).stat()
        store.append([], replace(cur, size=st.st_size, mtime_ns=st.st_mtime_ns))


@pytest.mark.parametrize("kind", ["claude", "antigravity"])
def test_a_read_on_from_an_old_cursor_whose_store_write_fails_is_tried_again_on_the_next_pass(tmp_path, kind):
    """The heal read's first write fails ("database or disk is full"); the same process's next passes must still read on
    (the cursor is not marked done before its batch is stored), and nothing is stored twice."""
    salt = Salt.fixed()
    if kind == "claude":
        root = claude_tree(tmp_path)
        want, make = claude_reference(root), lambda: claude_adapter(root, salt)
        files_of = lambda cur: _path_of(root, cur, salt)  # noqa: E731
    else:
        root = ag_tree(tmp_path)
        want, make = ag_reference(root), lambda: ag_adapter(root, salt)
        files_of = lambda cur: ag.transcript_path(root, ag.CONV1)  # noqa: E731
    with Store(":memory:", salt) as store:
        cut_pass(make(), store, 3)
        _make_pre_fix(store, files_of)
        adapter = make()
        real, calls = store.append, {"n": 0}

        def disk_full_first(events, cursor=None, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database or disk is full")
            return real(events, cursor, **kw)
        store.append = disk_full_first
        with pytest.raises(sqlite3.OperationalError):
            ingest_once(adapter, store)
        store.append = real
        for _ in range(2):
            ingest_once(adapter, store, force_flush=True)
        assert shape(store.iter_events()) == want


@pytest.mark.parametrize("kind", ["claude", "antigravity"])
def test_a_new_process_on_a_settled_store_opens_no_file(tmp_path, kind):
    """Every file read to its end (offset equal to the stamp): a restarted adapter opens none of them (no tail read for a
    cursor that is not short of its stamp), even with the in-memory skip cache bypassed (force_flush)."""
    salt = Salt.fixed()
    if kind == "claude":
        root = claude_tree(tmp_path, sessions=3)
        make = lambda: claude_adapter(root, salt)  # noqa: E731
    else:
        root = ag_tree(tmp_path)
        make = lambda: ag_adapter(root, salt)  # noqa: E731
    with Store(":memory:", salt) as store:
        ingest_once(make(), store)
        before = sum(shape(store.iter_events()).values())
        restarted = make()
        ingest_once(restarted, store, force_flush=True)
        assert restarted.stats.files_read == 0
        assert restarted.stats.unchanged_files == (3 if kind == "claude" else 1)
        assert sum(shape(store.iter_events()).values()) == before


def sub_tree(root: Path) -> Path:
    """A finished session with one long finished subagent (120 turn ends, meta.json says finished) and a main transcript
    of 280 lines: with 40 lines a window, every file's last window ends exactly at the file's end."""
    claude = root / "claude"
    fx.write_jsonl(fx.main_path(claude), session_lines(fx.SESSION, 20))
    fx.write_jsonl(fx.sub_path(claude), [
        fx.assistant(5000 + k, 10 + k, f"msg_01SubSynthetic{k:06d}", stop="end_turn", use=fx.usage(k + 1, 1, 0, 0),
                     isSidechain=True, agentId=fx.AGENT) for k in range(120)])
    fx.write_meta(claude)
    return claude


def sub_adapter(claude: Path, salt):
    return ClaudeTranscriptAdapter(claude, salt, batch_lines=40, batch_bytes=1 << 20, sub_quiet_s=0)


def sub_reference(claude: Path) -> Counter:
    salt = Salt.fixed()
    with Store(":memory:", salt) as ref:
        ingest_once(sub_adapter(claude, salt), ref)
        return shape(ref.iter_events())


def test_a_pass_cut_right_after_a_window_that_ends_at_the_files_end_still_ends_the_subagent(tmp_path):
    """The window that fills its batch on the file's last line stops before it sees the end: its stamp (its offset) then
    equals the file's size, so the next pass finds the file unchanged and its no-change path must still end the finished
    subagent, as the read to the end would have. Every event of a clean pass, once; then nothing is read again."""
    claude = sub_tree(tmp_path)
    sub = fx.sub_path(claude)
    assert len(sub.read_bytes().splitlines()) == 120 and len(fx.main_path(claude).read_bytes().splitlines()) == 280
    want = sub_reference(claude)
    assert sum(1 for k in want.elements() if k[0] == "run.ended") >= 1
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        adapter = sub_adapter(claude, salt)
        gen = adapter.poll(store.get_cursor)
        try:
            for batch in gen:
                if batch.cursor is None:
                    continue
                store.append(batch.events, batch.cursor)
                if batch.cursor.offset == sub.stat().st_size:  # the subagent's last window: cut here
                    break
        finally:
            gen.close()
        cur = next(c for c in _cursors(store) if c.offset == sub.stat().st_size)
        assert cur.size == cur.offset  # stamped with its offset, which is the file's size
        restarted = sub_adapter(claude, salt)
        ingest_once(restarted, store)
        assert shape(store.iter_events()) == want
        read = restarted.stats.files_read
        ingest_once(restarted, store, force_flush=True)
        assert restarted.stats.files_read == read and shape(store.iter_events()) == want


def test_a_healed_subagent_ends_again_at_its_real_end_as_a_resumed_one_does(tmp_path, monkeypatch):
    """The side effect of healing an old gap in a finished subagent: the code before FX4 ended it at the time of the last
    line it had read (its no-change path ran on every pass). The read on stores the rest and ends it once more at its real
    end, the newest end, which is what the board reads (projections: a later run.ended wins), as for a resumed
    subagent. Exactly one extra run.ended, earlier than the real one; every other event as a clean pass."""
    claude = sub_tree(tmp_path)
    sub = fx.sub_path(claude)
    want = sub_reference(claude)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        adapter = sub_adapter(claude, salt)
        gen = adapter.poll(store.get_cursor)
        try:
            for batch in gen:  # store up to the subagent's first window, then stop
                if batch.cursor is None:
                    continue
                store.append(batch.events, batch.cursor)
                if 0 < batch.cursor.offset < sub.stat().st_size and batch.cursor.size == batch.cursor.offset \
                        and any(e["type"] == "usage" and e["data"].get("input") == 1 for e in batch.events):
                    break
        finally:
            gen.close()
        _make_pre_fix(store, lambda cur: _path_of(claude, cur, salt))
        monkeypatch.setattr(ct, "_tail_due", lambda *_a: False)  # the code before FX4: the no-change path only
        ingest_once(sub_adapter(claude, salt), store)
        early = [e for e in store.iter_events() if e["type"] == "run.ended"]
        assert len(early) == 1  # ended at the gap
        monkeypatch.undo()
        ingest_once(sub_adapter(claude, salt), store)
        got = shape(store.iter_events())
        extra = got - want
        assert not (want - got)
        assert [k[0] for k in extra.elements()] == ["run.ended"]
        ends = sorted(e["ts"] for e in store.iter_events() if e["type"] == "run.ended" and e["run_id"] == early[0]["run_id"])
        assert len(ends) == 2 and ends[0] == early[0]["ts"]
        assert ends[-1] == max(k[1] for k in want.elements() if k[0] == "run.ended" and k[2] == early[0]["run_id"])


# --- 7. fix round: the realistic heal, nothing raised by old history, the other runners' scope rule ---------------------
def test_a_realistic_heal_cut_by_two_restarts_ends_equal_to_a_clean_read(tmp_path, monkeypatch):
    """The user's shape: 4 long sessions (40 turns each), a collector stopped after a different number of windows in
    each, the cursors as the code before FX4 left them (whole-file stamps). After the update, the heal itself is cut by
    two restarts; then one full pass equals a clean read (nothing missing, nothing twice), and a further restart opens
    no file."""
    claude = claude_tree(tmp_path, sessions=4, turns=40)
    want = claude_reference(claude)
    salt = Salt.fixed()
    with Store(":memory:", salt) as store:
        monkeypatch.setattr(ct, "_tail_due", lambda *_a: False)  # the code before FX4: a gapped file reads unchanged
        for keep in (2, 5, 9, 3):  # each stop lands in the next file, after another number of windows
            cut_pass(claude_adapter(claude, salt), store, keep)
            _make_pre_fix(store, lambda cur: _path_of(claude, cur, salt))
        monkeypatch.undo()
        short = [c for c in _cursors(store) if c.offset < c.size]
        assert len(short) == 4  # every session with a gap of its own
        assert len({c.offset for c in short}) == 4
        missing_before = sum((want - shape(store.iter_events())).values())
        assert missing_before > 0
        for keep in (3, 4):  # the heal, stopped twice by a restart
            cut_pass(claude_adapter(claude, salt), store, keep)
        ingest_once(claude_adapter(claude, salt), store)
        got = shape(store.iter_events())
        assert sum((got - want).values()) == 0 and sum((want - got).values()) == 0
        settled = claude_adapter(claude, salt)
        ingest_once(settled, store, force_flush=True)
        assert settled.stats.files_read == 0


def test_a_heal_that_delivers_old_turn_ends_and_an_old_subagent_end_raises_nothing(tmp_path, monkeypatch):
    """A restart hours after a gapped session (more than the stale window after its last line): the heal stores its
    old turn ends and its subagent's real end, and nothing is raised for them: no Your-turn entry (so no "finished"
    alert), no open alert, as before the heal. Control: the same clean history read right after it ended does list the
    session, so the check can see one."""
    from datetime import datetime, timedelta, timezone

    from core.agents import alerts, projections as pj, your_turn

    claude = sub_tree(tmp_path)
    salt = Salt.fixed()

    def lists(events, now):
        rows = pj.StatusTracker().feed(events).snapshot(now, relevant_only=True)
        stuck, turns = your_turn.needs_you_lists(rows, now, {}, {}, False)
        return turns, alerts.open_alerts(rows, now)

    with Store(":memory:", salt) as ref:
        ingest_once(sub_adapter(claude, salt), ref)
        clean = list(ref.iter_events())
    last = max(pj._parse_ts(e["ts"]) for e in clean)
    turns, _ = lists(clean, datetime.fromtimestamp(last + 60, timezone.utc))
    assert turns  # control: right after it ended, the session is Your turn
    later = datetime.fromtimestamp(last, timezone.utc) + timedelta(seconds=pj.STALE_IDLE_S + 3600)

    sub = fx.sub_path(claude)
    with Store(":memory:", salt) as store:
        adapter = sub_adapter(claude, salt)
        gen = adapter.poll(store.get_cursor)
        try:
            for batch in gen:  # stop in the subagent's first window and the main session's start
                if batch.cursor is None:
                    continue
                store.append(batch.events, batch.cursor)
                if 0 < batch.cursor.offset < sub.stat().st_size                         and any(e["type"] == "usage" and e["data"].get("input") == 1 for e in batch.events):
                    break
        finally:
            gen.close()
        _make_pre_fix(store, lambda cur: _path_of(claude, cur, salt))
        monkeypatch.setattr(ct, "_tail_due", lambda *_a: False)  # the code before FX4 ran its no-change path
        ingest_once(sub_adapter(claude, salt), store)
        monkeypatch.undo()
        assert lists(list(store.iter_events()), later) == ([], [])
        before = {e["event_id"] for e in store.iter_events()}
        ingest_once(sub_adapter(claude, salt), store)  # the restart after the update: the heal
        healed = list(store.iter_events())
        new_types = Counter(e["type"] for e in healed if e["event_id"] not in before)
        assert new_types["turn.ended"] > 0 and new_types["run.ended"] >= 1  # it did deliver old ends
        assert lists(healed, later) == ([], [])


@pytest.mark.parametrize("command, scope", [
    ("python -m unittest -k slow", "focused"),  # -k on a runner other than pytest
    ("npx vitest run -k slow", "focused"),
    ("npx vitest run > out.ts", "suite"),  # a redirect's target is no test file
    ("npx vitest run >out.ts", "suite"),
    ("cargo test parser::tokens", "focused"),  # a node-style path on another runner
    ("python -m unittest tests::test_a", "focused"),
    ("npx vitest run", "suite"), ("cargo test", "suite"),
])
def test_other_runners_keep_the_old_scope_rule(command, scope):
    """5.2 SF2 sends only pytest lines to its own rule; every other runner keeps _bg_focused's (`-k`, a node id, a test
    file, a redirect's target skipped). FX4 fix round: these pin the three eta adapter mutants that pytest lines no
    longer reach."""
    assert ct.classify_scope(command) == scope


def test_the_adapter_versions_say_fx4():
    assert ct.ADAPTER_VERSION == "1.17.0" and agm.ADAPTER_VERSION == "1.3.0"



def test_a_heal_within_the_stale_window_lists_the_finished_turn_at_its_true_end(tmp_path, monkeypatch):
    """The other side of recency (pinned, for the planner): a restart within the stale window after a gapped session's
    last line lists that session in Your turn, at its real turn end, since nothing answered it (a reply or a switch into
    the chat would have healed or marked it). Before the heal the board showed nothing for it. No open alert either way."""
    from datetime import datetime, timezone

    from core.agents import alerts, projections as pj, your_turn

    tree = sub_tree(tmp_path)
    salt = Salt.fixed()
    with Store(":memory:", salt) as ref:
        ingest_once(sub_adapter(tree, salt), ref)
        clean = list(ref.iter_events())
    now = datetime.fromtimestamp(max(pj._parse_ts(e["ts"]) for e in clean) + 3600, timezone.utc)

    def lists(events):
        rows = pj.StatusTracker().feed(events).snapshot(now, relevant_only=True)
        return your_turn.needs_you_lists(rows, now, {}, {}, False)[1], alerts.open_alerts(rows, now)

    with Store(":memory:", salt) as store:
        cut_pass(sub_adapter(tree, salt), store, 3)
        _make_pre_fix(store, lambda cur: _path_of(tree, cur, salt))
        monkeypatch.setattr(ct, "_tail_due", lambda *_a: False)
        ingest_once(sub_adapter(tree, salt), store)
        monkeypatch.undo()
        assert lists(list(store.iter_events())) == ([], [])
        ingest_once(sub_adapter(tree, salt), store)
        turns, open_now = lists(list(store.iter_events()))
    clean_turns, _ = lists(clean)
    assert [(t.run_id, t.ended_at) for t in turns] == [(t.run_id, t.ended_at) for t in clean_turns] and len(turns) == 1
    assert open_now == []
