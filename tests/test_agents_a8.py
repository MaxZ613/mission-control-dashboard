"""Stage 3 A8 (the user's decisions of 2026-11-17): Antigravity image cost and Claude's automatic titles.

Images: one billed image per generate_image call in a step whose status is DONE, read from the tool NAME and the step status
only (never the args: Prompt and ImageName are content), stored as a zero-token usage event of imagen-3.0-generate-002 and
priced at $0.04 each. ai-title: read exactly like custom-title (titles opt-in ON only, hidden at semi and full), and a title
the user set wins over it whatever the order. Synthetic trees only.
"""

import json
import logging
import tempfile
from datetime import datetime, timezone

import agents_antigravity_fixtures as ag
import pytest

from core.agents import api, prices, projections, schema
from core.agents.adapters import antigravity as agm
from core.agents.adapters.antigravity import AntigravityTranscriptAdapter
from core.agents.adapters.claude_transcript import IGNORED_TYPES, TITLE_TYPES, ClaudeTranscriptAdapter
from core.agents.agents_settings import AgentsSettings
from core.agents.ingest import ingest_once
from core.agents.salt import Salt
from core.agents.store import Store
from tools import demo_agents as da

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=timezone.utc)
PROMPT = "CANARY-IMAGE-PROMPT a lighthouse at dusk"
IMAGE_NAME = "canary_secret_project_logo"


@pytest.fixture(autouse=True)
def private_temp(tmp_path, monkeypatch):
    folder = tmp_path / "temp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))


@pytest.fixture
def salt():
    return Salt.fixed()


@pytest.fixture
def store(salt):
    with Store(":memory:", salt) as s:
        yield s


def image_call(name="generate_image"):
    return {"name": name, "args": {"Prompt": PROMPT, "ImageName": IMAGE_NAME, "AspectRatio": "16:9"}}


def image_step(index, status="DONE", calls=None, **kw):
    rec = ag.step(index, "PLANNER_RESPONSE", status=status, **kw)
    rec["tool_calls"] = calls if calls is not None else [image_call()]
    return rec


def ingest(root, salt, store):
    t = AntigravityTranscriptAdapter(root, salt, clock=lambda: NOW)
    ingest_once(t, store)
    return t


def image_events(store):
    return [e for e in store.iter_events() if e["type"] == "usage" and e["data"].get("images")]


# --- images: the adapter -------------------------------------------------------------------------------------------------
def test_a_done_generate_image_step_is_one_image_event_and_nothing_of_its_args(tmp_path, salt, store, caplog):
    caplog.set_level(logging.DEBUG)
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT"), image_step(1)])
    t = ingest(root, salt, store)
    (event,) = image_events(store)
    assert event["data"] == {"model": "imagen-3.0-generate-002", "input": 0, "output": 0, "cache_read": 0,
                             "cache_write": 0, "images": 1, "cost_basis": "unknown", "billing": "api"}
    assert event["source"]["native_id"] == f"{ag.CONV1}:1:0:image" and event["run_id"] == agm.run_id_of(ag.CONV1)
    assert event["ts"] == ag.stored_ts(1)
    text = json.dumps(list(store.iter_events())) + caplog.text
    for marker in ("CANARY", "lighthouse", IMAGE_NAME, "16:9", "generate_image"):  # the tool name is hashed like any
        assert marker not in text, marker
    assert t.stats.images == {"done": 1}


@pytest.mark.parametrize("status,counted", [("ERROR", "error"), ("RUNNING", "running"), ("INVALID", "invalid"),
                                            ("SOMETHING", "other"), (None, "none")])
def test_a_step_that_is_not_done_bills_nothing(tmp_path, salt, store, status, counted):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [image_step(1, status=status)])
    t = ingest(root, salt, store)
    assert image_events(store) == []
    assert t.stats.images == {counted: 1}


def test_running_then_done_is_one_image_and_a_reread_adds_nothing(tmp_path, salt, store):
    root = tmp_path / "ag"
    path = ag.write_steps(root, ag.CONV1, [image_step(1, status="RUNNING")])
    t = ingest(root, salt, store)
    assert image_events(store) == []
    with path.open("ab") as f:  # the same step line, now DONE, then an exact repeat of it
        f.write(json.dumps(image_step(1)).encode() + b"\n" + json.dumps(image_step(1)).encode() + b"\n")
    ingest_once(t, store)
    assert len(image_events(store)) == 1
    fresh = AntigravityTranscriptAdapter(root, salt, clock=lambda: NOW)  # a cursor-less re-read of the whole file
    for batch in fresh.poll(lambda _id: None, force_flush=True):
        store.append(batch.events)
    assert len(image_events(store)) == 1


