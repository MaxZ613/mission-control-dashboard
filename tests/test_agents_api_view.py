"""Stage 3 A3: the incremental read path (AgentsView) and the usage/pricer seam.

The view must always equal a full rebuild from the store: after random appends read in small slices, after a wipe, after
a prune, and (via the timer rebuild) after an in-place change a reader cannot see. It opens a StoreReader per refresh and
closes it, and its work per refresh is bounded.
"""

import dataclasses
import json
import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import pytest

from core.agents import api, schema
from core.agents import projections as pj
from core.agents.salt import Salt
from core.agents.store import Store, StoreReader, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)


class Mono:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def view_of(path, **kw):
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("local_tz", timezone.utc)
    return api.AgentsView(path, **kw)


def fresh_rows(path, now=NOW):
    with StoreReader.open(path) as reader:
        return pj.StatusTracker().feed(reader.iter_events()).snapshot(now)


def same(view, path, level="off"):
    """The view equals a view built from scratch in one go (status rows, usage, live, attention)."""
    view.refresh(force=True)
    while view._status()["partial"]:
        view.refresh(force=True)
    other = view_of(path, pricer=view.pricer)
    other.refresh(force=True)
    while other._status()["partial"]:
        other.refresh(force=True)
    assert view.full_rows(NOW) == fresh_rows(path)
    for build in (api.live, api.attention, api.usage):
        assert build(view, level, NOW) == build(other, level, NOW)


def random_events(rng, n, runs, start_n=0):
    events = []
    for i in range(n):
        run = rng.choice(runs)
        ts = to_ts(NOW - timedelta(seconds=rng.randint(0, 3 * 24 * 3600)))
        pick = rng.random()
        if pick < 0.35:
            events.append(da.usage(run, ts, start_n + i, tokens=tuple(rng.randint(0, 500) for _ in range(4)),
                                   model=rng.choice(["claude-sonnet-5-5", "claude-opus-5-5"])))
        elif pick < 0.7:
            value = rng.choice(["working", "idle", "waiting_approval", "waiting_input"])
            events.append(da.status(run, ts, value, "permission prompt" if value == "waiting_approval" else None))
        elif pick < 0.8:
            events.append(da.ended(run, ts, rng.choice(["fail", "unknown", "success"])))
        elif pick < 0.9:
            events.append(da.turn_ended(run, ts))
        else:
            events.append(da.started(run, ts, project=rng.choice(da.DEMO_PROJECTS)))
    return events


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_the_incremental_view_equals_a_full_rebuild_after_random_appends_in_small_slices(store, seed):
    rng = random.Random(seed)
    runs = [da.run_id("claude-code", n) for n in range(6)]
    view = view_of(store.path, max_events=37)
    n = 0
    for _ in range(12):
        batch = random_events(rng, rng.randint(1, 80), runs, n)
        n += len(batch)
        store.append(batch)
        view.refresh(force=True)  # reads at most 37 events: often partial
    same(view, store.path)
    assert not view.rebuilds  # appends alone never need a rebuild


def test_after_a_wipe_the_view_drops_everything_and_equals_a_rebuild(store):
    rng = random.Random(7)
    runs = [da.run_id("claude-code", n) for n in range(4)]
    store.append(random_events(rng, 200, runs))
    view = view_of(store.path)
    view.refresh(force=True)
    assert view.state().seq > 0
    store.wipe()
    store.append(random_events(rng, 30, runs, 1000))  # new events after the wipe: max_seq passes the old one again
    view.refresh(force=True)
    # exactly one rebuild, a reset: a wipe also bumps meta.rewrite_gen (A5), but HC-app checks the deletion first, and a
    # rewrite (a shadow rebuild, the view keeps serving) is only what is left when no event went
    assert view.rebuilds == {"deleted": 1} and view._shadow is None
    same(view, store.path)
    assert view.state().fed == 30


def test_a_wipe_with_nothing_after_it_empties_the_view(store):
    store.append(da.demo_events(NOW))
    view = view_of(store.path)
    assert api.live(view, "off", NOW)["groups"]
    store.wipe(include_salt=False)
    view.refresh(force=True)
    assert api.live(view, "off", NOW)["groups"] == [] and api.attention(view, "off", NOW)["items"] == []


def test_a_prune_that_summarises_counted_runs_triggers_a_rebuild_with_the_same_totals(store):
    old = NOW - timedelta(days=100)
    run = da.run_id("claude-code", 50)
    store.append([da.started(run, to_ts(old)), *[da.usage(run, to_ts(old + timedelta(minutes=i)), 500 + i) for i in range(5)]])
    store.append(da.demo_events(NOW))
    view = view_of(store.path)
    view.refresh(force=True)
    result = store.prune(max_age_days=90, max_bytes=None, now=NOW)
    assert result.runs == 1
    view.refresh(force=True)
    assert view.rebuilds.get("deleted") == 1
    same(view, store.path)


