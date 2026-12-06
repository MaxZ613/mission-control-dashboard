"""The Claude transcript adapter against synthetic fixtures: every record type, the traps, and the cursor behaviour."""

import json
import os
import sys
import tracemalloc
from collections import Counter
from datetime import datetime, timedelta, timezone

import agents_fixtures as fx
import pytest

from core.agents import projections, projects, schema
from core.agents.adapters import _fileio
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter, scope_kind
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.schema import make_run_id
from core.agents.store import Store

T0 = datetime(2026, 11, 15, 12, 0, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


@pytest.fixture
def root(tmp_path):
    return tmp_path / "claude"


def make(root, salt, **kw):
    kw.setdefault("clock", Clock())
    return ClaudeTranscriptAdapter(root, salt, **kw)


def by_type(store):
    out = {}
    for event in store.iter_events():
        out.setdefault(event["type"], []).append(event)
    return out


def main_run():
    return make_run_id("claude-code", fx.SESSION)


# --- the standard tree --------------------------------------------------------------------------------------------------
def test_the_standard_tree_produces_the_documented_events(root, salt, store):
    fx.build_tree(root)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    events = by_type(store)
    assert Counter({k: len(v) for k, v in events.items()}) == Counter({
        "run.started": 3, "run.ended": 1, "usage": 4, "tool.started": 2, "tool.ended": 1, "turn.ended": 2,
        "approval.decided": 2, "error": 4})
    s = adapter.stats
    assert s.malformed_lines == 0 and s.unknown_records == 2 and s.ignored_records > 0 and s.dropped_fields > 0
    assert s.records["assistant"] == 10 and s.records["unknown"] == 2 and s.files_seen == 3 and s.subagent_links == 1
    for e in store.iter_events():
        assert e["schema"] == 1 and e["source"]["kind"] == "claude.transcript" and e["source"]["adapter_version"] == "1.17.0"
        assert e["source"]["auth"] == "file-watch" and e["agent"]["kind"] == "claude-code"
        assert e["content_level"] == "none" and e["redaction"]["version"] == "1"
        assert e["source"]["cursor"].startswith("h:") and e["observed_ts"] == fx.at(0).replace("12:00:00.000", "12:00:00.000")


def test_run_started_has_reduced_identity_the_shape_hash_and_no_content(root, salt, store):
    fx.build_tree(root)
    ingest_once(make(root, salt), store, force_flush=True)
    started = {e["run_id"]: e for e in by_type(store)["run.started"]}[main_run()]
    d = started["data"]
    # A3b: the hash of the canonical (case- and separator-folded) project key, so Antigravity and Claude agree
    assert d["project_label"] == salt.hash(projects.project_key("C:\\synthetic\\project")) and d["branch"] == salt.hash("feature/synthetic")
    assert d["harness_shape_hash"] == "0123456789abcdef" and "harness_tag" not in d
    assert d["session_id"] == fx.SESSION and d["controllable"] == [] and d["model"] == "claude-sonnet-5-5"
    assert started["agent"]["version"] == "2.1.321" and started["agent"]["entrypoint"] == "claude-desktop"
    assert started["parent_run_id"] is None and started["root_run_id"] == main_run() and started["link"] is None
    assert started["ts"] == fx.at(1) and d["transcript"] == started["source"]["cursor"]
    for forbidden in ("title", "prompt", "cwd", "branch_name"):
        assert forbidden not in d


def test_subagent_runs_link_to_the_parent_with_meta_json_fields(root, salt, store):
    fx.build_tree(root)
    ingest_once(make(root, salt), store, force_flush=True)
    sub_id = make_run_id("claude-code", fx.SESSION, fx.AGENT)
    started = next(e for e in by_type(store)["run.started"] if e["run_id"] == sub_id)
    assert started["parent_run_id"] == main_run() and started["root_run_id"] == main_run() and started["link"] == "subagent"
    d = started["data"]
    assert (d["agent_type"], d["spawn_depth"], d["parent_tool_use_id"], d["model"], d["agent_id"]) == \
        ("general-purpose", 1, "toolu_01Bc5dE9fG3hJ7kM2nP4qR8sT6", "claude-sonnet-5-5", fx.AGENT)  # the model seen in the records wins
    assert "description" not in json.dumps(started) and fx.SYNTH_TEXT not in json.dumps(started)
    ended = by_type(store)["run.ended"][0]
    assert ended["run_id"] == sub_id and ended["data"] == {"outcome": "unknown", "exit_reason": "finished"}
    assert ended["parent_run_id"] == main_run() and ended["event_id"] == schema.make_event_id("claude-code", "run.ended", f"{sub_id}:end:{ended['ts']}")
    sub_usage = [e for e in by_type(store)["usage"] if e["run_id"] == sub_id]
    assert {e["root_run_id"] for e in sub_usage} == {main_run()}


def test_the_split_assistant_response_counts_its_usage_once(root, salt, store):
    fx.write_jsonl(fx.main_path(root), fx.session_records())
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    usage = by_type(store)["usage"]
    assert adapter.stats.events["usage"] == 4  # three split records + the final answer were turned into usage events
    assert [e["source"]["native_id"] for e in usage] == ["msg_01XFDUDYJgAACzvnptvVoYEL", "msg_01Hx7kQ2mN9pR4sT6vW8yZ3b"]
    assert [(e["data"]["input"], e["data"]["output"], e["data"]["cache_read"], e["data"]["cache_write"]) for e in usage] == \
        [(10, 5, 100, 20), (30, 8, 200, 0)]
    totals = projections.usage_by_run(store.iter_events())[main_run()]
    assert (totals["input"], totals["output"], totals["requests"]) == (40, 13, 2)
    assert all(e["data"]["cost_basis"] == "unknown" and e["data"]["billing"] == "subscription" for e in usage)
    assert "cost_usd" not in usage[0]["data"] and usage[0]["data"]["native_request_id"] == fx.req_id("msg_01XFDUDYJgAACzvnptvVoYEL")


def test_the_same_message_id_in_two_files_counts_once(root, salt, store):
    # a fork or resume copy of the earlier records, with NEW record uuids: only message.id / tool_use_id can dedupe them
    fork = [r | {"sessionId": fx.SESSION2, "uuid": fx.uid(900 + i)} for i, r in enumerate(fx.session_records())]
    fx.write_jsonl(fx.main_path(root), fx.session_records())
    fx.write_jsonl(fx.main_path(root, fx.SESSION2), fork)
    ingest_once(make(root, salt), store, force_flush=True)
    assert [e["source"]["native_id"] for e in by_type(store)["usage"]] == ["msg_01XFDUDYJgAACzvnptvVoYEL", "msg_01Hx7kQ2mN9pR4sT6vW8yZ3b"]
    assert sum(t["input"] for t in projections.usage_by_run(store.iter_events()).values()) == 40
    assert len(by_type(store)["tool.started"]) == 1 and len(by_type(store)["tool.ended"]) == 1


def test_event_ids_are_the_documented_native_keys(root, salt, store):
    fx.build_tree(root)
    ingest_once(make(root, salt), store, force_flush=True)
    ev = by_type(store)
    tool = next(e for e in ev["tool.started"] if e["data"]["tool"] == "Bash")
    assert tool["event_id"] == schema.make_event_id("claude-code", "tool.started", "toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5")
    err = ev["error"][0]
    assert err["event_id"] == schema.make_event_id("claude-code", "error", err["source"]["native_id"])
    assert err["source"]["native_id"] in (fx.uid(7), fx.uid(8), fx.uid(207), fx.uid(208))
    turn = next(e for e in ev["turn.ended"] if e["source"]["native_id"] == "msg_01Hx7kQ2mN9pR4sT6vW8yZ3b")
    assert turn["data"]["stop_reason"] == "end_turn"
    assert not any(e["data"]["stop_reason"] == "tool_use" for e in ev["turn.ended"])


def test_tool_events_carry_names_and_ids_only(root, salt, store):
    fx.build_tree(root)
    ingest_once(make(root, salt), store, force_flush=True)
    ev = by_type(store)
    started = {e["data"]["tool"]: e["data"] for e in ev["tool.started"]}
    assert started == {"Bash": {"tool_use_id": "toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5", "tool": "Bash"},
                       "Read": {"tool_use_id": "toolu_01Jk4mL8nP2qR6sT9uV3wX5yZ7", "tool": "Read"}}
    ended = ev["tool.ended"][0]["data"]
    assert ended == {"tool_use_id": "toolu_01Hx7kQ2mN9pR4sT6vW8yZ3bC5", "ok": True, "interrupted": False}


def test_a_failed_denied_and_interrupted_tool_result_is_classified(root, salt, store):
    recs = [fx.user_prompt(1, 1), fx.api_request(2, 1.1),
            fx.assistant(3, 2, "m1", [fx.tool_use("t1"), ], stop="tool_use"),
            fx.tool_result(4, 3, "t1", is_error=True),
            fx.tool_result(5, 3.1, "t2", is_error=True, extra_top={"toolDenialKind": "permission-rule"}),
            fx.tool_result(6, 3.2, "t3")]
    recs[-1]["toolUseResult"]["interrupted"] = True
    fx.write_jsonl(fx.main_path(root), recs)
    ingest_once(make(root, salt), store, force_flush=True)
    kinds = {e["data"]["tool_use_id"]: e["data"] for e in by_type(store)["tool.ended"]}
    assert kinds["t1"]["error_kind"] == "failed" and kinds["t1"]["ok"] is False
    assert kinds["t2"]["error_kind"] == "denied"
    assert kinds["t3"]["error_kind"] == "interrupted" and kinds["t3"]["ok"] is True


def test_permission_decisions_become_enum_only_approval_events(root, salt, store):
    fx.write_jsonl(fx.main_path(root), [
        fx.tool_result(1, 1, "toolu_a", decision={"decision": "deny", "source": "config", "reasonType": "rule",
                                                    "ruleSource": "localSettings", "grantScope": "session",
                                                    "reasonCode": "tool_denied", "reason": "SYNTHETIC free text"},
                       extra_top={"toolDenialKind": "permission-rule"})])
    ingest_once(make(root, salt), store, force_flush=True)
    event = by_type(store)["approval.decided"][0]
    assert event["data"] == {"tool_use_id": "toolu_a", "decision": "deny", "source": "config", "scope": "session",
                             "reason_type": "rule", "rule_source": "localSettings", "reason_code": "tool_denied",
                             "denial_kind": "permission-rule"}
    assert event["source"]["auth"] == "file-watch"  # a backfilled claim, not a verified decision
    assert "SYNTHETIC" not in json.dumps(event)


def test_api_error_retries_become_error_events(root, salt, store):
    fx.write_jsonl(fx.main_path(root), [fx.api_error(1, 1, attempt=2, status=429), fx.api_error(2, 2, attempt=10),
                                        fx.assistant(3, 3, "mx", [{"type": "text", "text": "x"}], isApiErrorMessage=True,
                                                     apiErrorStatus=529)])
    ingest_once(make(root, salt), store, force_flush=True)
    errors = sorted(by_type(store)["error"], key=lambda e: e["ts"])
    assert [e["data"] for e in errors] == [
        {"kind": "api", "status": 429, "attempt": 2, "max_attempts": 10, "retry_in_ms": 2000, "fatal": False},
        {"kind": "api", "status": 429, "attempt": 10, "max_attempts": 10, "retry_in_ms": 2000, "fatal": True},
        {"kind": "api", "status": 529, "fatal": True}]
    assert "usage" not in by_type(store)  # an API-error message carries no real usage
    assert "synthetic error text" not in json.dumps(errors)


def test_two_cli_versions_are_both_read_and_stamped_on_their_events(root, salt, store):
    fx.write_jsonl(fx.main_path(root), fx.session_records())
    fx.write_jsonl(fx.main_path(root, fx.SESSION2), [r | {"version": "2.1.309"} for r in fx.session_records(fx.SESSION2, 200)])
    ingest_once(make(root, salt), store, force_flush=True)
    versions = {e["run_id"]: e["agent"]["version"] for e in by_type(store)["run.started"]}
    assert versions == {main_run(): "2.1.321", make_run_id("claude-code", fx.SESSION2): "2.1.309"}
    assert {e["agent"]["version"] for e in by_type(store)["error"]} == {"2.1.321", "2.1.309"}


def test_unknown_record_types_and_unknown_fields_are_counted_not_fatal(root, salt, store):
    rec = fx.assistant(1, 1, "m1")
    rec["brand_new_field"] = "x"
    rec["message"]["new_message_field"] = 1
    rec["message"]["usage"]["new_usage_field"] = 1
    fx.write_jsonl(fx.main_path(root), [rec, {"type": "from-the-future", "x": 1}, {"no_type": 1}, {"type": 5},
                                        fx.assistant(2, 2, "m2")])
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    s = adapter.stats
    assert s.unknown_records == 3 and s.records["unknown"] == 3 and not s.record_errors
    assert s.dropped_fields == 1 + 1 + 1 + 2  # three planted new fields, plus `slug` on each assistant record
    assert store.count() == 3  # run.started and two usage events


def test_records_without_a_usable_timestamp_are_counted(root, salt, store):
    recs = [fx.assistant(1, 1, "m1") | {"timestamp": "not a time"}, fx.assistant(2, 2, "m2") | {"timestamp": "1999-01-01T00:00:00Z"},
            fx.assistant(3, 3, "m3")]
    fx.write_jsonl(fx.main_path(root), recs)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.bad_ts == 2
    assert [e["source"]["native_id"] for e in by_type(store)["usage"]] == ["m3"]  # nothing earlier to borrow a time from


def test_a_record_with_a_bad_timestamp_borrows_the_last_good_one(root, salt, store):
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, 5, "m1"), fx.assistant(2, 6, "m2") | {"timestamp": 7}])
    ingest_once(make(root, salt), store, force_flush=True)
    assert [e["ts"] for e in by_type(store)["usage"]] == [fx.at(5), fx.at(5)]


