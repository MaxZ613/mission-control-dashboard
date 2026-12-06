"""Event schema v1: the tags as data, the strict validator, deterministic ids, the ULID."""

import copy

import pytest

from core.agents import schema
from core.agents.schema import SchemaError, build_event, make_event_id, make_run_id, new_ulid, validate_event

RUN = make_run_id("claude-code", "s1")
TS = "2026-11-15T12:00:00.000Z"
SECRET = "sk" "-CANARYabcdefghijklmnopqrstuv"


@pytest.fixture(autouse=True)
def _fresh_ulid_state(monkeypatch):
    monkeypatch.setattr(schema, "_ulid_last", (0, 0))  # the ULID counter is module state: each test starts clean


def event(etype="usage", data=None, **over):
    base_data = {"model": "claude-sonnet-5-5", "input": 1, "output": 2, "cache_read": 3, "cache_write": 4,
                 "cost_basis": "unknown", "billing": "subscription"}
    kwargs = dict(agent_kind="claude-code", native_key="msg_1", ts=TS, observed_ts=TS, run_id=RUN,
                  data=base_data if data is None else data, source_kind="claude.transcript", adapter_version="1.0.0")
    kwargs.update(over)
    return build_event(etype, **kwargs)


def test_tags_are_data_and_every_type_has_a_table():
    table = schema.tags_table()
    assert set(table) == set(schema.EVENT_TYPES) == set(schema.NATIVE_KEY)
    for fields in table.values():
        assert set(fields.values()) <= {"M", "M_ID", "C"}
    assert table["run.started"]["project_label"] == "M_ID" and table["run.started"]["branch"] == "M_ID"
    assert table["run.started"]["title"] == "C" and table["usage"]["model"] == "M"
    assert schema.c_fields("tool.started") == {"tool_input", "file_path"}
    assert schema.c_fields("usage") == frozenset()


def test_a_valid_event_passes_and_carries_the_documented_envelope():
    e = event()
    validate_event(e)
    assert e["schema"] == 1 and e["content_level"] == "none" and e["redaction"] == {"version": "1", "hits": 0}
    assert e["root_run_id"] == e["run_id"] and e["parent_run_id"] is None and e["retry_of_run_id"] is None
    assert e["source"]["auth"] == "file-watch" and e["source"]["native_id"] == "msg_1"
    assert set(e) == {"schema", "event_id", "source", "ts", "observed_ts", "agent", "attribution", "run_id", "parent_run_id",
                      "root_run_id", "link", "retry_of_run_id", "type", "data", "content_level", "redaction"}


@pytest.mark.parametrize("path, mutate", [
    ("unknown top-level field", lambda e: e.update(extra=1)),
    ("unknown data field", lambda e: e["data"].update(surprise=1)),
    ("unknown source field", lambda e: e["source"].update(path="x")),
    ("unknown agent field", lambda e: e["agent"].update(host="x")),
    ("missing data", lambda e: e.pop("data")),
    ("missing required field", lambda e: e["data"].pop("model")),
    ("required field null", lambda e: e["data"].update(model=None)),
    ("enum violated", lambda e: e["data"].update(billing="free")),
    ("regex violated", lambda e: e["data"].update(model="has space")),
    ("a path in a model", lambda e: e["data"].update(model="C:\\x\\y")),
    ("a bool is not an int", lambda e: e["data"].update(input=True)),
    ("a float is not an int", lambda e: e["data"].update(input=1.5)),
    ("negative count", lambda e: e["data"].update(output=-1)),
    ("bad cost basis", lambda e: e["data"].update(cost_basis="guess")),
    ("NaN cost", lambda e: e["data"].update(cost_usd=float("nan"))),
    ("bad timestamp", lambda e: e.update(ts="2026-11-15 12:00:00")),
    ("bad event type", lambda e: e.update(type="usage2")),
    ("bad content level", lambda e: e.update(content_level="all")),
    ("opt-in naming a non-content field", lambda e: e.update(content_level="opt-in:model")),
    ("bad uuid", lambda e: e.update(run_id="not-a-uuid")),
    ("bad link", lambda e: e.update(link="friend")),
    ("not an object", lambda e: e.update(data=[1])),
])
def test_validator_rejects(path, mutate):
    e = event()
    mutate(e)
    with pytest.raises(SchemaError):
        validate_event(e)