def test_a_run_pruned_twice_does_not_make_the_view_rebuild_forever(store, monkeypatch):
    """Review R1: two run.summary rows for one run (pruned, more old events, pruned again). A replay from 0 must catch
    up (it used to reset on the second summary every refresh, read in a later batch than the first)."""
    monkeypatch.setattr(api, "BATCH", 10)  # the two summaries land in different batches, as in a store over 2000 events
    old = NOW - timedelta(days=100)
    run = da.run_id("claude-code", 50)
    store.append([da.started(run, to_ts(old)), *[da.usage(run, to_ts(old + timedelta(minutes=i)), 500 + i) for i in range(5)]])
    assert store.prune(max_age_days=90, max_bytes=None, now=NOW).runs == 1
    store.append(da.demo_events(NOW))
    store.append([da.usage(run, to_ts(old + timedelta(hours=2, minutes=i)), 900 + i) for i in range(5)])
    assert store.prune(max_age_days=90, max_bytes=None, now=NOW).runs == 1
    view = view_of(store.path)
    for _ in range(50):
        if not view.refresh(force=True)["partial"]:
            break
    assert view._status()["partial"] is False and view.rebuilds == {}
    same(view, store.path)


def test_a_row_that_is_not_json_is_skipped_and_counted_and_the_routes_still_answer(store):
    """Review R2: one malformed row (or a planted summary with a non-string run id) never fails every request."""
    store.append(da.demo_events(NOW)[:3])
    conn = sqlite3.connect(store.path)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(events)")]
    template = dict(zip(columns, conn.execute("SELECT * FROM events ORDER BY seq DESC LIMIT 1").fetchone()))
    for body in ("{not json", json.dumps({"type": "run.summary", "run_id": [1], "data": {}, "ts": "x",
                                         "agent": {"kind": "claude-code"}})):
        row = {**template, "seq": None, "body": body}
        for key in ("event_id", "id"):  # any unique id column the schema has
            if key in row:
                row[key] = f"planted-{random.random()}"
        names = [c for c in columns if row[c] is not None]
        conn.execute(f"INSERT INTO events ({','.join(names)}) VALUES ({','.join('?' * len(names))})",
                     [row[c] for c in names])
    conn.commit()
    conn.close()
    store.append(da.demo_events(NOW)[3:])
    view = view_of(store.path)
    view.refresh(force=True)
    assert view._state.skipped >= 2 and view._status()["partial"] is False
    for build in (api.live, api.attention, api.usage):
        build(view, "off", NOW)
    assert api.live(view, "off", NOW)["counts"]["working"] >= 1


def test_a_change_in_place_is_picked_up_by_the_timer_rebuild_without_a_gap(store):
    store.append(da.demo_events(NOW))
    mono = Mono()
    view = view_of(store.path, mono=mono, rebuild_every_s=300)
    before = api.live(view, "off", NOW)
    project = next(r for g in before["groups"] for r in g["runs"] if r["project_hash"])["project_hash"]
    conn = sqlite3.connect(store.path)  # what a fill-in or reassignment does: the row changes, its seq does not
    for seq, body in conn.execute("SELECT seq, body FROM events WHERE type = 'run.started'").fetchall():
        event = json.loads(body)
        if event["data"].get("project_label") == project:  # the stored hash (A3b)
            event["data"]["project_label"] = "l:Renamed"
            conn.execute("UPDATE events SET body = ? WHERE seq = ?", (json.dumps(event), seq))
    conn.commit()
    conn.close()
    mono.t += 10
    assert api.live(view, "off", NOW) == before  # not visible yet (a reader cannot see an in-place change)
    mono.t += 301
    view.refresh(force=True)  # the timer starts a shadow rebuild; it is caught up within this refresh and swapped in
    after = api.live(view, "off", NOW)
    assert "Renamed" in json.dumps(after) and view.rebuilds.get("timer") == 1
    same(view, store.path)


class GenReader:
    """A StoreReader with A5's `rewrite_gen()` (not merged yet): the generation is set by the test."""
    gen = 0

    def __init__(self, reader):
        self._reader = reader

    def __getattr__(self, name):
        return getattr(self._reader, name)

    def rewrite_gen(self):
        return GenReader.gen

    def close(self):
        self._reader.close()