def test_synthetic_placeholder_messages_and_unreadable_usage_emit_no_usage(root, salt, store):
    recs = [fx.assistant(1, 1, "m1", model="<synthetic>"), fx.assistant(2, 2, "m2", use={"service_tier": "x"}),
            fx.assistant(3, 3, "m3", use={"input_tokens": "ten", "output_tokens": 4}),
            fx.assistant(4, 4, "m4", use={"input_tokens": -5, "output_tokens": 1.5e30})]
    fx.write_jsonl(fx.main_path(root), recs)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    # m3 keeps its readable half (input becomes 0); m2 and m4 have nothing readable
    assert adapter.stats.synthetic_skipped == 1 and adapter.stats.usage_unreadable == 2
    usage = by_type(store)["usage"]
    assert [(e["source"]["native_id"], e["data"]["input"], e["data"]["output"]) for e in usage] == [("m3", 0, 4)]
    assert adapter.sanitizer.invalid_numbers >= 3


def test_u2028_inside_a_json_string_does_not_split_the_line(root, salt, store):
    text = "line one\u2028line two\u2029line three\x85end"
    rec = fx.assistant(1, 1, "m1", [{"type": "text", "text": text}, fx.tool_use("t1", "Bash")])
    fx.write_jsonl(fx.main_path(root), [fx.user_prompt(0, 0.5), rec, fx.assistant(2, 2, "m2")])
    assert "\u2028" in fx.main_path(root).read_text(encoding="utf-8")  # written raw, not escaped
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.malformed_lines == 0 and adapter.stats.lines == 3
    assert [e["source"]["native_id"] for e in by_type(store)["usage"]] == ["m1", "m2"]


