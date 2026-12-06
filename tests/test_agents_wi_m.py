"""wi-m: no jumping rows and no false "Needs you" while the Agents view catches up after a restart
(docs/briefs/wi-m-agents-warmup.md).

The cause: AgentsView reads the store incrementally (at most `max_events` events, or `max_seconds`, per refresh) and served
its half-read state after every refresh of its first catch-up from seq 0. A run whose waiting_approval had been read, but
not the event that resolved it, showed as Needs you (and raised an open alert, so a toast) until the catch-up reached the
resolution; the rows and the order changed on every poll until then. A shadow rebuild (rewrite_gen, the timer) was already
swapped in only once complete; the main view's own first catch-up had no such guard.

The fix: `warmup` on the live, attention and usage answers ("loading" until the first catch-up reaches the store's head:
no rows, no counts, no alerts; "late" after WARM_MAX_S still behind: the rows, no alerts; "ready" after). A reset (a wipe,
a prune, the store replaced) replays from seq 0, so it is loading again; later incremental reads, a timer rebuild and a
rewrite rebuild never are (they keep serving the caught-up state, as before).

The collector side was checked and is not affected: its tracker is rebuilt whole (`rebuild()` feeds every event before the
new tracker is assigned) on the writer thread before the first snapshot, and /ingest/status answers `partial` with
`agents: null` until that snapshot. Tests below pin both.

Synthetic stores only (tools/demo_agents.py builders in tmp_path); never the real store, folders, tokens or the app secret.
tests/conftest.py runs shadow steps inline and drops the background catch-up loop, so each refresh reads one bounded slice.
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from core.agents import api, collector as collector_mod, status_route as sr
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

pytestmark = pytest.mark.timeout(120)

NOW = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
CC = "claude-code"
RESOLVED = da.run_id(CC, 901)  # asked for approval, then went on working (resolved far past max_events)
OPEN = da.run_id(CC, 902)  # still waiting for approval at the store's head
BUSY = da.run_id(CC, 903)  # the filler: a working run with many usage events
FILLER = 300
MAX_EVENTS = 40
NEEDS_KINDS = ("approval", "input", "failed")  # (BUSY goes quiet long enough to be "stuck": not a needs-you kind)


def at(**delta) -> str:
    return to_ts(NOW - timedelta(**delta))


def store_events(filler: int = FILLER) -> list[dict]:
    """The resolved approval's start and wait first, then `filler` events, then its resolution and an approval that stays
    open: the resolution is far past MAX_EVENTS, so a half-read view has the wait and not the answer."""
    events = [da.started(RESOLVED, at(minutes=40), project="Atlas"),
              da.status(RESOLVED, at(minutes=39), "waiting_approval", "permission prompt"),
              da.started(BUSY, at(minutes=38), project="Borealis"),
              da.status(BUSY, at(minutes=38), "working")]
    events += [da.usage(BUSY, at(minutes=37, seconds=-(i % 60)), i) for i in range(filler)]
    events += [da.status(RESOLVED, at(minutes=2), "working"),
               da.started(OPEN, at(minutes=3), project="Cosmos"),
               da.status(OPEN, at(minutes=1), "waiting_approval", "permission prompt")]
    return events


class Mono:
    """A monotonic clock the test moves: nothing passes a refresh's deadline unless the test says so, so the slices are
    bounded by max_events only (deterministic), and REFRESH_MIN_S is passed by moving it a second per refresh."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def make_view(tmp_path, events, *, mono=None, **kw):
    path = tmp_path / "events.sqlite3"
    with Store(path, Salt.fixed()) as store:
        store.append(events)
    kw.setdefault("max_events", MAX_EVENTS)
    view = api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc, load_agents_settings=da.demo_settings,
                          mono=mono or Mono(), **kw)
    return view, path


def answer_set(view, level="off"):
    view.mono.t += 1.0  # past REFRESH_MIN_S: the first route of the set reads one slice, the others share it
    return api.live(view, level), api.attention(view, level), api.usage(view, level)