def rename_in_place(path, project, to="Renamed"):
    """What a fill-in, a reassignment or a transcript copy does: the row changes, its seq does not."""
    conn = sqlite3.connect(path)
    for seq, body in conn.execute("SELECT seq, body FROM events WHERE type = 'run.started'").fetchall():
        event = json.loads(body)
        if event["data"].get("project_label") == project:  # the stored hash (A3b)
            event["data"]["project_label"] = "l:" + to
            conn.execute("UPDATE events SET body = ? WHERE seq = ?", (json.dumps(event), seq))
    conn.commit()
    conn.close()


def test_a_new_rewrite_generation_rebuilds_at_once_though_max_seq_did_not_move(store, monkeypatch):
    """The planner's contract with A5: the store bumps meta.rewrite_gen with every in-place rewrite; the view rebuilds
    when it changes (max(seq) alone cannot see it)."""
    monkeypatch.setattr(GenReader, "gen", 3)
    store.append(da.demo_events(NOW))
    view = view_of(store.path, opener=lambda path: GenReader(StoreReader.open(path)))
    before = api.live(view, "off", NOW)
    project = next(r for g in before["groups"] for r in g["runs"] if r["project_hash"])["project_hash"]
    max_before = view._status()["seq"]
    rename_in_place(store.path, project)
    view.refresh(force=True)
    assert "Renamed" not in json.dumps(api.live(view, "off", NOW)) and view.rebuilds == {}  # same generation: unseen
    monkeypatch.setattr(GenReader, "gen", 4)
    view.refresh(force=True)
    assert view._status() == {"present": True, "partial": False, "seq": max_before, "rewrite_gen": 4,
                              "warmup": "ready"}  # wi-m: a rewrite never makes a warm view loading again
    assert "Renamed" in json.dumps(api.live(view, "off", NOW)) and view.rebuilds == {"rewritten": 1}
    same(view, store.path)


def caught_up(view):
    while view.refresh(force=True)["partial"]:
        pass


def test_hc_app_a_rewrite_on_a_store_too_big_for_one_refresh_never_hides_the_newest_events(store):
    """HC-app (the screen lagging 20-30 s behind the collector): each new session's run.started is filled in place when
    its transcript is read, which bumps meta.rewrite_gen. The view used to reset then, so until the whole store was read
    again (several refreshes on a big store) every answer lacked the newest events, a new waiting run among them. Now the
    view keeps advancing and a shadow rebuild picks the fill up."""
    store.append(random_events(random.Random(4), 600, [da.run_id("claude-code", n) for n in range(4)]))
    view = view_of(store.path, max_events=100)  # 100 events per refresh: a big store in miniature
    caught_up(view)
    fill, ts = da.run_id("claude-code", 50), to_ts(NOW - timedelta(minutes=2))
    store.append([da.started(fill, ts)])  # stored before its project was known
    view.refresh(force=True)
    gen = store.rewrite_gen()
    store.append([da.started(fill, ts, project="Fill")])  # the transcript fills it in place
    assert store.rewrite_gen() == gen + 1
    waiting = da.run_id("claude-code", 60)
    store.append([da.started(waiting, to_ts(NOW - timedelta(minutes=1))),
                  da.status(waiting, to_ts(NOW - timedelta(seconds=30)), "waiting_approval", "permission prompt")])
    status = view.refresh(force=True)
    assert not status["partial"] and view.rebuilds == {"rewritten": 1}
    assert waiting in {item["run_id"] for item in api.attention(view, "off", NOW)["items"]}
    assert view._shadow is not None  # the rebuild is still under way...
    for _ in range(20):
        view.refresh(force=True)
    assert view._shadow is None  # ...and then swapped in: the fill shows, and the view equals a full rebuild
    assert view.state().meta[fill]["project"] == "l:Fill"
    same(view, store.path)


def test_hc_app_a_rewrite_while_the_shadow_is_building_is_rebuilt_once_more_after_the_swap(store):
    """The shadow may already have read a row the next rewrite changes: once it is swapped in, another rebuild follows,
    so the view ends up with every rewrite."""
    early, ts = da.run_id("claude-code", 70), to_ts(NOW - timedelta(days=1))
    store.append([da.started(early, ts)])  # an early row, low seq, its project not known yet
    store.append(random_events(random.Random(5), 600, [da.run_id("claude-code", n) for n in range(4)]))
    view = view_of(store.path, max_events=100)
    caught_up(view)
    late, late_ts = da.run_id("claude-code", 71), to_ts(NOW - timedelta(minutes=2))
    store.append([da.started(late, late_ts)])
    view.refresh(force=True)
    store.append([da.started(late, late_ts, project="Late")])  # first rewrite: a shadow starts
    view.refresh(force=True)
    view.refresh(force=True)
    assert view._shadow is not None and view._shadow.seq > 1  # it has read past the early row
    store.append([da.started(early, ts, project="Early")])  # second rewrite: a row the shadow already read
    for _ in range(20):
        view.refresh(force=True)
    assert view.rebuilds == {"rewritten": 2} and view._shadow is None and view.swaps == 2
    assert view.state().meta[early]["project"] == "l:Early" and view.state().meta[late]["project"] == "l:Late"
    same(view, store.path)


