"""Stage 5.2 small step: the collector's Your turn agrees with the page (docs/briefs/s5-2-turn-facts-parity.md).

Found live: after Seen on a finished session, the collector's status route still counted it as Your turn while a fresh
page fold on the same store did not; the collector's turn end was later than the page's. The confirmed cause: one API
response is split over several transcript records, and each with a stop reason gives a turn.ended with the SAME event id
(the adapter keys it on message.id) and its own record time, in ONE batch. The store keeps the first copy; the collector
fed every copy to its tracker and its turn facts, so they kept the LAST copy's time. Second, a row the store rewrote in
place (a reassignment, a fill) never reached turn facts that were already caught up.

Pinned here, with a real Collector and a real AgentsView on one temp store (fixtures only): the reproduction, a seeded
parity property over random event sequences, rewrites picked up within one refresh under the existing budgets, and no
re-read on A5's "replaced" (it does not bump the rewrite generation)."""

import dataclasses
import random
from datetime import timezone

import pytest
import wi_n_fixtures as fx

from core.agents import api, collector, hook_ingest, schema
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.salt import Salt
from core.agents.store import Store
from tools import demo_agents as da

A, B, C = fx.cc(40), fx.cc(41), fx.cc(42)
RUNS = (A, B, C)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def settings(seen=()):
    return dataclasses.replace(fx.settings(), hidden_runs=(), seen=tuple(seen), side_sessions=False)


def ev(etype, run, ts, key, data, *, source="claude.transcript", auth="file-watch", attribution="record", claim=None):
    """An event as an adapter (or, with the hook's source and auth, the hook ingest) writes it."""
    event = schema.build_event(etype, agent_kind="claude-code", native_key=key, ts=ts, observed_ts=ts, run_id=run,
                               data=data, source_kind=source, adapter_version="1.0.0", attribution=attribution, auth=auth)
    if claim is not None:
        event["source"]["claim"] = claim
        schema.validate_event(event)
    return event


def turn_end(run, ts, key):
    return ev("turn.ended", run, ts, key, {"stop_reason": "end_turn"})


def usage(run, ts, key):
    return ev("usage", run, ts, key, {"model": "claude-sonnet-5-5", "input": 1, "output": 1, "cache_read": 0,
                                      "cache_write": 0, "cost_basis": "unknown", "billing": "subscription"})


def tool(run, ts, key, ended=False, ok=True, **hook):
    data = {"tool_use_id": key, "ok": ok} if ended else {"tool_use_id": key, "tool": "Bash"}
    return ev("tool.ended" if ended else "tool.started", run, ts, key, data, **hook)


def hook_copy(event, run=None, tool_name="Read"):
    """The hook ingest's live copy of a tool event (the same event id: A5 replaces it with the file's copy), with the
    hook's own, poorer data: another tool name on a start; on a failed end, "failed" where the file may say "denied"."""
    data = dict(event["data"])
    if event["type"] == "tool.started":
        data["tool"] = tool_name
    elif data.get("ok") is False:
        data["error_kind"] = "failed"
    return ev(event["type"], run or event["run_id"], event["ts"], data["tool_use_id"], data,
              source=hook_ingest.SOURCE_KIND, auth=hook_ingest.AUTH, attribution="path", claim="live")


def store_batch(made, events):
    made._store_batch(hook_ingest._Batch(list(events)))


def view(store, marks=()):
    return api.AgentsView(store.path, clock=lambda: fx.NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: settings(marks),
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)


def page_turns(store, marks=()) -> dict:
    """A FRESH page fold's Your turn: run id -> the turn end it lists (the end the page sends with Seen)."""
    return {t["run_id"]: t["ended_at"] for t in api.attention(view(store, marks), "full", fx.NOW)["your_turn"]}


def page_ends(store) -> dict:
    """A fresh page fold's turn end per run (the page's own tracker: turn state on, unverified claims left out)."""
    tracker = pj.StatusTracker()
    for event in store.iter_events():
        if api._verified(event) or pj.is_loop_claim(event):
            tracker.feed([event])
    return {r: row.turn.turn_end for r, row in tracker.snapshot(fx.NOW, relevant_only=True).items()}


