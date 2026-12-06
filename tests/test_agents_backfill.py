"""A6 review S3 and S7: usage fields a newer adapter adds reach usage events that are already stored (the store's fill-in,
and the one-shot backfill tool); Claude's request type is carried and only the standard type is priced."""

import copy
import importlib.util
import json

import agents_fixtures as fx
import pytest
from helpers import ROOT

from core.agents import collector, prices, schema
from core.agents.adapters.claude_transcript import ClaudeTranscriptAdapter
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store

spec = importlib.util.spec_from_file_location("agents_backfill", ROOT / "tools" / "agents_backfill.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

TS = "2026-11-16T10:00:00.000Z"
NEW = ("cache_write_1h", "speed", "service_tier", "inference_geo")


def usage_event(data, version="1.2.0"):
    return schema.build_event(
        "usage", agent_kind="claude-code", native_key="msg_01ABCDEFGHJKMNPQRSTVWXYZ", ts=TS, observed_ts=TS,
        run_id=schema.make_run_id("claude-code", "11111111-1111-4111-8111-111111111111"), data=data,
        source_kind="claude.transcript", adapter_version=version)


BASE = {"model": "claude-opus-5-5", "input": 10, "output": 100, "cache_read": 0, "cache_write": 100000,
        "cost_basis": "unknown", "billing": "subscription"}


# --- S3: the store's fill-in --------------------------------------------------------------------------------------------
def test_a_re_read_usage_fills_the_new_fields_once_and_reprices():
    with Store(":memory:", Salt.fixed()) as store:
        store.append([usage_event(BASE, "1.0.0")])
        before = prices.price_usage(next(store.iter_events())["data"], TS, kind="claude-code").cost_usd
        newer = dict(BASE, cache_write_1h=100000, speed="standard", service_tier="standard", inference_geo="global")
        result = store.append([usage_event(newer)])
        assert result.inserted == 0 and result.filled == 1
        stored = next(store.iter_events())["data"]
        assert {k: stored[k] for k in NEW} == {k: newer[k] for k in NEW}
        after = prices.price_usage(stored, TS, kind="claude-code").cost_usd
        tokens = 10 * 4 / 1e6 + 100 * 20 / 1e6  # input and output
        assert before == pytest.approx(0.5 + tokens) and after == pytest.approx(0.8 + tokens)  # 0.1 M at 5.00 vs 8.00
        assert store.append([usage_event(newer)]).filled == 0  # once: nothing left to fill


def test_the_fill_in_never_changes_a_value_and_only_touches_the_listed_fields():
    with Store(":memory:", Salt.fixed()) as store:
        store.append([usage_event(dict(BASE, cache_write_1h=10))])
        other = dict(BASE, input=999, output=1, cache_write_1h=99999, speed="other")
        assert store.append([usage_event(other)]).filled == 1  # only speed was absent
        stored = next(store.iter_events())["data"]
        assert stored["cache_write_1h"] == 10 and stored["input"] == 10 and stored["output"] == 100
        assert stored["speed"] == "other" and "service_tier" not in stored


# --- S7: the request type -----------------------------------------------------------------------------------------------
def _claude_tree(tmp_path, usage_patch):
    root = tmp_path / "claude"
    records = fx.session_records()
    for rec in records:
        use = rec.get("message", {}).get("usage") if isinstance(rec.get("message"), dict) else None
        if isinstance(use, dict):
            usage_patch(use)
    fx.write_jsonl(fx.main_path(root), records)
    return root


def _usage_rows(root, salt):
    with Store(":memory:", salt) as store:
        ingest_once(ClaudeTranscriptAdapter(root, salt), store)
        return [e["data"] for e in store.iter_events() if e["type"] == "usage"]


@pytest.mark.parametrize("given, kept", [
    ({"speed": "standard", "service_tier": "standard", "inference_geo": "global"},
     {"speed": "standard", "service_tier": "standard", "inference_geo": "global"}),
    ({"speed": "fast", "service_tier": "priority", "inference_geo": "us-east"},
     {"speed": "other", "service_tier": "other", "inference_geo": "other"}),
    ({"speed": None, "service_tier": None, "inference_geo": None}, {}),
    ({"speed": "AKIA" + "Q" * 16, "service_tier": 5, "inference_geo": {"x": 1}},
     {"speed": "other", "service_tier": "other", "inference_geo": "other"}),
])
def test_the_request_type_is_a_closed_list_and_anything_else_is_other(tmp_path, given, kept):
    def patch(use):
        for k in ("speed", "service_tier", "inference_geo"):
            use.pop(k, None)
        use.update(given)
    rows = _usage_rows(_claude_tree(tmp_path, patch), Salt.fixed())
    assert rows and all({k: r[k] for k in ("speed", "service_tier", "inference_geo") if k in r} == kept for r in rows)
    assert "AKIA" not in json.dumps(rows)


@pytest.mark.parametrize("field, value, priced", [
    (None, None, True), ("speed", "standard", True), ("service_tier", "standard", True), ("inference_geo", "global", True),
    ("speed", "other", False), ("service_tier", "other", False), ("inference_geo", "other", False),
    ("speed", "fast", False), ("service_tier", "priority", False), ("inference_geo", "us", False),
])
def test_only_the_standard_request_type_is_priced(field, value, priced):
    data = dict(BASE, cache_write=0) if field is None else dict(BASE, cache_write=0, **{field: value})
    cost = prices.price_usage(data, TS, kind="claude-code").cost_usd
    assert (cost is not None) is priced
    if priced:
        assert cost == pytest.approx(10 * 4 / 1e6 + 100 * 20 / 1e6)


# --- S3: the backfill tool ----------------------------------------------------------------------------------------------
def _one_hour(use):
    use["cache_creation"] = {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": use["cache_creation_input_tokens"]}
    use["inference_geo"] = "global"


@pytest.fixture
def old_store(tmp_path):
    """A private store folder holding what adapter 1.0.0 stored: usage without the new fields."""
    folder = tmp_path / "localappdata" / "MissionControl" / "agents"
    collector.ensure_private_dir(folder)
    salt = Salt.load_or_create(folder)
    root = _claude_tree(tmp_path, _one_hour)
    path = folder / "events.sqlite3"
    with Store(path, salt) as store:
        ingest_once(ClaudeTranscriptAdapter(root, salt), store)
        store._conn.execute("UPDATE events SET body = json_remove(body, '$.data.cache_write_1h', '$.data.speed', "
                            "'$.data.service_tier', '$.data.inference_geo') WHERE type = 'usage'")
        n = store._conn.execute("SELECT COUNT(*) FROM events WHERE type = 'usage'").fetchone()[0]
    return path, root, n


def _state(path):
    with Store(path, Salt.load_or_create(path.parent)) as store:
        usage = {e["event_id"]: e["data"] for e in store.iter_events() if e["type"] == "usage"}
        cursors = store._conn.execute("SELECT * FROM cursors ORDER BY cursor_id").fetchall()
        return usage, cursors, store.count()


def test_the_backfill_fills_stored_usage_only_and_moves_no_cursor(old_store, capsys):
    path, root, n = old_store
    usage, cursors, count = _state(path)
    assert n > 0 and not any("cache_write_1h" in d for d in usage.values())
    assert bf.main(["--cache-split", "--dry-run", "--store", str(path), "--claude-dir", str(root)]) == 0
    assert f"to_fill={n}" in capsys.readouterr().out and _state(path) == (usage, cursors, count)  # dry run: no write
    assert bf.main(["--cache-split", "--store", str(path), "--claude-dir", str(root)]) == 0
    out = capsys.readouterr().out
    assert f"filled={n}" in out and "inserted=0" in out
    after, cursors_after, count_after = _state(path)
    assert cursors_after == cursors and count_after == count
    assert all(d["cache_write_1h"] == d["cache_write"] and d["inference_geo"] == "global" for d in after.values())
    assert bf.main(["--cache-split", "--store", str(path), "--claude-dir", str(root)]) == 0  # again: nothing left
    assert "filled=0" in capsys.readouterr().out


def test_the_backfill_never_brings_back_a_wiped_event(old_store, capsys):
    path, root, n = old_store
    with Store(path, Salt.load_or_create(path.parent)) as store:
        gone = store._conn.execute("SELECT event_id FROM events WHERE type = 'usage' LIMIT 1").fetchone()[0]
        store._conn.execute("DELETE FROM events WHERE event_id = ?", (gone,))
    assert bf.main(["--cache-split", "--store", str(path), "--claude-dir", str(root)]) == 0
    out = capsys.readouterr().out
    assert "not_in_store=1" in out and "inserted=0" in out and f"filled={n - 1}" in out
    assert gone not in _state(path)[0]


def test_the_backfill_refuses_while_the_collector_holds_the_lock(old_store, capsys):
    path, root, _ = old_store
    before = _state(path)
    lock = collector.FileLock(path.parent / collector.LOCK_FILE)
    assert lock.acquire()
    try:
        assert bf.main(["--cache-split", "--store", str(path), "--claude-dir", str(root)]) == bf.EXIT_RUNNING
    finally:
        lock.release()
    assert "stop it first" in capsys.readouterr().out and _state(path) == before


def test_the_backfill_needs_an_existing_store_and_salt(tmp_path, capsys):
    assert bf.main(["--cache-split", "--store", str(tmp_path / "none.sqlite3")]) == bf.EXIT_USAGE
    (tmp_path / "s.sqlite3").write_bytes(b"")
    assert bf.main(["--cache-split", "--store", str(tmp_path / "s.sqlite3")]) == bf.EXIT_USAGE
    assert not (tmp_path / "events.salt").exists()  # never created


def test_the_backfill_prints_counts_only(old_store, capsys):
    path, root, _ = old_store
    bf.main(["--cache-split", "--store", str(path), "--claude-dir", str(root)])
    out = capsys.readouterr().out
    assert "\\" not in out and "/" not in out and fx.SYNTH_TEXT not in out and "@" not in out


def test_the_backfill_refuses_while_the_collector_holds_only_the_mutex(old_store, capsys, monkeypatch):
    path, root, _ = old_store
    before = _state(path)

    class Held:  # the collector's named mutex is taken; its lock file is free
        def __init__(self, name):
            self.name = name

        def acquire(self):
            return False

        def release(self):
            pass
    monkeypatch.setattr(bf.collector, "NamedMutex", Held)
    assert bf.main(["--cache-split", "--store", str(path), "--claude-dir", str(root)]) == bf.EXIT_RUNNING
    assert "stop it first" in capsys.readouterr().out and _state(path) == before