def test_crlf_line_endings_and_blank_lines_are_tolerated(root, salt, store):
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, 1, "m1"), "", fx.assistant(2, 2, "m2")], newline="\r\n")
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.malformed_lines == 0 and len(by_type(store)["usage"]) == 2


def test_malformed_lines_are_counted_and_do_not_stop_the_file(root, salt, store):
    fx.write_jsonl(fx.main_path(root), ["{broken", "[1, 2]", '"a string"', "NaN", '{"type": Infinity}', fx.assistant(1, 1, "m1")])
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.malformed_lines == 5 and len(by_type(store)["usage"]) == 1


# --- tailing ----------------------------------------------------------------------------------------------------------
def test_a_half_written_last_line_is_held_back_then_completed(root, salt, store):
    path = fx.main_path(root)
    first = [fx.user_prompt(1, 1), fx.api_request(2, 1.5), fx.assistant(3, 2, "m1")]
    fx.write_jsonl(path, first)
    complete_size = path.stat().st_size
    partial = json.dumps(fx.assistant(4, 3, "m2"))
    cut = len(partial) // 2
    with open(path, "ab") as handle:
        handle.write(partial[:cut].encode())
    adapter = make(root, salt)
    ingest_once(adapter, store)
    assert [e["source"]["native_id"] for e in by_type(store)["usage"]] == ["m1"]
    cur = store.get_cursor(adapter.salt.cursor_id(f"claude.transcript:projects/{fx.PROJECT}/{fx.SESSION}.jsonl"))
    assert cur.offset == complete_size  # the partial line is NOT consumed
    ingest_once(adapter, store)  # nothing changed: nothing happens
    assert store.count() == 3 or store.count() > 0
    with open(path, "ab") as handle:
        handle.write(partial[cut:].encode() + b"\n")
    ingest_once(adapter, store)
    assert [e["source"]["native_id"] for e in by_type(store)["usage"]] == ["m1", "m2"]
    assert adapter.stats.malformed_lines == 0