def test_each_call_in_a_done_step_is_one_image_and_only_the_exact_name_counts(tmp_path, salt, store):
    root = tmp_path / "ag"
    calls = [image_call(), image_call(), {"name": "view_file", "args": {"Path": "x"}}, image_call("Generate_Image"),
             image_call("generate_image_v2"), {"args": {"Prompt": PROMPT}}, "not a call"]
    ag.write_steps(root, ag.CONV1, [image_step(1, calls=calls), image_step(2, status="ERROR"), image_step(3)])
    t = ingest(root, salt, store)
    keys = sorted(e["source"]["native_id"] for e in image_events(store))
    assert keys == [f"{ag.CONV1}:1:0:image", f"{ag.CONV1}:1:1:image", f"{ag.CONV1}:3:0:image"]
    assert t.stats.images == {"done": 3, "error": 1}
    assert t.stats.as_counts()["images.done"] == 3  # in the health counts, numbers only


def test_images_add_no_tokens_and_price_at_four_cents(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [image_step(i, tokens=(100, 0, 10)) for i in range(1, 5)]
                   + [image_step(5, status="ERROR"), image_step(6, status="ERROR")])
    ingest(root, salt, store)
    events = list(store.iter_events())
    row = projections.usage_by_run(events)[agm.run_id_of(ag.CONV1)]
    assert (row["input"], row["output"]) == (400, 40)  # the planner steps' own tokens only
    table = prices.load_table()
    cost = sum(prices.price_usage(e["data"], e["ts"], kind="antigravity", table=table).cost_usd
               for e in image_events(store))
    assert cost == pytest.approx(4 * 0.04)  # 4 billed of 6 attempts: the failed (429) steps cost nothing


def test_an_image_generator_subagent_conversation_is_billed_on_its_own_run(tmp_path, salt, store):
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT"), ag.step(1, "PLANNER_RESPONSE")])
    ag.write_subagent(root, ag.CONV1, ag.CONV2, type_name="image-generator")
    ag.write_steps(root, ag.CONV2, [image_step(1), image_step(2)])
    ingest(root, salt, store)
    runs = {e["run_id"] for e in image_events(store)}
    assert runs == {agm.run_id_of(ag.CONV2)}


def test_the_adapter_version_says_it_reads_images():
    assert agm.ADAPTER_VERSION == "1.3.0" and agm.IMAGE_MODEL in prices.load_table().models


# --- images: the schema ---------------------------------------------------------------------------------------------------
def test_the_images_field_is_bounded_metadata_and_the_image_model_is_model_shaped():
    assert schema.DATA_FIELDS["usage"]["images"] == schema.M("int", (0, 10 ** 6))
    assert schema.MODEL_RX.fullmatch("imagen-3.0-generate-002")
    assert not schema.MODEL_RX.fullmatch("imagenation of a secret project")
    base = da.usage(da.run_id("antigravity", 1), "2026-11-16T10:00:00.000Z", 1, kind="antigravity",
                    model="imagen-3.0-generate-002", tokens=(0, 0, 0, 0), billing="api", images=1)
    schema.validate_event(base)
    for bad in (-1, 10 ** 6 + 1, "1", 1.5, True):
        event = json.loads(json.dumps(base))
        event["data"]["images"] = bad
        with pytest.raises(schema.SchemaError):
            schema.validate_event(event)


# --- ai-title ---------------------------------------------------------------------------------------------------------------
def claude_tree(tmp_path, records):
    home = tmp_path / "claude"
    path = home / "projects" / "C--work-proj" / f"{SID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in records))
    return home


SID = "a8a8a8a8-0000-4000-8000-000000000001"


def rec(kind, second, **fields):
    return {"type": kind, "sessionId": SID, "timestamp": f"2026-11-16T10:00:{second:02d}.000Z", **fields}


def assistant(second):
    return rec("assistant", second, uuid=f"00000000-0000-4000-8000-0000000000{second:02d}", cwd="C:\\work\\proj",
               message={"id": f"msg_{second}", "model": "claude-opus-5-5", "role": "assistant", "stop_reason": None,
                        "usage": {"input_tokens": 1, "output_tokens": 1}, "content": []})