def test_hc_app_steady_rewrites_still_swap_a_rebuild_in_and_the_newest_events_stay_served(store):
    """A rewrite on every refresh (sessions starting one after another) must not hold the rebuild off for ever: the
    shadow is not restarted, so it is swapped in, and every new status is served at once meanwhile."""
    store.append(random_events(random.Random(6), 600, [da.run_id("claude-code", n) for n in range(4)]))
    view = view_of(store.path, max_events=100)
    caught_up(view)
    for k in range(16):
        run, ts = da.run_id("claude-code", 100 + k), to_ts(NOW - timedelta(minutes=30 - k))
        store.append([da.started(run, ts)])
        store.append([da.started(run, ts, project=f"P{k}")])  # filled in place: a new generation
        store.append([da.status(run, ts, "waiting_input")])
        assert not view.refresh(force=True)["partial"]
        assert run in {item["run_id"] for item in api.attention(view, "off", NOW)["items"]}
    # 16 rewrites, but rebuilds are counted, not rewrites: one running (or none) beyond those swapped in
    assert view.swaps >= 2 and view.rebuilds["rewritten"] - view.swaps in (0, 1) and set(view.rebuilds) == {"rewritten"}
    for _ in range(20):
        view.refresh(force=True)
    assert view._shadow is None and view.state().meta[run]["project"] == f"l:P{15}"
    same(view, store.path)


def test_hc_app_a_shadow_rebuild_reads_only_its_share_of_a_refresh(store, monkeypatch):
    """HC-app (second review): while a rebuild runs, each refresh gives the shadow only SHADOW_SHARE of its time, so the
    lock every route waits on is let go sooner. A clock that moves 10 ms per batch of 10 events: the whole budget would
    read the 600-event store in one refresh, the share reads about half."""
    monkeypatch.setattr(api, "BATCH", 10)
    store.append(random_events(random.Random(8), 600, [da.run_id("claude-code", n) for n in range(4)]))
    tick = [1000.0]

    def mono():
        tick[0] += 0.01
        return tick[0]

    view = view_of(store.path, mono=mono, rebuild_every_s=1e9)
    caught_up(view)
    fill, ts = da.run_id("claude-code", 80), to_ts(NOW - timedelta(minutes=2))
    store.append([da.started(fill, ts)])
    view.refresh(force=True)
    store.append([da.started(fill, ts, project="Fill")])
    view.refresh(force=True)  # the rewrite: a shadow starts and reads its share
    shadow = view._shadow
    assert shadow is not None and 0 < shadow.fed <= (api.SHADOW_SHARE * api.MAX_SECONDS_PER_REFRESH / 0.01 + 1) * 10
    caught_up(view)
    for _ in range(10):
        view.refresh(force=True)
    assert view._shadow is None and view.state().meta[fill]["project"] == "l:Fill"
    same(view, store.path)


def test_a_reader_without_rewrite_gen_is_generation_zero(store):
    store.append(da.demo_events(NOW))
    view = view_of(store.path)
    assert view.refresh(force=True)["rewrite_gen"] == 0 and view.rebuilds == {}


def test_an_unverified_hook_claim_never_feeds_usage_or_attention(store):
    """A5: an event whose source.claim is present and not "live" is an unverified hook claim."""
    run = da.run_id("claude-code", 77)
    events = [da.started(run, to_ts(NOW - timedelta(minutes=30)), project="Claimed"),
              da.usage(run, to_ts(NOW - timedelta(minutes=5)), 4321),
              da.status(run, to_ts(NOW - timedelta(minutes=4)), "waiting_approval", "permission prompt")]
    store.append(events)
    conn = sqlite3.connect(store.path)  # the schema learns `source.claim` in A5: mark the rows as claims directly
    for seq, body in conn.execute("SELECT seq, body FROM events WHERE type != 'run.started'").fetchall():
        event = json.loads(body)
        event["source"]["claim"] = "hook"
        conn.execute("UPDATE events SET body = ? WHERE seq = ?", (json.dumps(event), seq))
    conn.commit()
    conn.close()
    view = view_of(store.path)
    view.refresh(force=True)
    totals = api.usage(view, "off", NOW)["windows"]["today"]["kinds"]
    assert totals.get("claude-code", {"total": 0})["total"] == 0
    assert api.attention(view, "off", NOW)["items"] == []
    assert api._verified({"source": {"claim": "live"}}) and api._verified({"source": {}}) and api._verified({})
    assert not api._verified({"source": {"claim": "hook"}}) and not api._verified({"source": {"claim": None}})