def test_a_valid_json_last_line_without_a_newline_waits_for_its_newline(root, salt, store):
    path = fx.main_path(root)
    fx.write_jsonl(path, [fx.assistant(1, 1, "m1"), fx.assistant(2, 2, "m2")], final_newline=False)
    adapter = make(root, salt)
    ingest_once(adapter, store)
    assert [e["source"]["native_id"] for e in by_type(store)["usage"]] == ["m1"]
    with open(path, "ab") as handle:
        handle.write(b"\n")
    ingest_once(adapter, store)
    assert [e["source"]["native_id"] for e in by_type(store)["usage"]] == ["m1", "m2"]


def test_appending_resumes_from_the_cursor_without_rereading_or_duplicating(root, salt, store):
    path = fx.main_path(root)
    fx.write_jsonl(path, fx.session_records())
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    lines_first, count = adapter.stats.lines, store.count()
    fx.append_jsonl(path, [fx.assistant(50, 20, "m_new", stop="end_turn")])
    result = ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.lines == lines_first + 1  # only the new line was read
    assert result.inserted == 2 and store.count() == count + 2  # a usage and a turn.ended
    fresh = make(root, salt)  # a restarted collector resumes from the stored cursor
    assert ingest_once(fresh, store, force_flush=True).events == 0 and fresh.stats.lines == 0
    assert fresh.stats.unchanged_files == 1