def rows_of(live: dict) -> list[dict]:
    def walk(nodes):
        for n in nodes:
            yield n
            yield from walk(n["children"])
    return [n for g in live["groups"] for n in walk(g["runs"])] + list(live["older"])


def catch_up_answers(view, limit=100):
    """Every answer set until the view says it is caught up (the last set is the first caught-up one)."""
    out = []
    for _ in range(limit):
        live, attention, usage = answer_set(view)
        out.append((live, attention, usage))
        if not live["partial"] and not attention["partial"]:
            return out
    raise AssertionError("never caught up")


def needs_you_runs(attention: dict) -> set[str]:
    return {i["run_id"] for i in attention["items"]} | {a["run_id"] for a in attention["alerts"] if a["kind"] in NEEDS_KINDS}


# --- the reproduction ------------------------------------------------------------------------------------------------------
def test_a_resolved_approval_far_past_max_events_is_never_needs_you_during_the_catch_up(tmp_path):
    """The user's report: rows briefly showed Needs you after a restart. Failed before the fix: the half-read view served
    RESOLVED as waiting for approval (an attention item, an open alert, a waiting pill) for several refreshes."""
    view, _ = make_view(tmp_path, store_events())
    sets = catch_up_answers(view)
    assert len(sets) >= 4  # the catch-up really took several refreshes (FILLER / MAX_EVENTS)
    *during, final = sets
    for live, attention, _usage in during:
        assert RESOLVED not in needs_you_runs(attention)
        assert all(not (r["run_id"] == RESOLVED and r["pill"] == "waiting") for r in rows_of(live))
    live, attention, _usage = final
    assert needs_you_runs(attention) == {OPEN}  # once caught up: the wait that is still open, and only it
    assert {r["run_id"]: r["pill"] for r in rows_of(live)}[RESOLVED] == "working"


def test_nothing_half_read_is_served_while_loading_no_rows_no_counts_no_alerts(tmp_path):
    """Failed before the fix: every partial answer carried the half-read rows, so the order and the counts changed on
    every poll ("jumping rows")."""
    view, _ = make_view(tmp_path, store_events())
    *during, final = catch_up_answers(view)
    for live, attention, usage in during:
        assert live["warmup"] == attention["warmup"] == usage["warmup"] == "loading"
        assert live["partial"] is attention["partial"] is usage["partial"] is True
        assert live["groups"] == [] and live["older"] == [] and live["hidden"] == [] and live["hidden_total"] == 0
        assert live["counts"] == {"working": 0, "waiting": 0, "idle": 0, "older_idle": 0}
        assert live["tree"] == api.live(api.AgentsView(None), "off")["tree"]  # the empty tree's own shape
        assert attention["count"] == 0 and attention["items"] == attention["alerts"] == []
        assert attention["your_turn"] == attention["stuck"] == [] and attention["cards_waiting"] == 0
        assert all(w["kinds"] == {} and w["models"] == {} for w in usage["windows"].values())
    assert {a["warmup"] for a in final} == {"ready"}
    assert rows_of(final[0]) and final[2]["windows"]["today"]["kinds"]


def test_the_caught_up_answers_are_exactly_a_fresh_full_read(tmp_path):
    """The first ready answer is what a view that read everything at once serves (nothing lost by the guard)."""
    view, path = make_view(tmp_path, store_events())
    final = catch_up_answers(view)[-1]
    whole = api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc, load_agents_settings=da.demo_settings,
                           mono=view.mono)
    view.mono.t += 1.0
    assert (api.live(whole, "off"), api.attention(whole, "off"), api.usage(whole, "off")) == final


@pytest.mark.parametrize("level", api.PRIVACY_LEVELS)
def test_the_flag_is_the_same_at_every_privacy_level(tmp_path, level):
    view, _ = make_view(tmp_path, store_events())
    view.mono.t += 1.0
    assert {api.live(view, level)["warmup"], api.attention(view, level)["warmup"],
            api.usage(view, level)["warmup"]} == {"loading"}