def test_a_replaced_store_file_resets_the_view(tmp_path):
    path = tmp_path / "events.sqlite3"
    s = Store(path, Salt.fixed())
    s.append(da.demo_events(NOW))
    s.close()
    view = view_of(path)
    view.refresh(force=True)
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / ("events.sqlite3" + suffix)).unlink(missing_ok=True)
    view.refresh(force=True)
    assert view.rebuilds.get("store_absent") == 1 and api.live(view, "off", NOW)["store"] == "absent"
    s = Store(path, Salt.fixed())
    s.append([da.status(da.run_id("claude-code", 7), to_ts(NOW), "working")])
    s.close()
    view.refresh(force=True)
    assert len(api.live(view, "off", NOW)["groups"]) == 1


def test_each_refresh_opens_a_reader_and_closes_it(store):
    store.append(da.demo_events(NOW))
    opened = []

    def opener(path):
        reader = StoreReader.open(path)
        opened.append(reader)
        return reader

    view = view_of(store.path, opener=opener)
    for _ in range(3):
        view.refresh(force=True)
    assert len(opened) == 3
    for reader in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            reader._conn.execute("SELECT 1")  # closed


def test_refreshes_closer_than_the_minimum_share_the_work(store):
    store.append(da.demo_events(NOW))
    mono = Mono()
    view = view_of(store.path, mono=mono)
    view.refresh()
    store.append([da.status(da.run_id("claude-code", 8), to_ts(NOW), "working")])
    seq = view.state().seq
    view.refresh()
    assert view.state().seq == seq
    mono.t += api.REFRESH_MIN_S
    view.refresh()
    assert view.state().seq == seq + 1


def test_the_work_per_refresh_is_bounded_and_the_answer_says_partial(store):
    store.append(random_events(random.Random(3), 500, [da.run_id("claude-code", n) for n in range(3)]))
    view = view_of(store.path, max_events=100)
    status = view.refresh(force=True)
    assert status["partial"] and view.state().fed == 100
    assert api.live(view, "off", NOW)["partial"] in (True, False)


def test_rows_older_than_every_window_are_dropped_from_memory(store):
    run = da.run_id("claude-code", 9)
    store.append([da.usage(run, to_ts(NOW - timedelta(days=20)), 1), da.usage(run, to_ts(NOW - timedelta(hours=1)), 2)])
    view = view_of(store.path)
    view.refresh(force=True)
    assert len(view.state().usage) == 1


# --- usage windows and the pricer seam --------------------------------------------------------------------------------------
def usage_store(store):
    claude, gem = da.run_id("claude-code", 20), da.run_id("antigravity", 21)
    store.append([
        da.usage(claude, to_ts(NOW - timedelta(hours=1)), 1, tokens=(10, 20, 30, 40)),
        da.usage(claude, to_ts(NOW - timedelta(hours=6)), 2, tokens=(1, 1, 1, 1), model="claude-opus-5-5"),
        da.usage(claude, to_ts(NOW - timedelta(days=3)), 3, tokens=(100, 0, 0, 0)),
        da.usage(claude, to_ts(NOW - timedelta(days=9)), 4, tokens=(5000, 0, 0, 0)),
        da.usage(gem, to_ts(NOW - timedelta(minutes=5)), 5, kind="antigravity", model="gemini-3-pro", tokens=(7, 7, 0, 0),
                 billing="api"),
    ])


def test_usage_has_today_week_and_the_five_hour_window_per_kind_and_model(store):
    usage_store(store)
    result = api.usage(view_of(store.path), "off", NOW)
    today, week, five = (result["windows"][w] for w in ("today", "week", "five_hours"))
    assert today["kinds"]["claude-code"]["total"] == 100 + 4 and today["kinds"]["claude-code"]["requests"] == 2
    assert week["kinds"]["claude-code"]["total"] == 204  # day 9 is outside the week
    assert five["kinds"]["claude-code"]["total"] == 100 and five["kinds"]["antigravity"]["total"] == 14
    assert set(today["models"]["claude-code"]) == {"claude-sonnet-5-5", "claude-opus-5-5"}
    assert result["plan_limit"] is None  # no source reports it: omitted, never invented
    assert today["kinds"]["claude-code"]["cost"] == {"usd": None, "complete": False, "basis": "unknown", "label": api.NO_PRICE_LABEL,
                                                     "note": None, "priced_requests": 0, "requests": 2, "masked": False}