def test_validator_rejects_a_non_dict_and_a_missing_type():
    for bad in (None, [], "x"):
        with pytest.raises(SchemaError):
            validate_event(bad)
    with pytest.raises(SchemaError):
        validate_event({"data": {}})


def test_building_an_event_with_a_content_field_is_refused_by_default():
    with pytest.raises(SchemaError, match="content"):
        event("tool.started", {"tool_use_id": "t1", "tool": "Bash", "tool_input": "echo hi"})


def test_a_c_field_under_content_level_none_is_refused_for_every_type():
    for etype in schema.EVENT_TYPES:
        for name in schema.c_fields(etype):
            e = copy.deepcopy(event())
            e.update(type=etype, data={name: "content"})
            with pytest.raises(SchemaError, match="content"):
                validate_event(e)


def test_opt_in_accepts_exactly_the_named_content_fields():
    ok = {"tool_use_id": "t1", "tool": "Bash", "tool_input": "x"}
    e = event("tool.started", ok, content_level="opt-in:tool_input")
    validate_event(e)
    e["data"]["file_path"] = "a"  # a second C field that is not named
    with pytest.raises(SchemaError):
        validate_event(e)


def test_identifying_values_must_be_in_reduced_form():
    base = {"project_label": "C:\\Users\\someone", "branch": "feature/x"}
    for key in base:
        with pytest.raises(SchemaError, match="reduced"):
            event("run.started", {key: base[key]})
    e = event("run.started", {"project_label": "h:0123456789abcdef", "branch": "l:my branch"})
    assert e["data"]["project_label"].startswith("h:")
    with pytest.raises(SchemaError):
        event("run.started", {"project_label": "h:XYZ"})
    with pytest.raises(SchemaError):
        event("run.started", {"transcript": "projects/x/y.jsonl"})


def test_run_status_is_an_observation_with_no_from_field():
    e = event("run.status", {"status": "waiting_approval", "waiting_for": "permission prompt"})
    assert "from" not in schema.DATA_FIELDS["run.status"]
    with pytest.raises(SchemaError):
        event("run.status", {"status": "waiting_approval", "from": "working"})
    with pytest.raises(SchemaError):
        event("run.status", {"status": "napping"})


def test_run_started_carries_the_harness_block_with_a_null_tag():
    e = event("run.started", {"harness_shape_hash": "0123456789abcdef", "controllable": []})
    assert "harness_tag" not in e["data"] and e["data"]["controllable"] == []
    with pytest.raises(SchemaError):
        event("run.started", {"harness_shape_hash": "NOT-HEX"})
    with pytest.raises(SchemaError):
        event("run.started", {"controllable": ["fly"]})


def test_error_messages_never_echo_the_offending_value():
    for mutate in (lambda e: e["data"].update(model=SECRET + " x"), lambda e: e["data"].update(surprise=SECRET),
                   lambda e: e["data"].update({SECRET: 1}), lambda e: e.update({SECRET: 1}),
                   lambda e: e.update(content_level=SECRET), lambda e: e["data"].update(billing=SECRET)):
        e = event()
        mutate(e)
        with pytest.raises(SchemaError) as caught:
            validate_event(e)
        assert "CANARY" not in str(caught.value) and "CANARY" not in repr(caught.value)