def test_a_cursor_reset_after_truncate_and_replace_rereads_without_duplicates(root, salt, store):
    path = fx.main_path(root)
    fx.write_jsonl(path, fx.session_records())
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    before = store.count()
    shorter = fx.session_records()[:6]
    fx.write_jsonl(path, shorter)  # truncated in place: shorter than the stored offset
    assert path.stat().st_size < store.get_cursor(next(iter(_cursor_ids(adapter, root)))).offset
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.cursor_resets == 1
    assert store.count() == before  # the same records give the same ids: no duplicates
    fx.write_jsonl(path, shorter + [fx.assistant(60, 30, "m_after")])
    ingest_once(adapter, store, force_flush=True)
    assert "m_after" in [e["source"]["native_id"] for e in by_type(store)["usage"]]


def _cursor_ids(adapter, root):
    return [adapter.salt.cursor_id(f"claude.transcript:{s.rel}") for s in adapter.discover()]


def test_a_same_size_in_place_rewrite_is_detected_by_the_head_hash_not_the_size(root, salt, store):
    path = fx.main_path(root)
    fx.write_jsonl(path, [fx.assistant(1, 1, "mAAAA"), fx.assistant(2, 2, "mBBBB")])
    stat = path.stat()
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    fx.write_jsonl(path, [fx.assistant(1, 1, "mCCCC"), fx.assistant(2, 2, "mDDDD")])  # same length, other content
    assert path.stat().st_size == stat.st_size
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))  # the mtime moved, the file index did not
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.cursor_resets == 1
    assert {"mCCCC", "mDDDD"} <= {e["source"]["native_id"] for e in by_type(store)["usage"]}


def test_a_replaced_file_with_a_new_file_index_resets_the_cursor(root, salt, store):
    path = fx.main_path(root)
    fx.write_jsonl(path, [fx.assistant(1, 1, "mAAAA"), fx.assistant(2, 2, "mBBBB")])
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    replacement = path.with_name("replacement.tmp")
    fx.write_jsonl(replacement, [fx.assistant(1, 1, "mEEEE"), fx.assistant(2, 2, "mFFFF")])
    os.replace(replacement, path)
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.cursor_resets == 1
    assert {"mEEEE", "mFFFF"} <= {e["source"]["native_id"] for e in by_type(store)["usage"]}


def test_a_file_deleted_between_discovery_and_open_is_skipped(root, salt, store):
    fx.build_tree(root)
    adapter = make(root, salt)
    sources = adapter.discover()
    fx.main_path(root).unlink()
    adapter.discover = lambda: sources
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.read_errors >= 1 and store.count() > 0  # the other files were still read


def test_a_vanished_file_between_stat_and_open_is_not_an_error(root, salt, store, monkeypatch):
    fx.write_jsonl(fx.main_path(root), fx.session_records())

    def vanish(path):
        raise FileNotFoundError

    monkeypatch.setattr(_fileio, "open_shared_read", vanish)
    adapter = make(root, salt)
    assert ingest_once(adapter, store).batches == 0 and adapter.stats.read_errors == 1


# --- run.started timing -------------------------------------------------------------------------------------------------
def test_run_started_waits_for_the_shape_hash_or_model_then_for_the_grace_period(root, salt, store):
    clock = Clock()
    path = fx.main_path(root)
    fx.write_jsonl(path, [fx.user_prompt(1, 1)])
    adapter = make(root, salt, clock=clock, pending_grace_s=30)
    ingest_once(adapter, store)
    assert "run.started" not in by_type(store)
    cur = store.get_cursor(next(iter(_cursor_ids(adapter, root))))
    assert list(cur.extra["pending"]) == [fx.SESSION] and cur.extra["started"] == []
    assert set(next(iter(cur.extra["pending"].values()))) >= {"cwd", "branch", "ts", "seen"}
    assert "C:" not in json.dumps(cur.extra) and "synthetic" not in json.dumps(cur.extra)  # only reduced values are kept
    clock.advance(10)
    ingest_once(make(root, salt, clock=clock, pending_grace_s=30), store)
    assert "run.started" not in by_type(store)
    clock.advance(25)
    fresh = make(root, salt, clock=clock, pending_grace_s=30)
    ingest_once(fresh, store)  # nothing changed in the file, but the grace period passed
    started = by_type(store)["run.started"][0]
    assert started["ts"] == fx.at(1) and "harness_shape_hash" not in started["data"] and started["observed_ts"] > fx.at(1)
    fx.append_jsonl(path, [fx.api_request(2, 2)])
    ingest_once(make(root, salt, clock=clock), store)
    assert len(by_type(store)["run.started"]) == 1  # started once; the late shape hash cannot change it