def flat(cost):
    def pricer(data, ts, *, kind):
        return api.Price(cost * (data["input"] + data["output"]), "estimated:test-1")
    return pricer


def test_a_pricer_prices_every_request_and_the_label_follows_the_agent_kind(store):
    usage_store(store)
    result = api.usage(view_of(store.path, pricer=flat(0.01)), "off", NOW)
    claude = result["windows"]["week"]["kinds"]["claude-code"]["cost"]
    assert claude["complete"] and claude["usd"] == pytest.approx(0.01 * (30 + 2 + 100))
    assert claude["basis"] == "estimated:test-1" and claude["label"] == "estimate (subscription)"
    gem = result["windows"]["today"]["kinds"]["antigravity"]["cost"]
    assert gem["label"] == "estimate (API list price)" and gem["complete"]


def test_a_partly_priced_total_is_at_least_with_complete_false(store):
    usage_store(store)

    def only_sonnet(data, ts, *, kind):
        return api.Price(1.0, "estimated:t") if data["model"] == "claude-sonnet-5-5" else api.Price(None, "unknown")

    cost = api.usage(view_of(store.path, pricer=only_sonnet), "off", NOW)["windows"]["today"]["kinds"]["claude-code"]["cost"]
    assert cost["usd"] == 1.0 and cost["complete"] is False and cost["priced_requests"] == 1 and cost["requests"] == 2


@pytest.mark.parametrize("bad", [
    lambda d, t, *, kind: 1 / 0, lambda d, t, *, kind: "1.0", lambda d, t, *, kind: api.Price(float("nan"), "estimated:x"),
    lambda d, t, *, kind: api.Price(-1.0, "estimated:x"), lambda d, t, *, kind: api.Price(1.0, "made up basis"),
    lambda d, t, *, kind: api.Price(True, "estimated:x")])
def test_a_broken_pricer_leaves_the_request_unpriced(store, bad):
    usage_store(store)
    cost = api.usage(view_of(store.path, pricer=bad), "off", NOW)["windows"]["today"]["kinds"]["claude-code"]["cost"]
    assert cost["usd"] is None and cost["priced_requests"] == 0


def test_a_broken_pricer_is_counted_and_health_shows_it(store):
    """Review S1: a pricer of the wrong call shape (here: kind positional, as the old seam was) prices nothing, and that
    is visible in health instead of silent."""
    usage_store(store)
    view = view_of(store.path, pricer=lambda d, t, k: api.Price(1.0, "estimated:x"))
    cost = api.usage(view, "off", NOW)["windows"]["today"]["kinds"]["claude-code"]["cost"]
    assert cost["usd"] is None and view.pricer_errors > 0
    assert api.health(view, None, NOW)["pricer_errors"] == view.pricer_errors
    for bad in ("1.5", True, float("nan"), -1.0, 1e12):  # not a finite, non-negative number: refused and counted
        odd = view_of(store.path, pricer=lambda d, t, *, kind, b=bad: A6Price(b, "estimated:x"))
        cost = api.usage(odd, "off", NOW)["windows"]["today"]["kinds"]["claude-code"]["cost"]
        assert cost["usd"] is None and odd.pricer_errors > 0, bad
    bad_basis = view_of(store.path, pricer=lambda d, t, *, kind: A6Price(1.0, "free text, not a basis"))
    api.usage(bad_basis, "off", NOW)
    assert bad_basis.pricer_errors > 0
    ok = view_of(store.path, pricer=lambda d, t, *, kind: api.Price(None, "unknown"))  # "no price" is not an error
    api.usage(ok, "off", NOW)
    assert ok.pricer_errors == 0 and api.health(ok, None, NOW)["pricer_errors"] == 0


@dataclasses.dataclass(frozen=True)
class A6Price:
    """A stand-in for core.agents.prices.Price: its own class with the same two fields (A6 is not merged here)."""
    cost_usd: float | None
    cost_basis: str


def a6_price_usage(data, ts, *, kind, table=None):
    """A6's exact signature: kind keyword-only, an optional table."""
    assert table is None and isinstance(ts, str) and kind in ("claude-code", "antigravity")
    return A6Price(0.5, "estimated:2026-11")