def test_the_run_summary_requires_its_totals_and_days():
    data = {"first_ts": TS, "events": 3, "replaces_through_seq": 9, "input": 1, "output": 1, "cache_read": 0, "cache_write": 0, "tool_calls": 0,
            "errors": 0, "outcome": "unknown", "days": [["2026-11-15", 1, 1, 0, 0]]}
    event("run.summary", data, agent_kind="claude-code", native_key="r:0")
    for bad in ([["2026-11-15", 1, 1, 0]], [["15/11/2026", 1, 1, 0, 0]], [["2026-11-15", 1, 1, 0, -1]], "x",
                [["2026-11-15", 1, 1, 0, 0]] * 401):
        with pytest.raises(SchemaError):
            event("run.summary", {**data, "days": bad})
    with pytest.raises(SchemaError):
        event("run.summary", {k: v for k, v in data.items() if k != "days"})


# --- ids ------------------------------------------------------------------------------------------------------------
def test_event_ids_are_deterministic_and_depend_on_kind_type_and_key():
    a = make_event_id("claude-code", "usage", "msg_1")
    assert a == make_event_id("claude-code", "usage", "msg_1")
    assert len({a, make_event_id("antigravity", "usage", "msg_1"), make_event_id("claude-code", "error", "msg_1"),
                make_event_id("claude-code", "usage", "msg_2")}) == 4
    # pinned: the namespace and the key layout must never change, or every stored event_id would change
    assert a == "dd5aa282-4b88-50cf-935d-0fca2bb9c485"


@pytest.mark.parametrize("key", [None, "", 5, b"x", "has\x1fseparator"])
def test_an_event_without_a_native_key_cannot_be_built(key):
    with pytest.raises(SchemaError):
        make_event_id("claude-code", "usage", key)
    with pytest.raises(SchemaError):
        event(native_key=key)


def test_an_unknown_type_has_no_id():
    with pytest.raises(SchemaError):
        make_event_id("claude-code", "nope", "k")


def test_run_ids_use_session_and_agent_ids():
    main = make_run_id("claude-code", "s1")
    assert main == make_run_id("claude-code", "s1")
    sub = make_run_id("claude-code", "s1", "agent-a")
    assert len({main, sub, make_run_id("claude-code", "s1", "agent-b"), make_run_id("claude-code", "s2"),
                make_run_id("antigravity", "s1")}) == 5
    assert schema.UUID_RX.match(main)
    for bad in ("", None):
        with pytest.raises(SchemaError):
            make_run_id("claude-code", bad)
    with pytest.raises(SchemaError):
        make_run_id("claude-code", "s1", "")


def test_the_usage_key_is_the_message_id_alone_across_agents_runs_and_files():
    one = event(native_key="msg_9", run_id=make_run_id("claude-code", "A"))
    two = event(native_key="msg_9", run_id=make_run_id("claude-code", "B"))
    assert one["event_id"] == two["event_id"]


# --- ULID -----------------------------------------------------------------------------------------------------------
def test_ulids_are_26_crockford_characters_and_sort_by_time():
    values = [new_ulid(now_ms=1_700_000_000_000 + i * 7) for i in range(50)]
    assert all(len(v) == 26 and set(v) <= set(schema._CROCKFORD) for v in values)
    assert values == sorted(values)


def test_ulids_are_unique_and_increase_within_one_millisecond_and_across_a_clock_step_back():
    fixed = [new_ulid(now_ms=1_800_000_000_000, entropy=lambda n: b"\x00" * n) for _ in range(3)]
    assert fixed == sorted(fixed) and len(set(fixed)) == 3
    back = new_ulid(now_ms=1_800_000_000_000 - 5000)
    assert back > fixed[-1]
    many = {new_ulid() for _ in range(5000)}
    assert len(many) == 5000


def test_ulid_overflow_rolls_to_the_next_millisecond():
    ms = 1_900_000_000_000
    top = new_ulid(now_ms=ms, entropy=lambda n: b"\xff" * n)  # random part at its maximum
    nxt = new_ulid(now_ms=ms)
    assert nxt > top and len(nxt) == 26 and nxt[10:] == "0" * 16  # the next millisecond, random part restarted at zero