def claude_ingest(home, salt, store, titles):
    adapter = ClaudeTranscriptAdapter(home, salt, clock=lambda: NOW, titles=lambda: titles)
    ingest_once(adapter, store)
    return adapter


def titles_of(store):
    return [(e["data"]["title_source"], e["data"]["title"]) for e in store.iter_events() if e["type"] == "run.title"]


def test_ai_title_is_a_title_source_read_only_with_the_opt_in(tmp_path, salt):
    assert TITLE_TYPES["ai-title"] == "aiTitle" and "ai-title" in IGNORED_TYPES
    assert "ai-title" in schema.TITLE_SOURCES and schema.AUTO_TITLE_SOURCES == {"ai-title"}
    home = claude_tree(tmp_path, [assistant(1), rec("ai-title", 2, aiTitle="Fix the login bug", extra="CANARY drop")])
    with Store(":memory:", salt) as off:
        adapter = claude_ingest(home, salt, off, titles=False)
        assert titles_of(off) == [] and adapter.stats.ignored_records == 1
    with Store(":memory:", salt) as on:
        claude_ingest(home, salt, on, titles=True)
        assert titles_of(on) == [("ai-title", "Fix the login bug")]
        (event,) = [e for e in on.iter_events() if e["type"] == "run.title"]
        assert event["content_level"] == schema.TITLE_LEVEL and "CANARY" not in json.dumps(event)


def test_a_secret_shaped_ai_title_is_cleaned_like_a_custom_title(tmp_path, salt, store):
    home = claude_tree(tmp_path, [assistant(1), rec("ai-title", 2, aiTitle="sk-ant-api03-" + "A" * 80)])
    claude_ingest(home, salt, store, titles=True)
    assert all("sk-ant" not in t for _s, t in titles_of(store))


def served_title(tmp_path, order, *, level="off", titles=True):
    run = da.run_id("claude-code", 7)
    events = [da.started(run, "2026-11-16T10:00:00.000Z", model="claude-opus-5-5"),
              da.status(run, "2026-11-16T11:59:00.000Z", "working")]
    for i, (source, title) in enumerate(order):
        events.append(da.title_event(run, f"2026-11-16T10:0{i + 1}:00.000Z", title, kind="claude-code", source=source))
    path = tmp_path / f"s{len(list(tmp_path.iterdir()))}.sqlite3"
    with Store(path, Salt.fixed()) as s:
        s.append(events)
    view = api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: AgentsSettings({}, titles, "file"))
    answer = api.live(view, level, NOW)
    rows = [r for group in answer["groups"] for r in group["runs"]] if "groups" in answer else answer["runs"]
    assert len(rows) == 1
    return rows[0]["title"]


@pytest.mark.parametrize("order,want", [
    ([("ai-title", "Auto")], "Auto"),
    ([("ai-title", "Auto"), ("custom-title", "Mine")], "Mine"),
    ([("custom-title", "Mine"), ("ai-title", "Auto")], "Mine"),  # a later automatic title never replaces the user's
    ([("agent-name", "Named"), ("ai-title", "Auto")], "Named"),
    ([("ai-title", "Auto 1"), ("ai-title", "Auto 2")], "Auto 2"),  # among automatic titles the latest wins
    ([("custom-title", "Mine 1"), ("ai-title", "Auto"), ("custom-title", "Mine 2")], "Mine 2"),
])
def test_a_title_the_user_set_wins_over_the_automatic_one(tmp_path, order, want):
    assert served_title(tmp_path, order) == want


@pytest.mark.parametrize("level", ["semi", "full"])
def test_an_ai_title_is_hidden_at_semi_and_full_and_with_titles_off(tmp_path, level):
    assert served_title(tmp_path, [("ai-title", "Auto")], level=level) is None
    assert served_title(tmp_path, [("ai-title", "Auto")], titles=False) is None


# --- the agent-mode root cap (A3d's 256 missed the idle budget) ---------------------------------------------------------------
def test_the_root_cap_is_128_and_the_rescan_stays_at_30_s():
    from core.agents.adapters import claude_3p as c3
    assert c3.MAX_ROOTS == 128  # 256 measured 1.07 % of one core idle (limit 1 %); see docs/briefs/s3-a8-report.md
    assert c3.RESCAN_S == 30.0  # a resumed session still shows within about 30 s


