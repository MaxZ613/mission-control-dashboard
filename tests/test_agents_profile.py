"""S4 profile tool (tools/agents_profile.py): it never writes the store it is given, and it reports counts and timings."""

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core.agents import api
from tools import agents_profile as prof
from tools import demo_agents


@pytest.fixture()
def demo_store(tmp_path: Path) -> Path:
    return demo_agents.populate_demo_store(tmp_path / "src" / "events.sqlite3")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_stats_reads_the_store_without_changing_a_byte_and_prints_no_content(demo_store, capsys):
    before = digest(demo_store)
    siblings = sorted(p.name for p in demo_store.parent.iterdir())
    assert prof.main(["stats", "--store", str(demo_store)]) == 0
    out = capsys.readouterr().out
    assert digest(demo_store) == before
    assert sorted(p.name for p in demo_store.parent.iterdir()) == siblings  # no -wal / -shm left behind
    stats = prof.store_stats(demo_store)
    conn = sqlite3.connect(demo_store)
    assert stats["events"] == conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    conn.close()
    assert stats["bytes"] == demo_store.stat().st_size and stats["runs"] > 0
    for title in demo_agents.DEMO_PRIVATE:  # names and titles in the demo store never reach the output
        assert title not in out


def test_load_works_on_a_copy_and_reports_every_route_and_the_refresh_parts(demo_store):
    before = digest(demo_store)
    result = prof.run_load(demo_store, seconds=3.5, rate=4, rewrite_at=1.0, routes=prof.ROUTES, out=lambda *_: None)
    assert digest(demo_store) == before
    samples = result["samples"]
    for route in prof.ROUTES:
        assert samples["fetch." + route]["n"] >= 1
        assert samples["bytes." + route]["max"] > 0
    for part in ("refresh.total", "refresh.count_through", "refresh.advance_main", "poll"):
        assert samples[part]["n"] >= 1
    assert result["counts"]["written"] >= 10 and result["counts"]["notices"] >= 2
    assert result["counts"]["rewrites"] == 1 and result["rebuilds"].get("rewritten") == 1
    json.dumps(result)  # serialisable for --json


def test_load_models_the_s4_perf_notices_health_skipped_usage_and_projects_throttled(demo_store):
    """S4-perf F3: as the frontend's noticeRefetcher. --old-notices keeps the earlier model (every query per notice)."""
    now = prof.run_load(demo_store, seconds=4.5, rate=3, routes=prof.ROUTES, out=lambda *_: None)
    assert now["notice_routes"] == ["live", "attention", "usage", "projects", "run"]
    assert now["counts"]["notices"] >= 3
    for route in ("usage", "projects", "health"):  # the first poll, plus at most one notice refetch in 4.5 s
        assert now["samples"]["fetch." + route]["n"] <= 2, route
    assert now["samples"]["fetch.live"]["n"] >= now["counts"]["notices"]
    old = prof.run_load(demo_store, seconds=4.5, rate=3, routes=prof.ROUTES, old_notices=True, out=lambda *_: None)
    assert old["notice_routes"] == list(prof.ROUTES)
    assert old["samples"]["fetch.health"]["n"] >= old["counts"]["notices"]


def test_load_fetches_only_the_mounted_queries(demo_store):
    result = prof.run_load(demo_store, seconds=2.5, rate=2, out=lambda *_: None)
    assert result["routes"] == list(prof.AGENTS_PAGE)
    assert not any(name.startswith(("fetch.usage", "fetch.projects")) for name in result["samples"])


def test_the_writer_events_are_valid_and_make_one_working_run(tmp_path, demo_store):
    store = prof.copy_store(demo_store, tmp_path)
    conn = prof.open_writer(store)
    now = datetime.now(timezone.utc)
    added = sum(prof.insert(conn, prof.working_events(n, now + timedelta(seconds=n))) for n in range(8))
    conn.close()
    assert added == 8
    view = api.AgentsView(store)
    view.refresh(force=True)
    run = demo_agents.run_id("claude-code", prof.WRITER_RUN_N)
    assert run in view.state().meta and view.snapshot()[run].status == "working"


def test_the_timed_lock_is_reentrant_and_counts_only_outer_waits():
    samples = prof.Samples()
    lock = prof.TimedLock(samples)
    with lock:
        with lock:
            pass
    assert samples.values["lockwait.other"] and len(samples.values["lockwait.other"]) == 1
    assert len(samples.values["lockheld.other"]) == 1