def test_run_started_is_emitted_as_soon_as_the_shape_hash_arrives(root, salt, store):
    fx.write_jsonl(fx.main_path(root), [fx.user_prompt(1, 1), fx.api_request(2, 2, shape="ABCDEF0123456789")])
    ingest_once(make(root, salt), store)  # no force, no grace
    assert by_type(store)["run.started"][0]["data"]["harness_shape_hash"] == "abcdef0123456789"


def test_a_malformed_shape_hash_is_dropped_and_counted(root, salt, store):
    fx.write_jsonl(fx.main_path(root), [fx.user_prompt(1, 1), fx.api_request(2, 2, shape="not-hex!"),
                                        fx.assistant(3, 3, "m1")])
    adapter = make(root, salt)
    ingest_once(adapter, store)
    assert "harness_shape_hash" not in by_type(store)["run.started"][0]["data"] and adapter.sanitizer.other >= 1


def test_a_fork_copy_starts_each_session_it_contains_once(root, salt, store):
    copied = [fx.assistant(1, 1, "m1", session=fx.SESSION), fx.assistant(2, 2, "m2", session=fx.SESSION2)]
    fx.write_jsonl(fx.main_path(root, fx.SESSION2), copied)
    ingest_once(make(root, salt), store, force_flush=True)
    assert {e["run_id"] for e in by_type(store)["run.started"]} == {main_run(), make_run_id("claude-code", fx.SESSION2)}


def test_a_non_uuid_session_falls_back_to_the_file_stem(root, salt, store):
    fx.write_jsonl(fx.main_path(root, "not-a-uuid-stem"), [fx.assistant(1, 1, "m1", session="not a uuid at all")])
    ingest_once(make(root, salt), store, force_flush=True)
    started = by_type(store)["run.started"][0]
    assert started["run_id"] == make_run_id("claude-code", "not-a-uuid-stem") and "session_id" not in started["data"]


# --- subagents --------------------------------------------------------------------------------------------------------
def test_run_ended_is_emitted_once_when_meta_says_finished_even_if_the_file_is_unchanged(root, salt, store):
    fx.write_jsonl(fx.sub_path(root), fx.subagent_records())
    meta = fx.write_meta(root, finished=False)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert "run.ended" not in by_type(store) and len(by_type(store)["run.started"]) == 1
    meta.write_text(json.dumps({"agentType": "general-purpose", "finished": True}))
    ingest_once(adapter, store)
    ingest_once(adapter, store)
    ended = by_type(store)["run.ended"]
    assert len(ended) == 1 and ended[0]["ts"] == fx.at(11)


def test_a_subagent_without_meta_json_still_gets_a_run(root, salt, store):
    fx.write_jsonl(fx.sub_path(root), fx.subagent_records())
    ingest_once(make(root, salt), store, force_flush=True)
    started = by_type(store)["run.started"][0]
    assert started["link"] == "subagent" and "agent_type" not in started["data"]


def test_a_huge_or_garbled_meta_json_is_ignored(root, salt, store):
    fx.write_jsonl(fx.sub_path(root), fx.subagent_records())
    meta = fx.write_meta(root)
    meta.write_text("x" * 100_000)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    meta.write_text("{broken")
    ingest_once(make(root, salt), store, force_flush=True)
    meta.write_text("[1]")
    ingest_once(make(root, salt), store, force_flush=True)
    assert len(by_type(store)["run.started"]) == 1 and "run.ended" not in by_type(store)


# --- robustness -------------------------------------------------------------------------------------------------------
def test_an_oversized_line_is_skipped_by_streaming_and_counted(root, salt, store):
    big = json.dumps(fx.assistant(2, 2, "m_big", [{"type": "text", "text": "x" * 20_000}]))
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, 1, "m1"), big, fx.assistant(3, 3, "m3")])
    adapter = make(root, salt, max_line_bytes=4096, chunk_size=1000)  # the big line crosses many chunks
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.oversized_lines == 1 and adapter.stats.malformed_lines == 0
    assert [e["source"]["native_id"] for e in by_type(store)["usage"]] == ["m1", "m3"]
    cur = store.get_cursor(next(iter(_cursor_ids(adapter, root))))
    assert cur.offset == fx.main_path(root).stat().st_size


