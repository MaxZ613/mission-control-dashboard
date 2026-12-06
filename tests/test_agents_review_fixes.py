"""Regression tests for the A1 review (R1-R10): pruned events staying pruned, ids independent of salt and rules, no handle across
a yield, order-independent run attribution, closed value sets, wipe and salt rotation, the summary rule for stream readers,
fail-closed ACLs, last_ts, the opened-file check and run.started fill-in."""

import json
import os
import random
import string
import types
from datetime import datetime, timezone

import agents_fixtures as fx
import pytest

from core.agents import projections, redact, schema
from core.agents.adapters import _fileio
from core.agents.adapters import claude_transcript as ct
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import SALT_FILE, Salt
from core.agents.sanitize import Sanitizer
from core.agents.schema import SchemaError, make_run_id
from core.agents.store import Store, claim

NOW = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)
DAY = 86400
MAIN_A = "aaaaaaaa-0000-4000-8000-000000000000"
MAIN_B = "bbbbbbbb-0000-4000-8000-000000000000"


def adapter_for(root, salt, **kw):
    return ClaudeTranscriptAdapter(root, salt, clock=lambda: NOW, **kw)


def of_type(store, etype):
    return [e for e in store.iter_events() if e["type"] == etype]


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


def input_total(store):
    return sum(v["input"] for v in projections.usage_by_run(store.iter_events()).values())