def refresh(made):
    """One status refresh as the writer runs it (collector_counts' own judgement): (the counts, run id -> Your turn
    end, run id -> the turn end of every run with turn facts)."""
    rows = made.tracker.snapshot(fx.NOW, relevant_only=True)
    states = made.tracker._runs
    counts = sr.collector_counts(made, rows, fx.NOW)  # (the refresh: its one with_turns)
    facts = made.status_facts.turns
    turned = {r: dataclasses.replace(row, turn=pj.turn_facts(facts[r].b4, row.transitions)
                                     if r in facts and facts[r].done else None) for r, row in rows.items()}
    board = sr.judge(turned, made.settings.hidden_runs, made.tracker._meaningful_activity(), fx.NOW,
                     client=lambda r: r in states and states[r].client_script,
                     kinds={r: states[r].kind for r in rows if r in states and states[r].kind is not None},
                     seen=made.settings.seen_map(), side_sessions=made.settings.side_sessions is True,
                     cards=sr.facts_of(made).cards)
    ends = {r: row.turn.turn_end for r, row in turned.items() if row.turn is not None}
    return counts, {t.run_id: t.ended_at for t in board.turns}, ends


def finished(run, *, split=True):
    """A session that worked, then ended its turn; the turn's API response is split over three records, each with the
    stop reason (one message.id: one event id, three record times, one batch). The registry then sees it idle."""
    head = [da.started(run, fx.at(3600), project=fx.ATLAS), da.status(run, fx.at(900), "working"),
            da.prompted(run, fx.at(880)), usage(run, fx.at(150), f"msg-{run}-u")]
    ends = [turn_end(run, fx.at(120), f"msg-{run}-end")]
    if split:
        ends += [turn_end(run, fx.at(110), f"msg-{run}-end"), turn_end(run, fx.at(100), f"msg-{run}-end")]
    return head, ends, [da.status(run, fx.at(90), "idle")]


# --- the reproduction --------------------------------------------------------------------------------------------------------
def test_seen_at_the_page_s_end_clears_the_collector_s_your_turn_after_a_split_turn_end(store):
    """THE symptom: Seen at the page's own turn end; the page drops the run from Your turn, and so must the collector.
    Before the fix the collector folded the last copy of the split turn end (100 s ago), later than the stored one
    (120 s ago) the page shows, so the seen mark was before its end and it kept counting the run."""
    made = collector.Collector(store, {}, settings=settings())
    head, ends, tail = finished(A)
    store_batch(made, head)
    store_batch(made, ends)  # (one transcript read: the three records of one response)
    store_batch(made, tail)
    shown = page_turns(store)
    assert shown == {A: fx.at(120)}  # the stored copy's time: the first record's
    _counts, turns, ends_now = refresh(made)
    assert turns == shown and ends_now[A] == fx.at(120)
    marks = ((A, shown[A]),)  # the page sends its own turn_ended_at with Seen
    made.settings = settings(marks)
    counts, turns, _ends = refresh(made)
    assert page_turns(store, marks) == {} and turns == {}
    assert counts["your_turn"] == 0


def test_the_tracker_holds_the_stored_copy_of_a_split_event(store):
    """The tracker is fed what the store holds (S3): one copy per id, the first, so the rows' activity times are the
    page's too (they were the last copy's)."""
    made = collector.Collector(store, {}, settings=settings())
    head, ends, tail = finished(A)
    for batch in (head, ends, tail):
        store_batch(made, batch)
    fresh = pj.StatusTracker(turns=False).feed(store.iter_events())
    assert made.tracker._runs[A].last_activity == fresh._runs[A].last_activity == fx.at(120)
    assert made.tracker._runs[A].b4.transcript_end == fx.at(120)


def test_as_stored_keeps_the_first_copy_of_each_inserted_id_once():
    first, second = turn_end(A, fx.at(120), "k"), turn_end(A, fx.at(100), "k")
    other, dropped = usage(A, fx.at(110), "u"), usage(A, fx.at(105), "gone")
    out = collector.as_stored([first, other, second, dropped, other],
                              (first["event_id"], other["event_id"]))
    assert out == [first, other]
    assert out[0] is first