# --- the flag's life ---------------------------------------------------------------------------------------------------------
def test_ready_is_reached_at_the_head_and_never_loading_again_for_later_reads_or_rebuilds(tmp_path):
    mono = Mono()
    view, path = make_view(tmp_path, store_events(), mono=mono, rebuild_every_s=50.0)
    flags = [s[0]["warmup"] for s in catch_up_answers(view)]
    assert flags[-1] == "ready" and set(flags[:-1]) == {"loading"}
    # later incremental reads, more than one slice: partial again, never loading (the caught-up rows are still served)
    with Store(path, Salt.fixed()) as store:
        store.append([da.usage(BUSY, at(minutes=1, seconds=-(i % 50)), 10_000 + i) for i in range(3 * MAX_EVENTS)])
    live, attention, usage = answer_set(view)
    assert live["partial"] is True and {live["warmup"], attention["warmup"], usage["warmup"]} == {"ready"}
    assert rows_of(live) and needs_you_runs(attention) == {OPEN}
    catch_up_answers(view)
    # the timer rebuild (a shadow from seq 0, swapped in once caught up): the main view stays ready throughout
    mono.t += 100.0
    seen = set()
    for _ in range(30):
        live, attention, usage = answer_set(view)
        seen |= {live["warmup"], attention["warmup"], usage["warmup"]}
        assert rows_of(live) and needs_you_runs(attention) == {OPEN}
    assert view.rebuilds.get("timer", 0) >= 1 and view.swaps >= 1
    # a rewrite rebuild (the store's rewrite_gen moved)
    gen = [5]
    view._rewrite_gen_of = lambda reader: gen[0]
    answer_set(view)
    gen[0] = 6
    swaps = view.swaps
    for _ in range(30):
        live, attention, usage = answer_set(view)
        seen |= {live["warmup"], attention["warmup"], usage["warmup"]}
        assert rows_of(live) and needs_you_runs(attention) == {OPEN}
    assert view.rebuilds.get("rewritten", 0) >= 1 and view.swaps > swaps
    assert seen == {"ready"}


def test_the_flag_is_not_cleared_before_the_head_is_reached(tmp_path):
    """One event short of the head is still loading (a flag cleared one slice early serves the half-read state)."""
    events = store_events(filler=MAX_EVENTS * 3 - 4)  # exactly 4 slices of MAX_EVENTS (3 * 40 - 4 + 4 + 3 = 123 events)
    view, _ = make_view(tmp_path, events)
    flags = []
    for _ in range(10):
        live, *_rest = answer_set(view)
        flags.append((view.state().seq, live["warmup"]))
        if live["warmup"] == "ready":
            break
    head = len(events)
    assert [f for s, f in flags if s < head] == ["loading"] * len([s for s, _ in flags if s < head])
    assert flags[-1] == (head, "ready")


def test_a_reset_replays_from_zero_and_is_loading_again(tmp_path):
    """A wipe, a prune or a replaced store resets the view to seq 0: its replay is as half-read as a cold start."""
    view, path = make_view(tmp_path, store_events())
    catch_up_answers(view)
    view.reset("deleted")
    live, attention, _usage = answer_set(view)
    assert live["warmup"] == attention["warmup"] == "loading" and rows_of(live) == [] and attention["alerts"] == []
    assert catch_up_answers(view)[-1][0]["warmup"] == "ready"


def test_a_store_replaced_is_loading_until_the_new_one_is_read(tmp_path):
    view, path = make_view(tmp_path, store_events(filler=10))
    catch_up_answers(view)
    for suffix in ("", "-wal", "-shm"):
        p = path.with_name(path.name + suffix)
        if p.exists():
            p.unlink()
    with Store(path, Salt.fixed()) as store:  # a new store id
        store.append(store_events())
    live, *_rest = answer_set(view)
    assert view.rebuilds.get("store_replaced") == 1 and live["warmup"] == "loading" and rows_of(live) == []