# --- R1: pruned events do not come back ---------------------------------------------------------------------------------
def test_r1_a_fork_copy_of_a_pruned_event_is_not_stored_again_and_the_summary_is_not_doubled(tmp_path, salt, store):
    root = tmp_path / "claude"
    msg = "msg_01Qa4rT7uV1wX3yZ5bC8dE0f"
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, -100 * DAY, msg, stop="end_turn", use=fx.usage(1000, 500))])
    adapter = adapter_for(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert store.prune(max_age_days=90, now=NOW).runs == 1
    fx.write_jsonl(fx.main_path(root, fx.SESSION2),  # a resumed or forked session copies the old record
                   [fx.assistant(1, -100 * DAY, msg, stop="end_turn", use=fx.usage(1000, 500), session=fx.SESSION2)])
    result = ingest_once(adapter, store, force_flush=True)
    assert result.suppressed >= 2  # the usage event and the turn.ended (and not a single event of the pruned run came back)
    assert input_total(store) == 1000
    assert not of_type(store, "usage") and len(of_type(store, "run.summary")) == 1


def test_r1_a_cursor_reset_after_a_prune_does_not_bring_events_back(tmp_path, salt, store):
    root = tmp_path / "claude"
    records = [fx.assistant(i, -100 * DAY + i, f"msg_01Ab{i:02d}cD3eF5gH7iJ9kL1mN3p", use=fx.usage(10, 1)) for i in range(1, 4)]
    path = fx.write_jsonl(fx.main_path(root), records)
    adapter = adapter_for(root, salt)
    ingest_once(adapter, store, force_flush=True)
    store.prune(max_age_days=90, now=NOW)
    fx.write_jsonl(path, records[:2] + [fx.assistant(9, -100 * DAY + 9, "msg_01ZzZzZ3eF5gH7iJ9kL1mN3pQ")])  # rewritten: reset
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.cursor_resets == 1
    assert input_total(store) == 30 + 10  # the three old messages once (in the summary), plus the one new message
    assert [e["source"]["native_id"] for e in of_type(store, "usage")] == ["msg_01ZzZzZ3eF5gH7iJ9kL1mN3pQ"]


def test_r1_wipe_clears_the_tombstones(store):
    from test_agents_store import usage_event
    store.append([usage_event(key="a", days_ago=200)])
    store.prune(now=NOW)
    assert store._conn.execute("SELECT COUNT(*) FROM pruned_ids").fetchone()[0] == 1
    store.wipe()
    assert store._conn.execute("SELECT COUNT(*) FROM pruned_ids").fetchone()[0] == 0
    assert store.append([usage_event(key="a", days_ago=200)]).inserted == 1  # after a wipe the event is new again


# --- R2: ids independent of the salt and the redaction rules --------------------------------------------------------------
def test_r2_real_shaped_anthropic_ids_are_never_flagged_as_secrets():
    rnd = random.Random(1)
    alphabet = string.ascii_letters + string.digits
    # every length the exemption covers, including the ones where the whole token is 32 characters or more
    for prefix, n in (("toolu_01", 24), ("toolu_01", 30), ("msg_01", 22), ("msg_01", 26), ("msg_01", 30), ("req_011C", 20),
                      ("req_011C", 28), ("srvtoolu_01", 22), ("srvtoolu_01", 30), ("msg_vrtx_01", 22), ("msg_vrtx_01", 30)):
        for _ in range(600):
            text = prefix + "".join(rnd.choice(alphabet) for _ in range(n))
            assert redact.redact(text) == (text, 0), prefix
    for text in ("toolu_01A09q90qw90lq917835lq9a", "toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5", "msg_01XFDUDYJgAACzvnptvVoYEL",
                 "msg_vrtx_01XFDUDYJgAACzvnptvVoYEL", "req_011CUaBcDeFgHiJkLmNoPqRs", "srvtoolu_01ABCDEFghijkLMNOP12345"):
        assert redact.redact(text) == (text, 0)


def test_r2_look_alike_secrets_are_still_caught():
    for text in ("toolu_" + "sk-" + "a" * 24, "msg_" + "9f86d081884c7d65" "9a2feaa0c55ad015" "a3bf4f1b2b0b822c" "d15d6c15b0f00a08",
                 "toolu_01Hx7kQ2mN9pR4sT6vW8yZ" "3bC5Hx7kQ2mN9pR4sT6vW8yZ3bC5", "req_9fK2mQ7xL4vB8nC1zD5" "hJ3tR6yW0aS2pE4gU7iO1kM"):
        assert redact.redact(text)[1] >= 1, text


def test_r2_the_standard_tree_stores_its_ids_unhashed(tmp_path, salt, store):
    root = tmp_path / "claude"
    fx.build_tree(root)
    adapter = adapter_for(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert adapter.sanitizer.other == 0  # production-shaped ids, models and enums: nothing was reduced
    ids = {e["data"]["tool_use_id"] for e in store.iter_events() if e["type"] == "tool.started"}
    assert ids == {"toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5", "toolu_01Jk4mL8nP2qR6sT9uV3wX5yZ7"}
    assert all(not e["source"]["native_id"].startswith("h:") for e in store.iter_events() if e["type"] == "usage")


def _event_ids(root, salt):
    with Store(":memory:", salt) as s:
        ingest_once(adapter_for(root, salt), s, force_flush=True)
        return {e["event_id"] for e in s.iter_events()}, [e for e in s.iter_events()]


def test_r2_event_ids_do_not_depend_on_the_salt_or_the_redaction_rules(tmp_path, monkeypatch):
    root = tmp_path / "claude"
    fx.build_tree(root)
    fx.canary_tree(root)  # secret-shaped ids too: their STORED form is salted, their event id must not be
    ids_one, events_one = _event_ids(root, Salt.fixed(b"salt-one-0123456789abcdef"))
    ids_two, events_two = _event_ids(root, Salt.fixed(b"salt-two-0123456789abcdef"))
    assert ids_one == ids_two and len(ids_one) > 20
    hashed_one = {e["source"]["native_id"] for e in events_one if e["source"]["native_id"].startswith("h:")}
    hashed_two = {e["source"]["native_id"] for e in events_two if e["source"]["native_id"].startswith("h:")}
    assert hashed_one and hashed_one.isdisjoint(hashed_two)  # the stored reduced form does depend on the salt
    monkeypatch.setattr(redact, "VERSION", "2")
    monkeypatch.setattr(redact, "_RULES", redact._RULES[:3])  # a different ruleset: a version bump that changes what is flagged
    ids_three, _ = _event_ids(root, Salt.fixed(b"salt-one-0123456789abcdef"))
    assert ids_three == ids_one


def test_r2_the_raw_id_is_only_in_the_uuid_and_the_sanitizer_key_handles_odd_input(salt):
    san = Sanitizer(salt)
    raw, reduced = san.key("toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5", schema.ID_RX)
    assert raw == reduced == "toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5"
    secret = "toolu_sk-" + "a" * 24
    raw, reduced = san.key(secret, schema.ID_RX)
    assert raw == secret and reduced == salt.hash(secret) and secret not in reduced
    for bad in (None, "", 5, "has\x1fseparator", "x" * 5000):
        assert san.key(bad, schema.ID_RX) == (None, None)


# --- R3: no handle across a yield -----------------------------------------------------------------------------------------
@pytest.fixture
def tracked_handles(monkeypatch):
    opened = []
    real = _fileio.open_shared_read

    def tracking(path):
        handle = real(path)
        opened.append(handle)
        return handle

    monkeypatch.setattr(_fileio, "open_shared_read", tracking)
    return opened


def test_r3_the_session_folder_can_be_renamed_while_a_poll_is_suspended_mid_batch(tmp_path, salt, store, tracked_handles):
    root = tmp_path / "claude"
    fx.write_jsonl(fx.sub_path(root), [fx.assistant(i, i, f"msg_01Rr{i:02d}cD3eF5gH7iJ9kL1mN3pQ") for i in range(1, 9)])
    adapter = adapter_for(root, salt, batch_lines=2)
    batches = adapter.poll(store.get_cursor)
    first = next(batches)  # suspended after the first batch, the file is not at its end
    assert first.cursor.offset < fx.sub_path(root).stat().st_size and tracked_handles
    assert all(handle.closed for handle in tracked_handles)  # no handle is held while the consumer works
    session_dir = fx.sub_path(root).parent.parent
    os.rename(session_dir, session_dir.with_name("renamed-session"))  # WinError 5 if a handle were open
    os.rename(session_dir.parent, session_dir.parent.with_name("renamed-project"))
    assert list(batches) == [] and adapter.stats.read_errors == 1  # the file is gone: the poll ends cleanly
    batches.close()


def test_r3_a_store_error_closes_the_poll_and_leaves_no_handle(tmp_path, salt, store, tracked_handles, monkeypatch):
    root = tmp_path / "claude"
    fx.write_jsonl(fx.main_path(root), [fx.assistant(i, i, f"msg_01Ss{i:02d}cD3eF5gH7iJ9kL1mN3pQ") for i in range(1, 9)])
    monkeypatch.setattr(store, "append", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("store down")))
    with pytest.raises(RuntimeError):
        ingest_once(adapter_for(root, salt, batch_lines=2), store, force_flush=True)
    assert all(handle.closed for handle in tracked_handles)
    project = fx.main_path(root).parent
    os.rename(project, project.with_name("renamed"))


def test_r3_incremental_ingestion_equals_one_shot_ingestion_under_random_cuts(tmp_path, salt):
    """The reviewer's fuzz (r3): random cut points, chunk sizes, line caps and U+2028 padding; same ids as a one-shot read."""
    def ids(s):
        return sorted(e["event_id"] for e in s.iter_events())

    for trial in range(25):
        rnd = random.Random(trial)
        lines = []
        for rec in fx.session_records():
            text = json.dumps(rec, ensure_ascii=False)
            if rnd.random() < 0.2:
                text = text[:-1] + ',"pad":"' + " " * rnd.randint(1, 50) + "x" * rnd.randint(0, 300) + '"}'
            lines.append(text.encode())
        if rnd.random() < 0.5:
            lines.insert(rnd.randrange(len(lines)), b'{"type":"x","big":"' + b"y" * 900 + b'"}')
        blob = b"\n".join(lines) + b"\n"
        max_line = rnd.choice([600, 1000, 8 * 2 ** 20])
        root = tmp_path / f"t{trial}"
        path = fx.main_path(root)
        path.parent.mkdir(parents=True)
        path.write_bytes(blob)
        with Store(":memory:", salt) as one, Store(":memory:", salt) as inc:
            ingest_once(adapter_for(root, salt, max_line_bytes=max_line), one, force_flush=True)
            path.write_bytes(b"")
            prev = 0
            for cut in sorted(rnd.sample(range(1, len(blob)), 6)) + [len(blob)]:
                with open(path, "ab") as handle:
                    handle.write(blob[prev:cut])
                prev = cut
                os.utime(path, ns=(cut * 1000, cut * 1000))
                ingest_once(adapter_for(root, salt, max_line_bytes=max_line, chunk_size=rnd.choice([1, 7, 64, 1 << 20]),
                                        batch_lines=rnd.choice([1, 3, 2000])), inc, force_flush=True)
            assert ids(one) == ids(inc), trial


# --- R4: attribution does not depend on file order --------------------------------------------------------------------------
def _two_sessions(root, first, second):
    for session in (first, second):
        fx.write_jsonl(fx.main_path(root, session=session),
                       [fx.assistant(1, 0, "msg_01Tt4uV6wX8yZ0aB2cD4eF6g", stop="end_turn", use=fx.usage(), session=session)])


@pytest.mark.parametrize("original, fork", [(MAIN_A, MAIN_B), (MAIN_B, MAIN_A)])
def test_r4_the_owner_of_a_shared_message_is_the_same_whichever_file_is_read_first(tmp_path, salt, original, fork):
    root = tmp_path / "claude"
    _two_sessions(root, original, fork)
    with Store(":memory:", salt) as s:
        ingest_once(adapter_for(root, salt), s, force_flush=True)
        owners = {e["run_id"] for e in of_type(s, "usage")}
        totals = projections.usage_by_run(s.iter_events())
    winner = min(make_run_id("claude-code", MAIN_A), make_run_id("claude-code", MAIN_B))
    assert owners == {winner} and totals[winner]["input"] == 10 and len(of_type_ids(totals)) == 1


def of_type_ids(totals):
    return [k for k, v in totals.items() if v["input"]]


def test_r4_a_later_read_that_finds_a_better_owner_corrects_the_stored_event(tmp_path, salt, store):
    low, high = sorted([MAIN_A, MAIN_B], key=lambda s: make_run_id("claude-code", s))
    root = tmp_path / "claude"
    fx.write_jsonl(fx.main_path(root, session=high), [fx.assistant(1, 0, "msg_01Uu5vW7xY9zA1bC3dE5fG7h", use=fx.usage(), session=high)])
    adapter = adapter_for(root, salt)
    ingest_once(adapter, store, force_flush=True)
    before = store.events()[0]
    assert before[1]["run_id"] == make_run_id("claude-code", high)
    fx.write_jsonl(fx.main_path(root, session=low), [fx.assistant(1, 0, "msg_01Uu5vW7xY9zA1bC3dE5fG7h", use=fx.usage(), session=low)])
    result = ingest_once(adapter, store, force_flush=True)
    assert result.reassigned == 1
    seq, event = next((s, e) for s, e in store.events() if e["type"] == "usage")
    column = store._conn.execute("SELECT run_id, root_run_id FROM events WHERE seq = ?", (seq,)).fetchone()
    assert seq == before[0] and event["run_id"] == make_run_id("claude-code", low)  # same seq, moved to the winner
    assert column == (event["run_id"], event["root_run_id"]) == (make_run_id("claude-code", low),) * 2
    schema.validate_event(event)
    again = ingest_once(adapter_for(root, salt), store, force_flush=True)  # nothing changes on a re-read
    assert again.reassigned == 0 and input_total(store) == 10
    store._conn.execute("UPDATE events SET run_id = run_id")  # attribution columns may be updated, identity columns may not
    with pytest.raises(Exception, match="append-only"):
        store._conn.execute("UPDATE events SET ts = ts")


def test_r4_a_claim_from_the_records_own_session_id_beats_one_guessed_from_the_file_name(tmp_path, salt, store):
    low, high = sorted([MAIN_A, MAIN_B], key=lambda s: make_run_id("claude-code", s))
    root = tmp_path / "claude"
    guessed = fx.assistant(1, 0, "msg_01Vv6wX8yZ0aB2cD4eF6gH8i", use=fx.usage(), session=low) | {"sessionId": None}
    fx.write_jsonl(fx.main_path(root, session=low), [guessed])  # the file name says `low`, but the record says nothing
    fx.write_jsonl(fx.main_path(root, session=high), [fx.assistant(1, 0, "msg_01Vv6wX8yZ0aB2cD4eF6gH8i", use=fx.usage(), session=high)])
    ingest_once(adapter_for(root, salt), store, force_flush=True)
    assert {e["run_id"] for e in of_type(store, "usage")} == {make_run_id("claude-code", high)}  # the record's claim wins
    assert {e["attribution"] for e in of_type(store, "usage")} == {"record"}


def test_r4_claim_orders_by_record_then_time_then_run_id():
    base = {"attribution": "record", "ts": "2026-11-15T12:00:00.000Z", "run_id": "b"}
    assert claim(base) < claim({**base, "attribution": "path"})
    assert claim({**base, "ts": "2026-11-15T11:00:00.000Z", "run_id": "z"}) < claim(base)
    assert claim({**base, "run_id": "a"}) < claim(base)
    assert claim({**base, "attribution": "path", "ts": "2000-01-01T00:00:00.000Z"}) > claim(base)


def test_r4_a_subagent_file_copied_into_a_forked_session_folder_still_belongs_to_the_original_run(tmp_path, salt, store):
    root = tmp_path / "claude"
    fx.write_jsonl(fx.sub_path(root, fx.AGENT, fx.SESSION2), fx.subagent_records(fx.SESSION, fx.AGENT))  # records say SESSION
    ingest_once(adapter_for(root, salt), store, force_flush=True)
    runs = {e["run_id"] for e in store.iter_events()}
    assert runs == {make_run_id("claude-code", fx.SESSION, fx.AGENT)}
    started = of_type(store, "run.started")[0]
    assert started["parent_run_id"] == make_run_id("claude-code", fx.SESSION) and started["data"]["session_id"] == fx.SESSION


# --- R5: closed value sets ---------------------------------------------------------------------------------------------------
def test_r5_the_validator_itself_refuses_open_ended_names():
    from test_agents_schema import event
    with pytest.raises(SchemaError):
        event(data={"model": "AcmeMergerCodename", "input": 1, "output": 1, "cache_read": 0, "cache_write": 0,
                    "cost_basis": "unknown", "billing": "subscription"})
    with pytest.raises(SchemaError):
        event("tool.started", {"tool_use_id": "t", "tool": "AcmeMergerCodenameTool"})
    with pytest.raises(SchemaError):
        event("approval.decided", {"decision": "allow", "rule_source": "projectAcmeSecretRule"})
    with pytest.raises(SchemaError):
        event("run.started", {"agent_type": "acme-merger-due-diligence"})
    event("tool.started", {"tool_use_id": "t", "tool": "Bash"})
    event("tool.started", {"tool_use_id": "t", "tool": "h:0123456789abcdef"})
    event("run.started", {"agent_type": "general-purpose"})
    event("usage", data={"model": "other", "input": 1, "output": 1, "cache_read": 0, "cache_write": 0, "cost_basis": "unknown",
                         "billing": "subscription"})


def test_r5_name_or_hash(salt):
    san = Sanitizer(salt)
    assert san.name_or_hash("Bash", schema.BUILTIN_TOOLS) == "Bash" and san.other == 0
    assert san.name_or_hash("AcmeTool", schema.BUILTIN_TOOLS) == salt.hash("AcmeTool") and san.other == 1
    assert san.name_or_hash(None, schema.BUILTIN_TOOLS) is None and san.name_or_hash(5, schema.BUILTIN_TOOLS) is None


# --- R6: wipe and salt rotation ----------------------------------------------------------------------------------------------
def test_r6_wipe_with_a_new_salt_is_not_undone_by_the_next_poll(tmp_path):
    root = tmp_path / "claude"
    fx.build_tree(root)
    folder = tmp_path / "store"
    salt = Salt.load_or_create(folder)
    with Store(folder / "e.sqlite3", salt) as s:
        adapter = adapter_for(root, salt)
        ingest_once(adapter, s, force_flush=True)
        cursor_id = salt.cursor_id("claude.transcript:" + adapter.discover()[0].rel)
        assert s.count() > 10
        old_hash = salt.hash("x")
        s.wipe(include_salt=True)
        assert salt.hash("x") != old_hash and salt.cursor_id("claude.transcript:" + adapter.discover()[0].rel) == cursor_id
        again = ingest_once(adapter_for(root, salt), s, force_flush=True)
        assert s.count() == 0 and again.events == 0  # ingestion continues from the current positions
        fx.append_jsonl(fx.main_path(root), [fx.assistant(80, 50, "msg_01Ww7xY9zA1bC3dE5fG7hJ9k", use=fx.usage(5, 5))])
        ingest_once(adapter_for(root, salt), s, force_flush=True)
        assert [e["data"]["input"] for e in s.iter_events() if e["type"] == "usage"] == [5]


def test_r6_a_crash_between_the_commit_and_the_file_swap_is_finished_at_the_next_start(tmp_path, monkeypatch):
    folder = tmp_path / "store"
    salt = Salt.load_or_create(folder)
    store = Store(folder / "e.sqlite3", salt)
    old_id = salt.salt_id
    monkeypatch.setattr(Salt, "commit_rotation", lambda self: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        store.wipe(include_salt=True)
    monkeypatch.undo()
    new_id = store.meta("salt_id")
    store.close()
    assert new_id != old_id and (folder / (SALT_FILE + ".new")).exists()  # the database moved on, the file did not
    reloaded = Salt.load_or_create(folder)
    assert reloaded.salt_id == old_id  # exactly the mismatched pair a crash would leave
    with Store(folder / "e.sqlite3", reloaded) as again:  # start-up finishes the swap: no mismatch error
        assert again.meta("salt_id") == reloaded.salt_id == new_id
    assert not (folder / (SALT_FILE + ".new")).exists() and Salt.load_or_create(folder).salt_id == new_id


def test_r6_a_rolled_back_rotation_leaves_the_old_salt_in_force(tmp_path):
    folder = tmp_path / "store"
    salt = Salt.load_or_create(folder)
    store = Store(folder / "e.sqlite3", salt)
    from test_agents_store import usage_event
    store.append([usage_event()])
    before_file = (folder / SALT_FILE).read_text()
    store._conn.execute("CREATE TRIGGER no_salt_change BEFORE UPDATE ON meta BEGIN SELECT RAISE(ABORT, 'no'); END")
    with pytest.raises(Exception, match="no"):
        store.wipe(include_salt=True)
    assert (folder / SALT_FILE).read_text() == before_file and not (folder / (SALT_FILE + ".new")).exists()
    assert salt.salt_id == store.meta("salt_id") and store.count() == 1  # the events were rolled back too
    store.close()
    with Store(folder / "e.sqlite3", Salt.load_or_create(folder)) as reopened:
        assert reopened.count() == 1


def test_r6_a_stale_pending_salt_file_is_discarded_and_the_swap_is_atomic(tmp_path):
    folder = tmp_path / "store"
    salt = Salt.load_or_create(folder)
    with Store(folder / "e.sqlite3", salt):
        pass
    stale = Salt(b"s" * 32, folder / SALT_FILE)
    stale.prepare_rotation()  # leaves events.salt.new behind, never committed to the database
    assert (folder / (SALT_FILE + ".new")).exists()
    reloaded = Salt.load_or_create(folder)
    with Store(folder / "e.sqlite3", reloaded):
        pass
    assert not (folder / (SALT_FILE + ".new")).exists() and reloaded.salt_id == salt.salt_id
    with pytest.raises(RuntimeError):
        Salt.fixed().commit_rotation()
    prepared = Salt.load_or_create(folder)
    prepared.prepare_rotation()
    prepared.abort_rotation()
    assert not (folder / (SALT_FILE + ".new")).exists() and prepared.salt_id == salt.salt_id


def test_r6_cursor_ids_survive_rotation_but_hashes_do_not():
    salt = Salt.fixed()
    cursor, label = salt.cursor_id("a"), salt.hash("a")
    salt.rotate(token_source=lambda n: b"q" * n)
    assert salt.cursor_id("a") == cursor and salt.hash("a") != label and cursor != label


# --- R7: the summary rule for stream readers ------------------------------------------------------------------------------------
def test_r7_a_summary_records_the_highest_pruned_seq_and_stream_readers_rebuild_that_run(tmp_path, salt, store):
    from test_agents_store import usage_event
    store.append([usage_event("old", "a", days_ago=200, i=1000), usage_event("old", "b", days_ago=199, i=500),
                  usage_event("keep", "c", days_ago=0, i=7)])
    seen = store.max_seq()
    stream = [e for _, e in store.events()]  # a reader that has counted every event so far
    running = projections.usage_by_run(stream)
    store.prune(now=NOW)
    new = store.events(after_seq=seen)
    summary = next(e for _, e in new if e["type"] == "run.summary")
    assert summary["data"]["replaces_through_seq"] == 2  # the highest seq of the two pruned events
    old_run = make_run_id("claude-code", "old")
    assert projections.stale_runs(set(running), new) == {old_run}
    assert projections.stale_runs({make_run_id("claude-code", "keep")}, new) == set()  # a run it never counted is just added
    naive = projections.usage_by_run(stream + [e for _, e in new])
    assert naive[old_run]["input"] == 3000  # the hazard: adding the summary on top counts the pruned events twice
    rebuilt = projections.usage_by_run(e for _, e in store.events(run_id=old_run))
    assert rebuilt[old_run]["input"] == running[old_run]["input"] == 1500
    assert "replaces_through_seq" in projections.__doc__ and "stale_runs" in projections.__doc__


# --- R9: last_ts only moves forward ---------------------------------------------------------------------------------------------
def test_r9_a_record_with_a_bad_timestamp_borrows_the_latest_time_seen_not_the_last_one(tmp_path, salt, store):
    root = tmp_path / "claude"
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, 10, "msg_01Xx8yZ0aB2cD4eF6gH8iJ0k"),
                                        fx.assistant(2, 5, "msg_01Yy9zA1bC3dE5fG7hJ9kL1m"),  # earlier than the one before
                                        fx.assistant(3, 6, "msg_01Zz0aB2cD4eF6gH8iJ0kL2n") | {"timestamp": "garbage"}])
    ingest_once(adapter_for(root, salt), store, force_flush=True)
    times = {e["source"]["native_id"]: e["ts"] for e in of_type(store, "usage")}
    assert times["msg_01Zz0aB2cD4eF6gH8iJ0kL2n"] == fx.at(10)