def test_the_launch_path_feeds_each_stored_event_once_as_stored(store, monkeypatch):
    """store_launch_events (the launcher's, the loop wiring's and /ingest/report's events) feeds the same way."""
    made = collector.Collector(store, {}, settings=settings())
    run = fx.sc(70)
    one = fx.script(run, "run.status", fx.at(300), {"status": "working"}, native="same")
    again = fx.script(run, "run.status", fx.at(200), {"status": "idle"}, native="same")
    seen = []
    feed = made.tracker.feed
    monkeypatch.setattr(made.tracker, "feed", lambda events: (seen.extend(events), feed(events))[1])
    collector.store_launch_events(made, [fx.script(run, "run.started", fx.at(400), {"session_id": fx.SESSION}),
                                         one, again])
    assert [e["event_id"] for e in seen] == [e["event_id"] for _s, e in store.events(0, 10)]
    assert [e["ts"] for e in seen] == [e["ts"] for _s, e in store.events(0, 10)]


# --- the parity property -------------------------------------------------------------------------------------------------------
def sequence(rng: random.Random, steps: int = 45) -> list[list[dict]]:
    """Random batches for three runs: prompts (user and sdk, as the hook stores them), tool events and their hook copies
    (before or after the file's), usage, turn ends split over several records in one batch, other files' copies of an
    event (a reassignment when that claim wins), a run.started filled later, registry statuses."""
    t, kept, out = 3000.0, [], []
    for run in RUNS:
        out.append([da.started(run, fx.at(3600), model=None)])  # (filled later: an A1 fill)
    for _ in range(steps):
        t -= rng.uniform(1, 50)
        ts, run, roll = fx.at(max(t, 1.0)), rng.choice(RUNS), rng.random()
        if roll < 0.12:
            out.append([da.status(run, ts, rng.choice(("working", "working", "idle", "waiting_approval")))])
        elif roll < 0.22:
            out.append([da.prompted(run, ts, rng.choice(("user", "user", "sdk")))])
        elif roll < 0.32:
            key = f"u{rng.randrange(10 ** 9)}"
            event = usage(run, ts, key)
            kept.append((event, key))
            out.append([event])
        elif roll < 0.46:
            key = f"toolu_{rng.randrange(10 ** 9)}"
            if rng.random() < 0.5:
                event = tool(run, ts, key)
            else:
                ok = rng.random() < 0.6
                event = ev("tool.ended", run, ts, key, {"tool_use_id": key, "ok": ok} if ok else
                           {"tool_use_id": key, "ok": False, "error_kind": rng.choice(("failed", "denied"))})
            kept.append((event, key))
            how = rng.random()  # the hook copy lands first: in the same batch, or one batch earlier (A5 replaces it)
            out.extend([[hook_copy(event), event]] if how < 0.25 else [[hook_copy(event)], [event]] if how < 0.55
                       else [[event]])
        elif roll < 0.60:
            key = f"msg{rng.randrange(10 ** 9)}"
            copies = [turn_end(run, fx.at(max(t - 2 * i, 0.5)), key) for i in range(rng.choice((1, 2, 3)))]
            kept.append((copies[0], key))
            out.append(copies)
        elif roll < 0.74 and kept:
            old, key = rng.choice(kept)
            copy = ev(old["type"], rng.choice(RUNS), rng.choice((old["ts"], ts)), key, dict(old["data"]),
                      attribution=rng.choice(("record", "path")))
            out.append([copy])
        elif roll < 0.78:
            out.append([da.started(run, fx.at(3600))])  # the model now known: a fill
        else:
            out.append([da.status(run, ts, "idle")])
    merged: list[list[dict]] = []
    for batch in out:  # some batches read together
        if merged and rng.random() < 0.25:
            merged[-1] += batch
        else:
            merged.append(batch)
    return merged


def play(store, seed: int, *, rebuild: bool):
    """The batches through a real Collector, refreshing now and then; `rebuild`: the A1 rebuild a reassignment
    schedules happens (the real loop's, at most REBUILD_DEBOUNCE_S later) before the comparison."""
    rng = random.Random(seed)
    made = collector.Collector(store, {}, settings=settings())
    for batch in sequence(rng):
        store_batch(made, batch)
        if rng.random() < 0.4:
            refresh(made)
    if rebuild and made._rebuild_due is not None:
        made.rebuild()
    return made, rng