def test_an_absent_store_is_ready_and_a_store_that_appears_later_is_loading_first(tmp_path):
    path = tmp_path / "events.sqlite3"
    view = api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc, mono=Mono(), max_events=MAX_EVENTS)
    live, attention, usage = answer_set(view)
    assert live["store"] == "absent" and {live["warmup"], attention["warmup"], usage["warmup"]} == {"ready"}
    with Store(path, Salt.fixed()) as store:
        store.append(store_events())
    assert answer_set(view)[0]["warmup"] == "loading"
    assert catch_up_answers(view)[-1][0]["warmup"] == "ready"


def test_a_store_with_nothing_to_read_is_ready_at_once(tmp_path):
    view, _ = make_view(tmp_path, [])
    assert {a["warmup"] for a in answer_set(view)} == {"ready"}


def test_pricing_left_after_the_read_keeps_it_loading(tmp_path, monkeypatch):
    """The head is read but the usage is not priced yet (Antigravity re-pricing is bounded too): still loading, so the
    first ready answer never shows costs as unknown (HC-app's rule for a shadow swap, here for the first catch-up)."""
    view, _ = make_view(tmp_path, store_events(filler=5), max_events=10_000)
    calls = []
    monkeypatch.setattr(view, "_reprice", lambda state, deadline=float("inf"): (calls.append(1), len(calls) > 1)[1])
    assert answer_set(view)[0]["warmup"] == "loading"
    assert view.state().seq == len(store_events(filler=5))
    assert answer_set(view)[0]["warmup"] == "ready"


# --- the time cap ---------------------------------------------------------------------------------------------------------------
def test_after_the_time_cap_the_rows_are_served_with_the_late_note_and_still_no_alerts(tmp_path):
    mono = Mono()
    view, _ = make_view(tmp_path, store_events(), mono=mono)
    first = answer_set(view)
    assert first[0]["warmup"] == "loading"
    mono.t += api.WARM_MAX_S - 2.0  # (answer_set adds 1 s) just under the cap since the first read: still loading
    assert answer_set(view)[0]["warmup"] == "loading"
    mono.t += 1.0  # past the cap, still behind
    live, attention, usage = answer_set(view)
    assert live["partial"] is True
    assert {live["warmup"], attention["warmup"], usage["warmup"]} == {"late"}
    assert rows_of(live)  # the rows are shown (the page never stays on Loading for ever)
    assert attention["alerts"] == []  # but no alert from a half-read view
    sets = catch_up_answers(view)
    assert {s[0]["warmup"] for s in sets[:-1]} <= {"late"} and sets[-1][0]["warmup"] == "ready"
    assert {a["run_id"] for a in sets[-1][1]["alerts"] if a["kind"] in NEEDS_KINDS} == {OPEN}


def test_the_cap_counts_from_the_first_read_not_from_when_the_view_was_made(tmp_path):
    """server.py makes the view at start; the app may ask much later. A cap counted from then would skip Loading."""
    mono = Mono()
    view, _ = make_view(tmp_path, store_events(), mono=mono)
    mono.t += 10 * api.WARM_MAX_S
    assert answer_set(view)[0]["warmup"] == "loading"


def test_a_reset_restarts_the_cap(tmp_path):
    mono = Mono()
    view, _ = make_view(tmp_path, store_events(), mono=mono)
    answer_set(view)
    mono.t += api.WARM_MAX_S + 5
    assert answer_set(view)[0]["warmup"] == "late"
    view.reset("deleted")
    assert answer_set(view)[0]["warmup"] == "loading"


def test_the_cap_is_a_sane_number():
    assert 5.0 <= api.WARM_MAX_S <= 120.0
    assert api.WARMUP_STATES == ("loading", "late", "ready")


# --- alerts -------------------------------------------------------------------------------------------------------------------
def test_no_alert_during_the_catch_up_for_a_transient_or_resolved_wait_and_one_for_the_open_one_after(tmp_path):
    """Failed before the fix: the resolved approval's alert was served (an id the toasts had never seen, so a toast)."""
    view, _ = make_view(tmp_path, store_events())
    *during, final = catch_up_answers(view)
    assert all(attention["alerts"] == [] for _live, attention, _usage in during)
    alerts = [a for a in final[1]["alerts"] if a["kind"] in NEEDS_KINDS]
    assert [(a["run_id"], a["kind"]) for a in alerts] == [(OPEN, "approval")]