def test_a6s_exact_pricer_contract_prices_through_usage(store):
    usage_store(store)
    view = view_of(store.path, pricer=a6_price_usage)
    cost = api.usage(view, "off", NOW)["windows"]["today"]["kinds"]["claude-code"]["cost"]
    assert cost["usd"] == pytest.approx(0.5 * cost["requests"]) and cost["complete"] and view.pricer_errors == 0
    assert cost["basis"] == "estimated:2026-11"


def test_the_cost_label_follows_the_billing_setting_read_once_per_refresh(store):
    """Review S2: A6's billing setting decides the label; None keeps the per-kind default."""
    usage_store(store)
    calls = []

    def billing_for(kind):
        calls.append(kind)
        return {"claude-code": "credits", "antigravity": None}[kind]

    view = view_of(store.path, pricer=flat(0.01), billing_for=billing_for)
    first = api.usage(view, "off", NOW)["windows"]
    assert first["today"]["kinds"]["claude-code"]["cost"]["label"] == "estimate (credits)"
    assert first["today"]["kinds"]["antigravity"]["cost"]["label"] == "estimate (API list price)"  # None: the default
    assert sorted(set(calls)) == ["antigravity", "claude-code"] and len(calls) == 2  # once per kind, not per event
    for billing, label in (("subscription", "estimate (subscription)"), ("api", "estimate (API list price)"),
                           ("weird", "estimate (subscription)")):
        v = view_of(store.path, pricer=flat(0.01), billing_for=lambda k, b=billing: b)
        assert api.usage(v, "off", NOW)["windows"]["today"]["kinds"]["claude-code"]["cost"]["label"] == label
    broken = view_of(store.path, pricer=flat(0.01), billing_for=lambda k: 1 / 0)
    label = api.usage(broken, "off", NOW)["windows"]["today"]["kinds"]["claude-code"]["cost"]["label"]
    assert label == "estimate (subscription)"


def test_a_changed_billing_setting_shows_after_the_next_refresh_not_before(store):
    """Review S2: the setting is cached per refresh (it may be read from a file), and read again after each refresh."""
    usage_store(store)
    setting = {"claude-code": "credits"}
    calls = []

    def billing_for(kind):
        calls.append(kind)
        return setting.get(kind)

    view = view_of(store.path, pricer=flat(0.01), billing_for=billing_for)
    label = lambda: view.cost_label("claude-code")  # noqa: E731
    view.refresh(force=True)
    assert label() == "estimate (credits)"
    setting["claude-code"] = "api"
    assert label() == "estimate (credits)" and calls.count("claude-code") == 1  # cached until the next refresh
    view.refresh(force=True)
    assert label() == "estimate (API list price)" and calls.count("claude-code") == 2


def test_amounts_are_masked_at_full_but_the_counts_stay(store):
    usage_store(store)
    view = view_of(store.path, pricer=flat(0.01))
    off = api.usage(view, "off", NOW)["windows"]["today"]["kinds"]["claude-code"]
    full = api.usage(view, "full", NOW)["windows"]["today"]["kinds"]["claude-code"]
    assert full["cost"]["usd"] is None and full["cost"]["masked"] and full["total"] == off["total"]
    assert api.usage(view, "semi", NOW)["windows"]["today"]["kinds"]["claude-code"]["cost"]["usd"] == off["cost"]["usd"]


def test_pruned_history_counts_in_the_day_totals_but_is_never_priced(store):
    run = da.run_id("claude-code", 30)
    store.append([da.usage(run, to_ts(NOW - timedelta(hours=2)), 1, tokens=(10, 0, 0, 0))])
    summary = schema.build_event("run.summary", agent_kind="claude-code", native_key=f"{run}:0", ts=to_ts(NOW),
                                 observed_ts=to_ts(NOW), run_id=run, source_kind="store.prune", adapter_version="1.0.0",
                                 data={"first_ts": to_ts(NOW), "events": 3, "input": 90, "output": 0, "cache_read": 0,
                                       "cache_write": 0, "replaces_through_seq": 0, "tool_calls": 0, "errors": 0,
                                       "outcome": "unknown", "days": [[to_ts(NOW)[:10], 90, 0, 0, 0]]}, auth="internal")
    store.append([summary])
    cost = api.usage(view_of(store.path, pricer=flat(1.0)), "off", NOW)["windows"]["today"]["kinds"]["claude-code"]
    assert cost["total"] == 100 and cost["cost"]["complete"] is False and cost["cost"]["usd"] == 10.0


def test_the_price_dataclass_has_exactly_the_seam_fields():
    import dataclasses
    assert [f.name for f in dataclasses.fields(api.Price)] == ["cost_usd", "cost_basis"]