@pytest.mark.parametrize("seed", range(20))
def test_parity_the_collector_and_a_fresh_page_fold_give_the_same_your_turn(store, seed):
    """The property: after any of these sequences (once the collector's own rebuild after a reassignment is done), the
    status route and a fresh page fold give the same Your turn rows, with the same ends, and the same turn end per run;
    and again after Seen on some of them at the page's own end, and after more events."""
    made, rng = play(store, seed, rebuild=True)
    counts, turns, ends = refresh(made)
    assert turns == page_turns(store)
    assert counts["your_turn"] == len(turns)
    fresh = page_ends(store)
    assert ends and all(ends[r] == fresh[r] for r in ends)
    marks = tuple((r, end) for r, end in page_turns(store).items() if rng.random() < 0.6)
    made.settings = settings(marks)
    counts, turns, _ends = refresh(made)
    assert turns == page_turns(store, marks) and counts["your_turn"] == len(turns)
    for batch in sequence(rng, 8)[3:]:  # (more of the same, the runs' first events left out)
        store_batch(made, batch)
    if made._rebuild_due is not None:
        made.rebuild()
    _counts, turns, ends = refresh(made)
    assert turns == page_turns(store, marks)
    assert all(ends[r] == page_ends(store)[r] for r in ends)


@pytest.mark.parametrize("seed", range(20))
def test_parity_the_turn_ends_agree_before_the_rebuild_too(store, seed):
    """Inside the rebuild's debounce (a reassignment moved an event, the tracker not rebuilt yet), the turn facts are
    already the store's: every run's turn facts equal a fresh fold's, within one refresh of the rewrite."""
    made, _rng = play(store, seed, rebuild=False)
    rows = made.tracker.snapshot(fx.NOW, relevant_only=True)
    turned = sr.with_turns(made, rows)
    fresh = pj.StatusTracker().feed(e for e in store.iter_events() if api._verified(e))
    checked = [r for r, row in turned.items() if row.turn is not None]
    assert checked
    for r in checked:  # (the fold over the store's rows now, with the rows' own transitions)
        assert pj.turn_facts(fresh._runs[r].b4, rows[r].transitions) == turned[r].turn


# --- rewrites after the facts are caught up -----------------------------------------------------------------------------------
def two_runs(store):
    """A finished (Your turn) and B working; caught up once. Returns the collector and A's two movable events (a turn
    end and a usage record, each with a path guess: a record's own session id elsewhere wins them)."""
    made = collector.Collector(store, {}, settings=settings())
    head, _ends, tail = finished(A, split=False)
    end, work = turn_end(A, fx.at(120), "moving"), usage(A, fx.at(140), "moving-u")
    for event in (end, work):
        event["attribution"] = "path"
        schema.validate_event(event)
    store_batch(made, head + [work, end] + tail)
    store_batch(made, [da.started(B, fx.at(3600), project=fx.ATLAS), da.status(B, fx.at(900), "working"),
                       usage(B, fx.at(60), "b-u")])
    refresh(made)
    assert all(made.status_facts.turns[r].done for r in (A, B))
    return made, end, work


def move(made, event, run, key="moving"):
    """Another file's copy of `event` whose claim wins: the store moves the stored row to `run` (a reassignment)."""
    store_batch(made, [ev(event["type"], run, event["ts"], key, dict(event["data"]), attribution="record")])


def fill(made, run=A):
    """A1's fill: the run's run.started again, with a field the stored copy lacks (it bumps the rewrite generation)."""
    store_batch(made, [da.started(run, fx.at(3600), project=fx.ATLAS, extra={"effort": "high"})])


def test_a_reassignment_after_the_catch_up_is_picked_up_within_one_refresh(store):
    made, end, _work = two_runs(store)
    before = made.status_facts.turns[A]
    _counts, turns, _ends = refresh(made)
    assert A in turns
    move(made, end, B)  # A's only turn end now belongs to B
    assert made._rebuild_due is not None  # (the tracker's rebuild: later)
    _counts, _turns, ends = refresh(made)  # ONE refresh, no rebuild
    fresh = page_ends(store)
    assert ends[A] == fresh[A] and ends[B] == fresh[B] and ends[A] != fx.at(120)
    assert made.status_facts.turns[A] is not before  # read again
    assert made.status_facts.turns[A].redo is None and not made.status_facts.turns[A].dirty