def test_a_wait_that_opens_after_the_catch_up_alerts_as_before(tmp_path):
    view, path = make_view(tmp_path, store_events(filler=10))
    catch_up_answers(view)
    later = da.run_id(CC, 904)
    with Store(path, Salt.fixed()) as store:
        store.append([da.started(later, at(seconds=30)), da.status(later, at(seconds=20), "waiting_input")])
    _live, attention, _usage = answer_set(view)
    assert {(a["run_id"], a["kind"]) for a in attention["alerts"] if a["kind"] in NEEDS_KINDS} == {(OPEN, "approval"),
                                                                                              (later, "input")}


# --- the bounds (S4-perf): the flag is decided under the lock in O(1), never by a read --------------------------------------
def test_the_status_carries_the_flag_and_reading_it_reads_nothing(tmp_path):
    view, _ = make_view(tmp_path, store_events())
    opened = []
    real = view.opener
    view.opener = lambda p: opened.append(p) or real(p)
    view.mono.t += 1.0
    status = view.refresh()
    assert status["warmup"] == "loading" and len(opened) == 1
    assert view.warmup() == "loading" and len(opened) == 1  # no store read for the flag itself


# --- the collector side: checked, not affected --------------------------------------------------------------------------------
def test_the_collector_tracker_is_never_half_fed_and_status_is_partial_with_no_list_until_its_first_snapshot(tmp_path):
    """The collector's tracker is rebuilt whole before it is assigned, and /ingest/status's counts come only from a
    snapshot made after that. So before the first snapshot the answer is partial with `agents: null` ("not listed"), and
    a rebuild never serves a half-fed tracker."""
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        store.append(store_events())
        c = collector_mod.Collector(store, {}, settings=da.demo_settings())
        service = sr.StatusService(store_path=store.path, launcher=lambda: None,
                                   counts=lambda: getattr(c, "status_counts", None), wall=lambda: NOW.timestamp())
        before = service.answer([], listing=True)
        assert before["partial"] is True and before["agents"] is None
        assert before["counts"]["needs_you"]["total"] == 0
        # during the rebuild's read, the old (empty) tracker is what the writer holds, never a half-fed one
        seen = []
        real = store.iter_events

        def watched():
            for n, event in enumerate(real()):
                if n == FILLER // 2:
                    seen.append(len(c.tracker._runs))
                yield event
        store.iter_events = watched
        c.rebuild()
        assert seen == [0]
        c._refresh_snapshot()
        after = service.answer([], listing=True)
        assert after["partial"] is False and isinstance(after["agents"], list)
        assert after["counts"]["needs_you"]["approval"] == 1  # OPEN only: RESOLVED's wait was answered
        assert [a["reason"] for a in after["agents"] if a["status"] == "needs_you"] == ["approval"]
    finally:
        store.close()


def test_the_collector_status_answer_without_list_is_unchanged_once_warm(tmp_path):
    """The warm answer's keys are exactly C3's (nothing added by wi-m)."""
    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    try:
        store.append(store_events(filler=10))
        c = collector_mod.Collector(store, {}, settings=da.demo_settings())
        c.rebuild()
        c._refresh_snapshot()
        service = sr.StatusService(store_path=store.path, launcher=lambda: None, counts=lambda: c.status_counts,
                                   wall=lambda: NOW.timestamp())
        plain = service.answer([])
        assert list(plain) == ["ok", "store", "partial", "launcher", "counts", "requests"]
        assert json.dumps(plain, sort_keys=True) == json.dumps(service.answer([]), sort_keys=True)
        assert "warmup" not in json.dumps(service.answer([], listing=True))
    finally:
        store.close()


# --- the wiring (server.py): the routes carry the flag, and the notices follow it -------------------------------------------
from test_agents_api import agents_app, run_stream, signed, store_path, ticket  # noqa: E402,F401  (fixtures and helpers)
from fastapi.testclient import TestClient  # noqa: E402