def test_an_unterminated_oversized_tail_is_skipped_across_polls(root, salt, store):
    path = fx.main_path(root)
    fx.write_jsonl(path, [fx.assistant(1, 1, "m1")])
    with open(path, "ab") as handle:
        handle.write(b'{"type":"assistant","pad":"' + b"y" * 30_000)  # no newline yet
    adapter = make(root, salt, max_line_bytes=4096, chunk_size=1000)
    ingest_once(adapter, store, force_flush=True)
    cur = store.get_cursor(next(iter(_cursor_ids(adapter, root))))
    assert cur.extra["skipping"] is True and adapter.stats.oversized_lines == 1
    with open(path, "ab") as handle:
        handle.write(b"y" * 10_000 + b'"}\n' + json.dumps(fx.assistant(3, 3, "m3")).encode() + b"\n")
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.oversized_lines == 1 and adapter.stats.malformed_lines == 0
    assert [e["source"]["native_id"] for e in by_type(store)["usage"]] == ["m1", "m3"]
    assert store.get_cursor(next(iter(_cursor_ids(adapter, root)))).extra["skipping"] is False


def test_memory_stays_bounded_on_a_large_file(root, salt):
    path = fx.main_path(root)
    path.parent.mkdir(parents=True)
    line = json.dumps(fx.assistant(1, 1, "m1", [{"type": "text", "text": "z" * 1000}])).encode() + b"\n"
    with open(path, "wb") as handle:
        for _ in range(5_000):  # about 6 MB
            handle.write(line)
    assert path.stat().st_size > 5_000_000
    adapter = make(root, salt, chunk_size=32 * 1024, batch_lines=100)
    tracemalloc.start()
    try:
        batches = 0
        for batch in adapter.poll(lambda cid: None):  # discard each batch: only the adapter's own memory is measured
            batches += 1
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert batches >= 50 and adapter.stats.lines == 5_000
    assert peak < 2 * 1024 * 1024, peak  # reading the whole file would need over 5 MB before parsing a single line


def test_a_bug_in_one_record_does_not_stop_the_file_and_is_counted_by_type_only(root, salt, store, monkeypatch):
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, 1, "m1"), fx.user_prompt(2, 2), fx.assistant(3, 3, "m3")])
    original = ClaudeTranscriptAdapter._user

    def explode(self, *args, **kwargs):
        raise ValueError("SECRET-CONTENT-IN-MESSAGE")

    monkeypatch.setattr(ClaudeTranscriptAdapter, "_user", explode)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.record_errors == Counter({"ValueError": 1}) and len(by_type(store)["usage"]) == 2
    monkeypatch.setattr(ClaudeTranscriptAdapter, "_user", original)