def test_the_default_cap_watches_the_newest_128_roots_and_counts_the_rest(tmp_path):
    import os
    import agents_a3d_fixtures as f3
    from core.agents.adapters import claude_3p as c3
    base = tmp_path / "local" / "Claude-3p"
    sids = [f"{0xbb000000 + i:08x}" for i in range(130)]
    for i, sid in enumerate(sids):
        root = f3.session_root(base, sid)
        os.utime(root, ns=(10 ** 18 + i * 10 ** 9, 10 ** 18 + i * 10 ** 9))
    watch = c3.RootWatch(base)
    kept = sorted(r.rel.split("/")[3] for r in watch.roots())
    assert kept == sorted(sids[2:]) and watch.stats.roots_skipped == 2


# --- the --images backfill (history the collector's cursors are already past) --------------------------------------------
def _backfill_module():
    import importlib.util
    from helpers import ROOT
    spec = importlib.util.spec_from_file_location("agents_backfill_a8", ROOT / "tools" / "agents_backfill.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def pre_a8_store(tmp_path):
    """A private store folder as adapter 1.1.0 left it: Antigravity runs and their text usage, no image events, cursors at
    the end of every transcript."""
    from core.agents import collector
    folder = tmp_path / "localappdata" / "MissionControl" / "agents"
    collector.ensure_private_dir(folder)
    salt = Salt.load_or_create(folder)
    root = tmp_path / "ag"
    ag.write_steps(root, ag.CONV1, [ag.step(0, "USER_INPUT"), image_step(1, tokens=(10, 0, 1)), image_step(2),
                                    image_step(3, status="ERROR")])
    ag.write_steps(root, ag.CONV2, [ag.step(0, "USER_INPUT"), image_step(1)])
    path = folder / "events.sqlite3"
    with Store(path, salt) as store:
        ingest_once(AntigravityTranscriptAdapter(root, salt, clock=lambda: NOW), store)
        store._conn.execute("DELETE FROM events WHERE type = 'usage' AND json_extract(body, '$.data.images') IS NOT NULL")
        store._conn.execute("DELETE FROM events WHERE run_id = ?", (agm.run_id_of(ag.CONV2),))  # CONV2 was wiped
    return path, root


def _store_state(path):
    with Store(path, Salt.load_or_create(path.parent)) as store:
        events = list(store.iter_events())
        cursors = store._conn.execute("SELECT * FROM cursors ORDER BY cursor_id").fetchall()
    return events, cursors


def test_the_images_backfill_inserts_only_the_images_of_stored_runs_and_moves_no_cursor(pre_a8_store, capsys):
    bf = _backfill_module()
    path, root = pre_a8_store
    before, cursors = _store_state(path)
    assert not [e for e in before if e["data"].get("images")]
    assert bf.main(["--images", "--dry-run", "--store", str(path), "--antigravity-dir", str(root)]) == 0
    out = capsys.readouterr().out
    assert "to_insert=2" in out and "run_not_in_store=1" in out and _store_state(path) == (before, cursors)
    assert bf.main(["--images", "--store", str(path), "--antigravity-dir", str(root)]) == 0
    assert "inserted=2" in capsys.readouterr().out
    after, cursors_after = _store_state(path)
    added = [e for e in after if e not in before]
    assert cursors_after == cursors and len(added) == 2
    assert {e["source"]["native_id"] for e in added} == {f"{ag.CONV1}:1:0:image", f"{ag.CONV1}:2:0:image"}
    assert all(e["type"] == "usage" and e["data"]["images"] == 1 for e in added)
    assert agm.run_id_of(ag.CONV2) not in {e["run_id"] for e in after}  # wiped history stays gone
    assert bf.main(["--images", "--store", str(path), "--antigravity-dir", str(root)]) == 0  # twice: nothing more
    out = capsys.readouterr().out
    assert "inserted=0" in out and "already_stored=2" in out
    assert "\\" not in out and "/" not in out and "CANARY" not in out  # counts only


def test_the_images_backfill_refuses_while_the_collector_holds_the_lock(pre_a8_store, capsys):
    from core.agents import collector
    bf = _backfill_module()
    path, root = pre_a8_store
    before = _store_state(path)
    lock = collector.FileLock(path.parent / collector.LOCK_FILE)
    assert lock.acquire()
    try:
        assert bf.main(["--images", "--store", str(path), "--antigravity-dir", str(root)]) == bf.EXIT_RUNNING
    finally:
        lock.release()
    assert _store_state(path) == before