# --- a large synthetic store (the numbers go in the report) -----------------------------------------------------------------
@pytest.mark.timing_budget  # 5.3 E4 fix 1: load-sensitive; mutation_check leaves it out
@pytest.mark.timeout(120)  # building the store takes ~30 s under the mutation tool's coverage tracing
@pytest.mark.machine_dependent("a speed or load bound set for this PC; the spare PC is slower or busier")
def test_a_100k_event_store_is_read_within_the_bounds(tmp_path, capsys):
    path = tmp_path / "big.sqlite3"
    store = Store(path, Salt.fixed(), checkpoint_every=0)
    rng = random.Random(11)
    runs = [da.run_id("claude-code", n) for n in range(400)]
    total = 0
    while total < 100_000:
        batch = random_events(rng, 5000, runs, total)
        store.append(batch)
        total += len(batch)
    store.close()
    view = view_of(path)
    refreshes, start = 0, time.perf_counter()
    longest = 0.0
    while True:
        t0 = time.perf_counter()
        status = view.refresh(force=True)
        longest = max(longest, time.perf_counter() - t0)
        refreshes += 1
        if not status["partial"]:
            break
    catch_up = time.perf_counter() - start
    t0 = time.perf_counter()
    for build in (api.live, api.attention, api.usage):
        build(view, "off", NOW)
    steady = time.perf_counter() - t0
    with capsys.disabled():
        print(f"\n[a3 100k] events={total} refreshes={refreshes} catch_up={catch_up:.2f}s longest_refresh={longest:.2f}s "
              f"three_routes_after={steady * 1000:.0f}ms")
    assert longest < api.MAX_SECONDS_PER_REFRESH + 1.0
    assert steady < 2.0


def test_hc_flake_a_demo_reset_between_two_reads_of_a_refresh_and_the_rebuild_it_starts_never_hide_a_new_alert(tmp_path):
    """HC-flake (agents-alerts, "a run that starts waiting is one toast"): the hypothesis that a shadow rebuild loses or
    delays the new alert, checked on the demo's own flow. The e2e's reset is a wipe (rewrite_gen + 1) and a refill, two
    transactions; a refresh that reads the generation before the wipe and the counts after it resets the view but keeps
    the old generation, so the next refresh sees a "rewrite" and starts a shadow rebuild. Through that rebuild and its
    swap, every answer that lists the raised run as waiting also carries its alert, under one id (the toast scheduler
    remembers ids: a new id would be a second toast, a missing one would drop the alert from the group that waits)."""
    path = da.populate_demo_store(tmp_path / "demo.sqlite3")
    collector = da.DemoCollector(path)
    armed = [False]

    class Racing:
        """A reader whose generation read lets the e2e's reset (wipe + refill) commit before the rest of the refresh."""

        def __init__(self, reader):
            self._reader = reader

        def rewrite_gen(self):
            gen = self._reader.rewrite_gen()
            if armed[0]:
                armed[0] = False
                collector.demo_reset()
            return gen

        def __getattr__(self, name):
            return getattr(self._reader, name)

    def opener(p):
        reader = StoreReader.open(p)
        return None if reader is None else Racing(reader)

    now = lambda: datetime.now(timezone.utc)  # noqa: E731 (the demo store is written relative to the real clock)
    # a still monotonic clock: only max_events (40 a refresh) bounds each refresh, so the rebuild spans the same number of
    # refreshes on a loaded machine as on an idle one
    view = api.AgentsView(path, clock=now, local_tz=timezone.utc, opener=opener, max_events=40, mono=Mono())
    caught_up(view)
    collector.demo_raise(1)
    caught_up(view)
    armed[0] = True
    caught_up(view)  # the refresh that raced the reset
    assert view.rebuilds.get("deleted") == 1
    assert collector.demo_raise(1) == 1
    late = da.run_id("claude-code", da.LATE_BASE + collector.raised)
    ids, saw_shadow = set(), False
    for _ in range(30):
        if view.swaps and view._shadow is None:
            break
        view.refresh(force=True)
        saw_shadow = saw_shadow or view._shadow is not None
        answer = api.attention(view, "off", now())
        waiting = {item["run_id"] for item in answer["items"]}
        alerts = {a["run_id"]: a["alert_id"] for a in answer["alerts"]}
        assert waiting <= set(alerts)  # an item on the badge always has its alert in the same answer
        assert late in waiting  # in every answer, during the rebuild and after the swap
        ids.add(alerts[late])
    assert saw_shadow and view.rebuilds.get("rewritten") == 1 and view.swaps >= 1  # the race really started a rebuild
    assert view._shadow is None and len(ids) == 1  # served throughout, under one id, before and after the swap