# --- R10: the opened file must be the file we looked at; run.started fill-in -----------------------------------------------------
def test_r10_a_file_swapped_between_lstat_and_open_is_refused(tmp_path, salt, store, monkeypatch):
    root = tmp_path / "claude"
    fx.write_jsonl(fx.main_path(root), fx.session_records())
    real = os.fstat

    def other_file(fd):
        st = real(fd)
        # (A8) mode and attributes kept: the shared open's own fstat (a plain file, no link) sees the real file
        return types.SimpleNamespace(st_dev=st.st_dev, st_ino=st.st_ino + 1, st_size=st.st_size, st_mode=st.st_mode,
                                     st_file_attributes=getattr(st, "st_file_attributes", 0))

    adapter = adapter_for(root, salt)
    with monkeypatch.context() as m:
        m.setattr(ct.os, "fstat", other_file)
        ingest_once(adapter, store, force_flush=True)
    assert store.count() == 0 and adapter.stats.read_errors == 1
    ingest_once(adapter, store, force_flush=True)  # the real file reads fine
    assert store.count() > 0


def test_r10_a_run_started_written_without_model_or_shape_hash_is_filled_in_once(tmp_path, salt, store):
    root = tmp_path / "claude"
    path = fx.write_jsonl(fx.main_path(root), [fx.user_prompt(1, 1)])
    adapter = adapter_for(root, salt)
    ingest_once(adapter, store, force_flush=True)  # forced: nothing but the prompt is known yet
    started = store.events()[0]
    assert started[1]["type"] == "run.started" and "model" not in started[1]["data"] and "harness_shape_hash" not in started[1]["data"]
    fx.append_jsonl(path, [fx.api_request(2, 2, shape="abcdef0123456789"), fx.assistant(3, 3, "msg_01Aa1bC3dE5fG7hJ9kL1mN3o")])
    result = ingest_once(adapter, store, force_flush=True)
    rows = [(s, e) for s, e in store.events() if e["type"] == "run.started"]
    assert len(rows) == 1 and rows[0][0] == started[0]  # still ONE event, same seq, same ts
    data = rows[0][1]["data"]
    assert data["model"] == "claude-sonnet-5-5" and data["harness_shape_hash"] == "abcdef0123456789"
    assert rows[0][1]["ts"] == started[1]["ts"] and result.duplicates >= 1
    assert adapter.stats.events["run.started"] == 2  # emitted twice, stored once
    fx.append_jsonl(path, [fx.api_request(4, 4, shape="0000000000000000")])
    ingest_once(adapter, store, force_flush=True)
    assert [e["data"]["harness_shape_hash"] for e in of_type(store, "run.started")] == ["abcdef0123456789"]  # never overwritten


def test_r10_the_store_fills_only_nulls_and_never_overwrites(store):
    def started(**data):
        return schema.build_event("run.started", agent_kind="claude-code", native_key="r", ts="2026-11-15T12:00:00.000Z",
                                  observed_ts="2026-11-15T12:00:00.000Z", run_id=make_run_id("claude-code", "r"), data=data,
                                  source_kind="claude.transcript", adapter_version="1.0.0")

    store.append([started(model="claude-opus-5-5")])
    result = store.append([started(model="claude-haiku-5-5", harness_shape_hash="0123456789abcdef")])
    assert result.filled == 1 and result.duplicates == 1 and result.inserted == 0
    data = of_type(store, "run.started")[0]["data"]
    assert data == {"model": "claude-opus-5-5", "harness_shape_hash": "0123456789abcdef"}
    assert store.append([started(model="claude-haiku-5-5", harness_shape_hash="fedcba9876543210")]).filled == 0