def turn_reads(store, monkeypatch) -> list:
    """Spy on the store's run-filtered reads (the turn catch-ups'): the number of events each returned."""
    counts = []
    events = store.events

    def spy(after, limit=1000, run_id=None):
        page = events(after, limit, run_id=run_id)
        if run_id is not None and limit <= sr.TURN_PAGE:
            counts.append(len(page))
        return page

    monkeypatch.setattr(store, "events", spy)
    return counts


def test_the_old_facts_are_served_while_the_re_read_runs_and_the_budget_holds(store, monkeypatch):
    """Under a small budget the re-read takes several refreshes: the old facts stay served meanwhile (never none, never
    partial), each refresh reads at most TURN_EVENTS events, and a run with no facts yet is caught up first."""
    made, end, _work = two_runs(store)
    monkeypatch.setattr(sr, "TURN_PAGE", 2)
    monkeypatch.setattr(sr, "TURN_EVENTS", 3)
    monkeypatch.setattr(sr, "META_PAGE", 50)  # (the meta reads' pages stay apart from the turn pages the spy counts)
    old = {r: made.status_facts.turns[r].b4 for r in (A, B)}
    _c, _t, served = refresh(made)
    move(made, end, B)
    store_batch(made, [da.started(C, fx.at(3600), project=fx.ATLAS), da.status(C, fx.at(300), "working")])
    reads = turn_reads(store, monkeypatch)
    _c, _t, ends = refresh(made)
    assert ends[A] == served[A] and ends[B] == served[B]  # the old facts, while the re-read is under way
    assert made.status_facts.turns[A].b4 is old[A] and made.status_facts.turns[A].redo is not None
    assert made.status_facts.turns[C].done  # (the new run first: 2 events, one short page)
    assert sum(max(1, n) for n in reads) <= sr.TURN_EVENTS
    rounds = 1
    while made.status_facts.turns[A].redo is not None or made.status_facts.turns[B].redo is not None:
        reads.clear()
        _c, _t, ends = refresh(made)
        rounds += 1
        assert rounds < 40
        assert A in ends and B in ends  # never a gap
        assert reads and sum(max(1, n) for n in reads) <= sr.TURN_EVENTS  # the budget, events counted
    fresh = page_ends(store)
    assert ends[A] == fresh[A] and ends[B] == fresh[B] and rounds > 2


def test_a_second_move_during_a_re_read_reads_once_more(store, monkeypatch):
    made, end, work = two_runs(store)
    monkeypatch.setattr(sr, "TURN_PAGE", 1)
    monkeypatch.setattr(sr, "TURN_EVENTS", 1)
    move(made, end, B)
    refresh(made)
    redo = made.status_facts.turns[A].redo
    assert redo is not None and not redo.done and not redo.dirty
    move(made, work, B, "moving-u")  # a row the re-read may have read already
    refresh(made)
    assert redo.dirty  # once swapped in, it is read again
    monkeypatch.setattr(sr, "TURN_EVENTS", 10 ** 4)
    monkeypatch.setattr(sr, "TURN_PAGE", 500)
    refresh(made)  # the re-read finishes and is swapped in, still marked
    assert made.status_facts.turns[A] is redo and redo.dirty and redo.redo is None
    refresh(made)  # so it is read once more
    turn = made.status_facts.turns[A]
    assert turn is not redo and turn.done and not turn.dirty and turn.redo is None
    _c, _t, ends = refresh(made)
    assert ends[A] == page_ends(store)[A]