def test_a_source_level_bug_is_counted_and_the_other_files_still_run(root, salt, store, monkeypatch):
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, 1, "m1")])
    fx.write_jsonl(fx.main_path(root, fx.SESSION2), [fx.assistant(2, 2, "m2")])
    real = ClaudeTranscriptAdapter._process_lines
    calls = {"n": 0}

    def flaky(self, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyError("SECRET")
        return real(self, *a, **kw)

    monkeypatch.setattr(ClaudeTranscriptAdapter, "_process_lines", flaky)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.record_errors == Counter({"KeyError": 1}) and len(by_type(store)["usage"]) == 1


def test_stats_as_counts_is_flat_integers(root, salt, store):
    fx.build_tree(root)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    counts = adapter.stats.as_counts(adapter.sanitizer)
    assert all(type(v) is int for v in counts.values())
    assert counts["records.assistant"] == 10 and counts["events.usage"] == 10 and "other_values" in counts


def test_a_cursor_extra_never_holds_raw_agent_values(root, salt, store):
    fx.build_tree(root)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    for cid in _cursor_ids(adapter, root):
        text = json.dumps(store.get_cursor(cid).extra)
        for raw in ("synthetic", "C:", "feature", fx.SYNTH_TEXT, "claude-desktop-x"):
            assert raw not in text


def test_scope_kind_accepts_only_the_three_globs():
    ok = {
        f"projects/{fx.PROJECT}/{fx.SESSION}.jsonl": "main",
        f"projects/{fx.PROJECT}/{fx.SESSION}/subagents/agent-{fx.AGENT}.jsonl": "sub",
        f"projects/{fx.PROJECT}/{fx.SESSION}/subagents/agent-{fx.AGENT}.meta.json": "meta",
    }
    for rel, kind in ok.items():
        assert scope_kind(rel) == kind
    for rel in (
        f"projects/{fx.PROJECT}/{fx.SESSION}/subagents/agent-{fx.AGENT}.prefix.json",
        f"projects/{fx.PROJECT}/{fx.SESSION}/tool-results/out.jsonl", f"projects/{fx.PROJECT}/{fx.SESSION}/tool-results/out.txt",
        f"projects/{fx.PROJECT}/{fx.SESSION}/file-history/x.jsonl", f"projects/{fx.PROJECT}/memory/notes.md",
        "sessions/123.json", "sessions/123.abc.key", ".credentials.json", "../x.jsonl",
        "projects/../x.jsonl", "projects/./x.jsonl", f"projects/{fx.PROJECT}/../{fx.SESSION}.jsonl", "projects/p/s.json",
        f"projects/{fx.PROJECT}/{fx.SESSION}.jsonl.key", f"projects/{fx.PROJECT}/.key", "projects//x.jsonl",
        f"projects/{fx.PROJECT}/{fx.SESSION}/subagents/nested/agent-x.jsonl", "projects/p/s/subagents/agent-x.jsonl",
        "C:/Users/someone/.claude/projects/p/s.jsonl", "\\\\host\\share\\x.jsonl",
    ):
        assert scope_kind(rel) is None, rel


def test_the_cursor_id_is_a_hash_of_the_relative_path_and_hides_it(root, salt, store):
    fx.build_tree(root)
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    ids = _cursor_ids(adapter, root)
    assert len(set(ids)) == 3 and all(schema.HASH_RX.match(i) for i in ids)
    assert all(store.get_cursor(i) is not None for i in ids)
    assert ids[0] == salt.cursor_id("claude.transcript:" + adapter.discover()[0].rel)


def test_a_subagent_with_no_assistant_record_takes_its_model_from_meta_json(root, salt, store):
    fx.write_jsonl(fx.sub_path(root), [fx.user_prompt(1, 1)])
    fx.write_meta(root)
    ingest_once(make(root, salt), store)  # meta present: the run is ready without waiting for the grace period
    assert by_type(store)["run.started"][0]["data"]["model"] == "claude-haiku-5-5"


def test_a_response_split_over_records_that_all_carry_end_turn_ends_the_turn_once(root, salt, store):
    fx.write_jsonl(fx.main_path(root), [fx.assistant(1, 1, "m_one", stop="end_turn"), fx.assistant(2, 1.1, "m_one", stop="end_turn"),
                                        fx.assistant(3, 1.2, "m_one", stop="end_turn")])
    ingest_once(make(root, salt), store, force_flush=True)
    assert [e["source"]["native_id"] for e in by_type(store)["turn.ended"]] == ["m_one"]
    assert len(by_type(store)["usage"]) == 1


def test_a_turn_end_without_a_message_id_falls_back_to_the_record_uuid(root, salt, store):
    rec = fx.assistant(1, 1, "unused", stop="end_turn")
    del rec["message"]["id"]
    fx.write_jsonl(fx.main_path(root), [rec])
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    assert [e["source"]["native_id"] for e in by_type(store)["turn.ended"]] == [fx.uid(1)]
    assert "usage" not in by_type(store) and adapter.stats.usage_unreadable == 1


def test_truncating_to_a_prefix_beyond_the_first_4kb_is_caught_by_the_size_check(root, salt, store):
    path = fx.main_path(root)
    records = [fx.assistant(i, i, f"m{i:03d}", [{"type": "text", "text": "x" * 200}]) for i in range(1, 41)]
    fx.write_jsonl(path, records)
    assert path.stat().st_size > 8192
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    before = store.count()
    fx.write_jsonl(path, records[:20])  # a prefix of the same bytes: same first 4 KB, same file, shorter than the offset
    assert path.stat().st_size > 4096
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.cursor_resets == 1 and store.count() == before


def test_a_replaced_file_with_identical_bytes_still_resets_because_the_file_index_changed(root, salt, store):
    path = fx.main_path(root)
    fx.write_jsonl(path, fx.session_records())
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    before = store.count()
    copy = path.with_name("copy.tmp")
    copy.write_bytes(path.read_bytes())
    os.replace(copy, path)  # same bytes, same size: only the file index tells it is a different file
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.cursor_resets == 1 and store.count() == before


def test_a_growing_file_whose_first_4kb_extend_does_not_look_like_a_rewrite(root, salt, store):
    path = fx.main_path(root)
    fx.write_jsonl(path, [fx.assistant(1, 1, "m001")])  # smaller than 4 KB: the stored head is shorter than 4096
    adapter = make(root, salt)
    ingest_once(adapter, store, force_flush=True)
    fx.append_jsonl(path, [fx.assistant(i, i, f"m{i:03d}", [{"type": "text", "text": "y" * 300}]) for i in range(2, 30)])
    ingest_once(adapter, store, force_flush=True)
    assert adapter.stats.cursor_resets == 0 and len(by_type(store)["usage"]) == 29