def test_the_three_routes_carry_the_flag(store_path):
    with TestClient(agents_app(store_path)) as c:
        for route in ("live", "attention", "usage"):
            response = signed(c, "GET", f"/api/agents/{route}?privacy=off")
            assert response.status_code == 200 and response.verified
            assert response.json()["warmup"] == "ready"  # the demo store is read whole by the first refresh


def test_the_flag_turning_sends_a_change_notice_though_seq_did_not_move(store_path):
    """The first catch-up's last step may be pricing only (seq unmoved), and the cap's "late" comes with the clock: the
    page must not wait for its 15 s poll to leave Loading, so the notices compare the flag too."""
    with TestClient(agents_app(store_path)) as c:
        t = ticket(c)
        view = c.app.state.agents_view
        state = ["loading"]
        view.warmup = lambda: state[0]
        response = run_stream(c, "/api/agents/stream?ticket=" + t, during=lambda: state.__setitem__(0, "ready"),
                              close_after=2.0)
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert events[:2] == [{"version": 1}, {"version": 2}]  # the open, then the flag

def test_r1_an_answer_that_says_loading_never_carries_rows_even_if_the_cap_passes_mid_answer(tmp_path):
    """Review R1: the answer reads `warmup` once, under the lock, and serves the state that matches it. A second read
    (the cap passing between the two) served the half-read rows in an answer that said loading."""
    view, _ = make_view(tmp_path, store_events())
    answer_set(view)  # one slice read: behind
    for build in (api.live, api.attention, api.usage):
        reads = iter(["loading", "loading"] + ["late"] * 5)  # the refresh's status, the answer's read, then past the cap
        view.warmup = lambda: next(reads)
        view.mono.t += 1.0
        out = build(view, "off")
        assert out["warmup"] == "loading"
        if build is api.live:
            assert rows_of(out) == []
        elif build is api.attention:
            assert out["items"] == [] and out["count"] == 0
        else:
            assert all(w["kinds"] == {} for w in out["windows"].values())

# --- second review fix round -------------------------------------------------------------------------------------------------
def test_rm1_late_serves_the_board_rows_but_nothing_that_needs_the_user(tmp_path, monkeypatch):
    """Second review R-M-1: past the cap the half-read view still holds RESOLVED's wait (its answer is far ahead). Before
    the fix, "late" served it as a Needs you item and in the badge's count: the very bug, 30 s later."""
    monkeypatch.setattr(api, "cards_waiting", lambda state: 2)  # (C5b's promotion cards, from the same half-read state)
    mono = Mono()
    view, _ = make_view(tmp_path, store_events(), mono=mono)
    answer_set(view)
    mono.t += api.WARM_MAX_S + 5
    live, attention, _usage = answer_set(view)
    assert live["warmup"] == attention["warmup"] == "late" and attention["partial"] is True
    assert {r["run_id"]: r["pill"] for r in rows_of(live)}[RESOLVED] == "waiting"  # the half-read wait is there
    assert attention["items"] == attention["your_turn"] == attention["stuck"] == attention["alerts"] == []
    assert attention["count"] == 0 and attention["cards_waiting"] == 0  # 0: the badge and header show no number
    sets = catch_up_answers(view)
    assert all(s[1]["items"] == [] and s[1]["count"] == 0 for s in sets[:-1])
    final = sets[-1][1]
    assert final["warmup"] == "ready" and {i["run_id"] for i in final["items"]} == {OPEN}
    assert final["cards_waiting"] == 2 and final["count"] >= 3


def test_rm5_a_store_whose_reads_keep_failing_still_starts_the_cap(tmp_path, monkeypatch):
    """Second review R-M-5: the cap starts before the read, so a read that raises every time still ends in "late" (rows
    or not), never "loading" for ever."""
    mono = Mono()
    view, _ = make_view(tmp_path, store_events(), mono=mono)

    def broken(reader, slice_s):
        raise RuntimeError("the read failed")

    monkeypatch.setattr(view, "_read", broken)
    for _ in range(3):
        mono.t += api.WARM_MAX_S / 2
        with pytest.raises(RuntimeError):
            view.refresh()
    assert view.warmup() == "late"