def test_replaced_folds_the_stored_copy_in_without_a_re_read(store):
    """A5's "replaced": the hook stores a denied tool call as a failure, then the transcript's copy (a denial: the
    user's choice, never a failure) replaces it in place, in a later batch. No re-read (no storm on every tool call),
    and the served facts take the stored copy, as a fresh page fold does (it was failed on the collector only)."""
    made, _end, _work = two_runs(store)
    turn = made.status_facts.turns[B]
    for n in range(4):
        use = f"toolu_r{n}"
        started = tool(B, fx.at(55 - 2 * n), use)
        store_batch(made, [hook_copy(started, tool_name="Read")])
        store_batch(made, [started])
        ended = ev("tool.ended", B, fx.at(54 - 2 * n), use, {"tool_use_id": use, "ok": False, "error_kind": "denied"})
        store_batch(made, [hook_copy(ended)])  # (the hook's word: a failure)
        refresh(made)
        store_batch(made, [ended])  # replaces the hook copy in place
        refresh(made)
    assert made.status_facts.turns[B] is turn and turn.redo is None and not turn.dirty
    fresh = pj.StatusTracker().feed(e for e in store.iter_events() if api._verified(e))
    rows = made.tracker.snapshot(fx.NOW, relevant_only=True)
    mine = pj.turn_facts(turn.b4, rows[B].transitions)
    assert mine == pj.turn_facts(fresh._runs[B].b4, rows[B].transitions)
    assert [r[2] for r in mine.results] == [False] * 4 and {r[1] for r in mine.results} == {"Bash"}


def test_replaced_in_one_batch_folds_the_stored_copy_in(store):
    made, _end, _work = two_runs(store)
    use = "toolu_one"
    ended = ev("tool.ended", B, fx.at(40), use, {"tool_use_id": use, "ok": False, "error_kind": "denied"})
    store_batch(made, [hook_copy(ended), ended])
    turn = made.status_facts.turns[B]
    assert [r[2] for r in turn.b4.results if r[1] == use] == [False]


def test_a_replaced_copy_trimmed_out_is_never_added_back(store):
    facts = sr.StatusFacts()
    turn = facts.turns[B] = sr._Turn()
    turn.done = True
    facts.replaced(ev("tool.ended", B, fx.at(40), "gone", {"tool_use_id": "gone", "ok": True}))
    facts.replaced(tool(B, fx.at(41), "gone2"))
    assert turn.b4.results == [] and turn.b4.tools == {} and not turn.b4.progress


def test_a_fill_starts_no_re_read(store):
    """A fill (run.started, usage) changes nothing the turn state reads: no re-read, though it bumps the generation."""
    made, _end, _work = two_runs(store)
    gen, turn = store.rewrite_gen(), made.status_facts.turns[A]
    _c, _t, ends = refresh(made)
    fill(made)
    assert store.rewrite_gen() == gen + 1
    _c, _t, again = refresh(made)
    assert made.status_facts.turns[A] is turn and turn.redo is None and not turn.dirty and again == ends
    assert again[A] == page_ends(store)[A]


def test_after_append_never_fails_the_store(store, monkeypatch, caplog):
    made, _end, _work = two_runs(store)

    def broken(_event_id):
        raise OSError("busy")

    monkeypatch.setattr(store, "event_by_id", broken)
    ended = ev("tool.ended", B, fx.at(40), "toolu_x", {"tool_use_id": "toolu_x", "ok": False, "error_kind": "denied"})
    store_batch(made, [hook_copy(ended)])
    store_batch(made, [ended])  # (stored; the facts' look-up fails)
    assert store.event_by_id.__name__ == "broken" and "status facts error OSError" in caplog.text
    monkeypatch.undo()
    assert store.event_by_id(ended["event_id"])["data"]["error_kind"] == "denied"


def test_the_hook_auth_agrees():
    assert sr.HOOK_AUTH == hook_ingest.AUTH


def test_a_failing_re_read_costs_that_run_s_facts_only(store, monkeypatch, caplog):
    made, end, _work = two_runs(store)
    move(made, end, B)
    events = store.events

    def flaky(after, limit, run_id=None):
        if run_id == A:
            raise ValueError("bad row")
        return events(after, limit, run_id=run_id)

    monkeypatch.setattr(store, "events", flaky)
    counts, _t, ends = refresh(made)
    assert counts is not None and A not in made.status_facts.turns and B in ends
    assert "status turn catch-up error ValueError" in caplog.text
    monkeypatch.setattr(store, "events", events)
    _c, _t, ends = refresh(made)
    assert ends[A] == page_ends(store)[A]
