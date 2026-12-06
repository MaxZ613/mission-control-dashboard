"""wi-n: POST /ingest/status's counts and agent list are the Agents page's own numbers and rows (docs/briefs/
wi-n-status-matches-page.md). One mixed temp store (tests/wi_n_fixtures.py) holds every kind of run the page sorts; the
collector is a real Collector on it (its adapter path and its launch path), the page a real AgentsView on the same store.

Pinned: the counts equal live.counts, attention.count (+ the open launch requests), its items by reason, its stuck list,
its waiting cards and its Your turn list; the rows are the page's visible runs minus the enterprise install's, at most
30, each with the page's status; the page's own answers are byte-identical to before the factoring (sha256 at each
privacy level); Your turn rows, seen marks and the side-session switch; parent refs; the tool's cleaning; the bounded
state the collector keeps beside its tracker (StatusFacts), and D1 (launch events reach the tracker)."""

import copy
import dataclasses
import hashlib
import json
import types
from datetime import datetime as datetime_cls
from datetime import timedelta, timezone

import pytest
import wi_n_fixtures as fx

from core.agents import api, collector, hook_ingest, schema, your_turn
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import agents_status as tool
from tools import demo_agents as da

R = fx.RUNS
NAME = {v: k for k, v in R.items()}
RID = "0a1b2c3d-0000-4000-8000-0000000000aa"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def build(store, settings=None, *, launch=True, item3=True, wio=False):
    """The mixed store, written as the collector writes it: adapter events through _store_batch, the launcher's, the
    loop wiring's and /ingest/report's through store_launch_events. `wio`: with wi-o's loop graders."""
    made = collector.Collector(store, {}, settings=settings or fx.settings())
    made._store_batch(hook_ingest._Batch(fx.adapter_events(item3, wio)))
    if launch:
        collector.store_launch_events(made, fx.launch_events(wio))
    return made


def parts_of(made, now=fx.NOW):
    return sr.collector_counts(made, made.tracker.snapshot(now, relevant_only=True), now)


def view_of(store, settings=None):
    return api.AgentsView(store.path, clock=lambda: fx.NOW, local_tz=timezone.utc,
                          load_agents_settings=lambda: settings or fx.settings(),
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)


def page(store, settings=None, level="full"):
    return api.live(view_of(store, settings), level, fx.NOW), api.attention(view_of(store, settings), level, fx.NOW)


def answer(parts, asks=()):
    service = sr.StatusService(store_path=None, launcher=lambda: Launcher(asks), counts=lambda: parts,
                               wall=lambda: fx.NOW.timestamp())
    return service.answer([], listing=True)


class Launcher:
    def __init__(self, asks):
        self.asks = list(asks)

    def snapshot(self):
        return {"ok": True, "launches": [], "requests": [dict(a) for a in self.asks]}


def ask(request_id, age=60.0):
    return {"request_id": request_id, "template_id": "implementer", "age_s": age}


def page_board(live) -> dict:
    """run id -> (pill, stale, kind) of every run on Running now."""
    out = {}

    def walk(nodes):
        for n in nodes:
            out[n["run_id"]] = (n["pill"], n["stale"], n["kind"])
            walk(n["children"])

    for g in live["groups"]:
        walk(g["runs"])
    return out


def page_rows(live, attention, pending_loops=()) -> dict:
    """What the list must hold, from the page's own answers: run id -> (status, reason), by the route's one rule."""
    reason = {"waiting_approval": "approval", "waiting_input": "input", "failed": "failure"}
    board = page_board(live)
    out = {r: ("idle" if stale or pill == "idle" else "working", None)
           for r, (pill, stale, kind) in board.items() if kind != schema.AGENT_KIND_3P}
    out.update({t["run_id"]: ("your_turn", None) for t in attention["your_turn"]})
    out.update({s["run_id"]: ("stuck", None) for s in attention["stuck"]})
    out.update({r: ("needs_you", "decision") for r in pending_loops if r in out})
    out.update({i["run_id"]: ("needs_you", reason[i["reason"]]) for i in attention["items"]
                if i["kind"] != schema.AGENT_KIND_3P})
    return out


def canon(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# --- item 1: the pinning test ------------------------------------------------------------------------------------------------
def test_the_counts_and_the_list_are_the_page_s_own_on_the_mixed_store(store):
    """THE pinning test (brief item 1): one mixed store; every page number equals its status count, and the list rows
    are the page's visible runs minus the enterprise install's, capped at 30, each with the page's status."""
    made = build(store)
    parts = parts_of(made)
    live, attention = page(store)
    body = answer(parts, [ask(RID)])
    counts = body["counts"]
    reasons = [i["reason"] for i in attention["items"]]
    # Running now's header, the badge, its parts, Your turn
    assert {k: counts[k] for k in ("working", "waiting", "idle")} == {k: live["counts"][k] for k in
                                                                       ("working", "waiting", "idle")}
    assert counts["needs_you"]["total"] == attention["count"] + 1  # the badge: attention.count + the open requests
    assert counts["needs_you"] == {
        "total": attention["count"] + 1, "approval": reasons.count("waiting_approval"),
        "input": reasons.count("waiting_input"), "failed": reasons.count("failed"), "launch_request": 1,
        "stuck": len(attention["stuck"]), "decision": attention["cards_waiting"]}
    assert counts["stuck"] == len(attention["stuck"]) and counts["your_turn"] == len(attention["your_turn"])
    # and the fixture exercises every count (a count that is always 0 proves nothing). Review R-N-5: the base's own keys
    # first, so the base fails here on NUMBERS (it gives working 11, total 8, stuck 2 on this store), not on the shape
    assert (counts["working"], counts["needs_you"]["total"], counts["needs_you"]["approval"],
            counts["needs_you"]["input"], counts["needs_you"]["failed"], counts["needs_you"]["stuck"],
            counts["stuck"]) == (13, 10, 3, 1, 1, 3, 3)
    assert counts == {"needs_you": {"total": 10, "approval": 3, "input": 1, "failed": 1, "launch_request": 1,
                                    "stuck": 3, "decision": 1}, "working": 13, "stuck": 3, "waiting": 5, "idle": 5,
                      "your_turn": 3, "done": 0}  # 5.3 E2b item 8: + done
    # the rows: the page's visible runs minus the enterprise install's, each with the page's status
    ranked = sr.ranked_rows(parts, [ask(RID)])
    got = {run_id: (row["status"], row["reason"]) for run_id, row in ranked if run_id != RID}
    want = page_rows(live, attention, pending_loops=[R["loop"]])
    assert got == want and len(ranked) == len(want) + 1 <= sr.MAX_AGENT_ROWS
    assert len({run_id for run_id, _row in ranked}) == len(ranked)  # a run in two states is listed once
    assert R["enterprise"] in page_board(live) and R["enterprise"] not in got  # on the page, never listed
    assert [r["ref"] for r in body["agents"]] == list(range(len(body["agents"])))


def test_the_mixed_store_holds_what_the_brief_names(store):
    """The fixture's runs land where the brief says, so the pinning test covers them."""
    made = build(store)
    got = {NAME.get(i, i): (row["status"], row["reason"]) for i, row in sr.ranked_rows(parts_of(made), [])}
    assert got == {
        "approval": ("needs_you", "approval"), "approval2": ("needs_you", "approval"), "input": ("needs_you", "input"),
        "loop": ("needs_you", "decision"), "failed": ("needs_you", "failure"),
        "your_turn": ("your_turn", None), "idle": ("your_turn", None),
        "stuck": ("stuck", None), "tools": ("stuck", None),  # no activity; five failed tool results
        "quiet_script": ("working", None),  # a script run is never stuck (b9b S2), quiet or not
        "open_tool": ("working", None),  # 20 min quiet with a tool call open: not stuck until 30 min
        "loop_s1": ("working", None), "loop_s2": ("working", None),  # the loop's own sessions, under it
        "main": ("working", None), "working": ("working", None), "stale_child": ("working", None),
        "side_sub1": ("working", None), "side_sub2": ("working", None),
        "stale_parent": ("idle", None), "seen": ("idle", None), "side": ("idle", None),
        # second review R-N-1: on the board through _relevant clause 4 only (no run.status), and its turn is open
        "transcript_only": ("your_turn", None),
        "retries": ("stuck", None),  # R-N-2: five API retries in 5 min, no progress since
        # item 3: the `claude -p` that finished is not Your turn (idle); the one that waits still needs you
        "headless": ("idle", None), "headless_wait": ("needs_you", "approval")}
    for left_out in ("hidden", "hidden_sub", "no_project", "older", "enterprise", "client_fail"):
        assert R[left_out] not in got, left_out


@pytest.mark.parametrize("level", ["off", "semi", "full"])
def test_the_page_s_answers_are_unchanged_by_the_factoring(store, level):
    """api.live and api.attention on the mixed store, byte for byte as before wi-n moved their rules to projections and
    your_turn (the hashes were taken at the base commit, 44c5d78, on this store without item 3's runs: item 3 changes
    the page's Your turn on purpose, test_item3_changes_the_page_only_by_the_headless_run)."""
    build(store, item3=False)
    pinned = {
        "off": ("4fe734aca083274c" "442a37fb26bd283c" "ffe7376e015008da" "678ffc22cfb4e215",
                "8a5d6c25235f27fa" "09262403af74fcf0" "14513e3b3ba14961" "15bd0fe6775cca08"),
        "semi": ("23d307453a0021e4" "6c93fde2799cfaa9" "d17a008969d23609" "780ba2256b86c65c",
                 "b5a90a8d0c7d7fd3" "cc1194704d1e1870" "a10dffd0b7016ea9" "b73922d6fad915a1"),
        "full": ("6706c28c8c944590" "edb7f771b8a0c169" "5f7bc24b0afb1ba1" "1d78e42f94c73b4d",
                 "abe05f2511607a39" "8b8e852b7133920d" "3e06df2dc8806530" "b3bcac5900e85f57")}
    live, attention = page(store, level=level)
    # 5.2 BG adds one field, "background", null on every run of this store (none has background work): with it taken
    # out, the answers are byte for byte the pinned ones. 5.2 ETA adds "eta", null on the same runs: taken out too. 5.2
    # BW adds "work_ended_at" and "work_label" to each Your turn item and row, null here (nothing held a turn back): too
    assert background_nulls(live) > 0
    # 5.2 FE adds "family": an idle session's helpers; here one idle run has two working subagents, so it is checked and
    # then taken out with the nulls
    families = [n["family"] for n in live["tree"]["nodes"] if n["family"] is not None]
    assert families == [{"helpers": 2, "helpers_working": 2, "tests_open": 0, "next_due": None, "next_range": None,
                         "over": False}]
    assert (canon(without_background(live)), canon(without_background(attention))) == pinned[level]


def without_background(value):
    """`value` without 5.2 BG's "background", 5.2 ETA's "eta" and 5.2 BW's "work_ended_at" and "work_label" null keys
    (any other value stays, and would change the hash)."""
    if isinstance(value, dict):
        return {k: without_background(v) for k, v in value.items()
                if not (k in ("background", "eta", "work_ended_at", "work_label") and v is None) and k != "family"
                and not ((k, v) in (("finished", []), ("finished_total", 0)))  # 5.2 SY: no done session here
                and not ((k, v) in (("snoozed", []), ("woke", []), ("hold", None), ("hold_all", False)))  # 5.2 SN/FO
                and not (k == "desk" and v == {"paired": False, "recent": [], "open": None, "reply": None})}  # 5.2 CM: no desk here (5.2 RP: nor a reply)
    if isinstance(value, list):
        return [without_background(v) for v in value]
    return value


def background_nulls(value) -> int:
    if isinstance(value, dict):
        return (value.get("background", 0) is None) + sum(background_nulls(v) for v in value.values())
    if isinstance(value, list):
        return sum(background_nulls(v) for v in value)
    return 0


def test_the_no_project_claude_idle_run_is_on_neither_the_page_nor_the_list(store):
    """The user's report: a "no project | claude | idle" row in the list and not on the page. With the same events the
    route's rows are the page's (the pinning test): this run, a side session under a hidden run, is on neither. The
    report's row came from what differs outside the rules (docs/briefs/wi-n-report.md: the titles opt-in names the
    page's row, the collector's refresh lag)."""
    made = build(store)
    live, attention = page(store)
    ids = {i for i, _row in sr.ranked_rows(parts_of(made), [])}
    assert R["no_project"] not in page_board(live) and R["no_project"] not in ids
    shown = dataclasses.replace(fx.settings(), hidden_runs=())  # unhide: it is back on both, idle (its own project is
    made.settings = shown  # none: the list names it by its parent's, as the page's _project_of does)
    rows = dict(sr.ranked_rows(parts_of(made), []))
    assert R["no_project"] in page_board(page(store, shown)[0])
    assert (rows[R["no_project"]]["label"], rows[R["no_project"]]["kind"], rows[R["no_project"]]["status"]) == \
        ("Atlas", "claude", "idle")
    assert rows[R["no_project"]]["parent"] == rows[R["hidden"]]["ref"]


def test_a_rebuild_gives_the_same_counts_and_rows(store):
    """The loop cards are fed again in the rebuild's one pass; the turns are caught up from the store again."""
    made = build(store)
    before = parts_of(made)
    made.rebuild()
    after = parts_of(made)
    assert {k: v for k, v in after.items() if k != "agents"} == {k: v for k, v in before.items() if k != "agents"}
    assert sr.agent_rows(after, []) == sr.agent_rows(before, [])


# --- D1: the launch path feeds the tracker -----------------------------------------------------------------------------------
def test_launch_events_reach_the_tracker_as_stored(store):
    """D1 (the cause of C3's "quiet scripts and loops counted"): store_launch_events stored the launcher's, the loop
    wiring's and /ingest/report's events but never fed the tracker, so those runs (and their ends) were missing until
    a rebuild. Now the tracker takes exactly what the store inserted (a duplicate is never fed twice)."""
    made = build(store)
    for name in ("client_fail", "quiet_script", "loop"):
        assert R[name] in made.tracker._runs, name
    assert made.tracker.snapshot(fx.NOW)[R["client_fail"]].status == "ended"
    seq = made.tracker._seq
    collector.store_launch_events(made, fx.launch_events())  # all duplicates now
    assert made.tracker._seq == seq and pj.cards_waiting(made.status_facts.cards) == 1


# --- item 2: Your turn ---------------------------------------------------------------------------------------------------------
def test_your_turn_rows_have_no_reason_and_come_after_needs_you_and_before_stuck(store):
    rows = sr.agent_rows(parts_of(build(store)), [])
    statuses = [r["status"] for r in rows]
    assert statuses.index("your_turn") > max(i for i, s in enumerate(statuses) if s == "needs_you")
    assert max(i for i, s in enumerate(statuses) if s == "your_turn") < statuses.index("stuck")
    assert all(r["reason"] is None for r in rows if r["status"] == "your_turn")
    assert sr.STATUS_RANK == {"needs_you": 0, "your_turn": 1, "stuck": 2, "working": 3, "idle": 4, "done": 5}  # (E2b)


def test_a_seen_mark_clears_a_your_turn_row_as_on_the_page(store):
    made = build(store)
    end = made.tracker.snapshot(fx.NOW)  # (the run's turn end: the transcript's turn.ended, 120 s ago)
    assert end
    seen = dataclasses.replace(fx.settings(), seen=(*fx.settings().seen, (R["your_turn"], fx.at(120))))
    made.settings = seen
    parts = parts_of(made)
    _live, attention = page(store, seen)
    assert R["your_turn"] not in {t["run_id"] for t in attention["your_turn"]}
    rows = dict(sr.ranked_rows(parts, []))
    assert rows[R["your_turn"]]["status"] == "idle" and parts["your_turn"] == len(attention["your_turn"]) == 2


def test_the_side_session_switch_lists_a_side_session_as_on_the_page(store):
    on = dataclasses.replace(fx.settings(), side_sessions=True)
    made = build(store, on)
    parts = parts_of(made)
    _live, attention = page(store, on)
    assert R["side"] in {t["run_id"] for t in attention["your_turn"]}
    assert dict(sr.ranked_rows(parts, []))[R["side"]]["status"] == "your_turn"
    assert parts["your_turn"] == len(attention["your_turn"]) == 4


def test_the_badge_leaves_your_turn_out(store):
    """Brief item 2: Your turn is counted on its own and never in the total, as on the page's badge (api.attention's
    `count` is items + stuck + cards: B4 defaults, user 2026-11-18)."""
    made = build(store)
    total = answer(parts_of(made))["counts"]["needs_you"]["total"]
    made.settings = dataclasses.replace(fx.settings(), side_sessions=True)  # one more Your turn row
    more = answer(parts_of(made))["counts"]
    assert more["your_turn"] == 4 and more["needs_you"]["total"] == total
    _live, attention = page(store, made.settings)
    assert attention["count"] == len(attention["items"]) + len(attention["stuck"]) + attention["cards_waiting"]


def test_a_user_prompt_after_the_catch_up_clears_your_turn_from_the_feed(store):
    """After a hot run's turn state is caught up from the store, new events come from the collector's own feed."""
    made = build(store)
    assert R["your_turn"] in {t.run_id for t in parts_of_board(made).turns}
    made._store_batch(hook_ingest._Batch([da.prompted(R["your_turn"], fx.at(10))]))
    assert R["your_turn"] not in {t.run_id for t in parts_of_board(made).turns}
    _live, attention = page(store)
    assert R["your_turn"] not in {t["run_id"] for t in attention["your_turn"]}


def test_a_hook_claim_never_clears_your_turn_in_the_catch_up_or_the_feed(store):
    """A5: a hook claim the collector could not cross-check never shapes turn facts, on the page or here: a forged
    user prompt neither in the store's catch-up nor in the feed takes a run off Your turn."""
    forged = da.prompted(R["your_turn"], fx.at(10))
    forged["source"]["claim"] = "unknown"
    made = build(store)
    made._store_batch(hook_ingest._Batch([forged]))  # (fed: the facts skip it)
    assert R["your_turn"] in {t.run_id for t in parts_of_board(made).turns}
    made.status_facts = None  # caught up again from the store, the claim included
    assert R["your_turn"] in {t.run_id for t in parts_of_board(made).turns}
    _live, attention = page(store)
    assert R["your_turn"] in {t["run_id"] for t in attention["your_turn"]}


def parts_of_board(made):
    rows = made.tracker.snapshot(fx.NOW, relevant_only=True)
    get, done = sr._metas(made, rows, 0.0)
    try:
        kinds = {r: m.kind for r in rows if (m := get(r)) is not None}
        return sr.judge(sr.with_turns(made, rows), made.settings.hidden_runs, made.tracker._meaningful_activity(),
                        fx.NOW, kinds=kinds, seen=made.settings.seen_map(), cards=sr.facts_of(made).cards)
    finally:
        done()


# --- the bounded state beside the tracker ----------------------------------------------------------------------------------------
def test_only_hot_rows_get_turn_state_and_never_partial_facts(store, monkeypatch):
    made = build(store)
    rows = made.tracker.snapshot(fx.NOW, relevant_only=True)
    monkeypatch.setattr(sr, "TURN_PAGE", 2)
    monkeypatch.setattr(sr, "TURN_EVENTS", 7)
    made.status_facts = None
    first = sr.with_turns(made, rows)
    facts = made.status_facts
    states = made.tracker._runs  # hot rows only (a wait is hot; ended, stale: none), and never a script run (R-N-8)
    assert set(facts.turns) == {r for r, row in rows.items() if sr.hot(row) and states[r].kind != schema.AGENT_KIND_SCRIPT}
    assert R["quiet_script"] in rows and sr.hot(rows[R["quiet_script"]]) and R["quiet_script"] not in facts.turns
    caught = {r for r, t in facts.turns.items() if t.done}
    assert caught and caught != set(facts.turns)  # the budget ran out
    assert all((first[r].turn is not None) == (r in caught) for r in rows)  # unread: no facts, never partial ones
    for _ in range(40):
        last = sr.with_turns(made, rows)
    assert all(t.done for t in facts.turns.values())
    full = pj.StatusTracker().feed(store.iter_events()).snapshot(fx.NOW, relevant_only=True)
    for r in facts.turns:
        assert last[r].turn == full[r].turn, NAME.get(r)  # the page's own facts, folded from the same events


def test_the_turn_runs_and_the_loop_cards_are_capped(store, monkeypatch):
    made = build(store)
    monkeypatch.setattr(sr, "MAX_TURN_RUNS", 3)
    sr.with_turns(made, made.tracker.snapshot(fx.NOW, relevant_only=True))
    assert len(made.status_facts.turns) == 3
    monkeypatch.setattr(sr, "MAX_LOOP_CARDS", 2)
    facts = sr.StatusFacts()
    for n in range(5):
        facts.observe(fx.script(fx.sc(50 + n), "loop.card", fx.at(10), {"card": 1, "version": 1, "status": "pending"},
                                native=f"card{n}"))
    assert list(facts.cards) == [fx.sc(53), fx.sc(54)]  # the oldest go first


def test_a_hook_claim_never_feeds_a_card_or_a_turn():
    facts = sr.StatusFacts()
    card = fx.script(fx.sc(60), "loop.card", fx.at(10), {"card": 1, "version": 1, "status": "pending"})
    card["source"]["claim"] = "unknown"
    facts.observe(card)
    forged = fx.script(fx.sc(61), "loop.card", fx.at(10), {"card": 1, "version": 1, "status": "pending"},
                       source="script.client", auth="ingest-token")
    facts.observe(forged)  # not the launcher's own envelope (pj.feed_loop_card's rule)
    assert facts.cards == {}


def test_a_new_tracker_or_a_wipe_starts_the_turns_again(store):
    made = build(store)
    parts_of(made)
    facts = made.status_facts
    assert facts.turns and facts.cards
    made.tracker = pj.StatusTracker(turns=False).feed(store.iter_events())  # (a tracker swapped without rebuild())
    assert sr.facts_of(made).turns == {} and sr.facts_of(made).cards  # the turns go; the cards are the store's
    made.rebuild()
    assert made.status_facts is not facts and pj.cards_waiting(made.status_facts.cards) == 1


def test_the_restated_constants_agree():
    assert sr.MAX_ATTENTION_ITEMS == api.MAX_ATTENTION_ITEMS
    assert your_turn.SCRIPT_KIND == schema.AGENT_KIND_SCRIPT
    assert set(sr.ROW_STATUSES) == set(sr.STATUS_RANK)
    assert (tool.ROW_KINDS, tool.ROW_STATUSES, tool.ROW_REASONS) == (sr.ROW_KINDS, sr.ROW_STATUSES, sr.ROW_REASONS)
    assert tool.NEED_KINDS == sr.NEED_KINDS


# --- item 4: parent refs ---------------------------------------------------------------------------------------------------------
def test_each_row_s_parent_is_its_parent_s_row_and_may_point_forward(store):
    ranked = sr.ranked_rows(parts_of(build(store)), [])
    ref = {run_id: row["ref"] for run_id, row in ranked}
    rows = dict(ranked)
    assert rows[R["side_sub1"]]["parent"] == rows[R["side_sub2"]]["parent"] == ref[R["side"]]
    assert rows[R["side"]]["parent"] == ref[R["main"]]
    assert rows[R["loop_s1"]]["parent"] == rows[R["loop_s2"]]["parent"] == ref[R["loop"]]
    assert rows[R["stale_child"]]["parent"] == ref[R["stale_parent"]] > rows[R["stale_child"]]["ref"]  # forward
    assert rows[R["approval"]]["parent"] is None
    # a parent cut by the cap: null (never its grandparent: the page tree's edge is the direct one)
    parts = parts_of(build_again(store))
    many = tuple(sr.Candidate(f"r{i}", "Atlas", "claude", "needs_you", "approval", float(i)) for i in range(29))
    rows = dict(sr.ranked_rows({**parts, "agents": parts["agents"] + many}, []))
    assert R["side"] not in rows and R["side_sub1"] not in rows  # (both cut: needs_you rows first)
    top = tuple(c for c in parts["agents"] if c.run_id in (R["side_sub1"], R["side_sub2"], R["main"]))
    rows = dict(sr.ranked_rows({**parts, "agents": top + many[:27]}, []))
    assert len(rows) == 30 and rows[R["side_sub1"]]["parent"] is None and rows[R["side_sub2"]]["parent"] is None


def test_a_parent_the_real_cap_cuts_gives_null(store):
    """The served answer's own cut: 9 more working rows fill the 30 with everything above idle, so the idle side
    session is cut while its two working subagents stay; their `parent` is null."""
    parts = parts_of(build(store))
    more = tuple(sr.Candidate(f"w{i}", "Atlas", "claude", "working", None, 3600.0) for i in range(9))
    rows = dict(sr.ranked_rows({**parts, "agents": parts["agents"] + more}, []))
    assert len(rows) == sr.MAX_AGENT_ROWS and R["side"] not in rows
    assert rows[R["side_sub1"]]["parent"] is None and rows[R["side_sub2"]]["parent"] is None
    assert rows[R["loop_s1"]]["parent"] == rows[R["loop"]]["ref"]  # (a listed parent still gives its ref)


def test_a_wait_keeps_the_run_s_turn_state(store, monkeypatch):
    """Review M1: an interactive session waits at almost every approval. Its turn state is kept through the wait, so it
    is not read from the store again when it works on."""
    made = build(store)
    parts_of(made)
    run = R["working"]
    reads = []
    real = store.events
    monkeypatch.setattr(store, "events", lambda *a, **k: (k.get("run_id") == run and reads.append(a)) or real(*a, **k))
    made._store_batch(hook_ingest._Batch([da.status(run, fx.at(20), "waiting_approval", "permission prompt")]))
    parts_of(made)
    assert run in made.status_facts.turns
    made._store_batch(hook_ingest._Batch([da.status(run, fx.at(10), "working")]))
    parts_of(made)
    assert [a for a in reads if (a[1] if len(a) > 1 else None) == sr.TURN_PAGE] == []  # no second catch-up


def test_the_counts_never_wait_for_the_meta_reads(store, monkeypatch):
    """Review M2: the kinds and the client marks the judgement reads are the tracker's own (the API's meta rule), so
    with no meta read at all a quiet script is still never stuck and a client script's failure still never counted."""
    made = build(store)
    monkeypatch.setattr(sr, "META_READS", 0)
    parts = parts_of(made)
    _live, attention = page(store)
    assert parts["stuck_ids"] == frozenset({R["stuck"], R["tools"], R["retries"]}) and parts["failed"] == 1 == \
        [i["reason"] for i in attention["items"]].count("failed")
    assert parts["agents"] == ()  # (the rows wait for the reads: an unread run is never listed)
    states = made.tracker._runs
    assert states[R["client_fail"]].client_script and not states[R["quiet_script"]].client_script
    assert states[R["quiet_script"]].kind == "script" and states[R["working"]].kind == "claude-code"


def test_a_forged_client_source_on_a_claude_run_marks_nothing():
    forged = da.started(R["working"], fx.at(60))
    forged["source"]["kind"] = "script.client"
    assert not pj.StatusTracker(turns=False).feed([forged])._runs[R["working"]].client_script


def test_the_tracker_keeps_the_run_s_first_kind():
    """The API's meta kind is the run's first event's; a later event naming another kind changes nothing."""
    first = da.started(R["working"], fx.at(60))
    later = copy.deepcopy(first)
    later["agent"]["kind"] = schema.AGENT_KIND_SCRIPT
    later["event_id"] = "later-" + str(later["event_id"])
    later["source"]["kind"] = "script.client"
    state = pj.StatusTracker(turns=False).feed([first, later])._runs[R["working"]]
    assert state.kind == first["agent"]["kind"] != schema.AGENT_KIND_SCRIPT


def test_ended_and_stale_rows_are_not_hot():
    """Turn state is kept for the hot rows only: not stale, not ended (a wait is hot: review M1)."""
    def row(status, stale=False):
        return types.SimpleNamespace(status=status, stale=stale)
    assert sr.hot(row("working")) and sr.hot(row("waiting_approval")) and sr.hot(row("idle"))
    assert not sr.hot(row("ended")) and not sr.hot(row("idle", stale=True))


def test_a_row_naming_itself_as_parent_gets_null():
    ranked = sr.ranked_rows({"agents": (sr.Candidate("r1", "Atlas", "claude", "working", None, 5.0, parent_id="r1"),
                                        sr.Candidate("r2", "Atlas", "claude", "working", None, 4.0, parent_id="r1"))},
                            [])
    rows = dict(ranked)
    assert rows["r1"]["parent"] is None and rows["r2"]["parent"] == rows["r1"]["ref"]


def test_a_reassigning_launch_event_schedules_the_rebuild(store, monkeypatch):
    made = build(store)
    real = store.append

    def append(events, *a, **k):
        result = real(events, *a, **k)
        return dataclasses.replace(result, reassigned=1)

    monkeypatch.setattr(store, "append", append)
    made._rebuild_due = None
    collector.store_launch_events(made, [fx.script(fx.sc(70), "run.started", fx.at(5), {"session_id": RID})])
    assert made._rebuild_due is not None


def test_the_card_cap_drops_the_longest_quiet_loop(monkeypatch):
    monkeypatch.setattr(sr, "MAX_LOOP_CARDS", 2)
    facts = sr.StatusFacts()
    card = lambda n, card_no, status: fx.script(fx.sc(80 + n), "loop.card", fx.at(10), {  # noqa: E731
        "card": card_no, "version": 1, "status": status}, native=f"c{n}:{card_no}:{status}")
    facts.observe(card(0, 1, "pending"))
    facts.observe(card(1, 1, "pending"))
    facts.observe(card(0, 2, "pending"))  # loop 0 is updated: loop 1 is now the longest quiet
    facts.observe(card(2, 1, "pending"))
    assert list(facts.cards) == [fx.sc(80), fx.sc(82)]


def build_again(store):
    made = collector.Collector(store, {}, settings=fx.settings())
    made.rebuild()
    return made


def test_an_open_request_row_has_no_parent_and_a_ref():
    rows = sr.agent_rows({"agents": ()}, [ask(RID)])
    assert rows == [{"label": "implementer", "kind": "launch", "status": "needs_you", "minutes": 1,
                     "reason": "request", "ref": 0, "parent": None, "background": None, "eta": None, "work_ended_at": None,
                     "work_label": None, "family": None}]  # (5.2 BW: + work_ended_at, work_label)


# --- the exact shape -------------------------------------------------------------------------------------------------------------
def test_the_exact_shape_of_the_counts_and_the_rows(store):
    body = answer(parts_of(build(store)), [ask(RID)])
    assert list(body["counts"]) == ["needs_you", "working", "stuck", "waiting", "idle", "your_turn", "done"]  # (E2b)
    assert list(body["counts"]["needs_you"]) == ["total", "approval", "input", "failed", "launch_request", "stuck",
                                                 "decision"]
    assert all(type(v) is int for v in body["counts"]["needs_you"].values())
    for row in body["agents"]:
        assert list(row) == ["label", "kind", "status", "minutes", "reason", "ref", "parent", "background", "eta",
                             "work_ended_at", "work_label", "family", "token"]  # (5.2 BW: + work_*; 5.2 CM: + token)
        assert row["status"] in sr.ROW_STATUSES and row["kind"] in sr.ROW_KINDS
        assert row["parent"] is None or (type(row["parent"]) is int and row["parent"] != row["ref"])
        assert tool.clean_agent(row) == row
    assert tool.clean_agents(body["agents"]) == body["agents"]
    assert tool.clean_counts(body["counts"]) == body["counts"]
    size = len(json.dumps(body, separators=(",", ":")).encode())
    assert size < sr.MAX_ANSWER_BYTES


def test_no_run_id_or_title_leaves_in_the_rows(store):
    body = answer(parts_of(build(store)))
    raw = json.dumps(body)
    for run_id in R.values():
        assert run_id not in raw
    assert fx.SESSION not in raw and "stage-end-checks" not in raw


# --- the tool ------------------------------------------------------------------------------------------------------------------
GOOD = {"label": "Atlas", "kind": "claude", "status": "working", "minutes": 3, "reason": None, "ref": 0, "parent": None,
        "background": None, "eta": None, "work_ended_at": None, "work_label": None, "family": None}


@pytest.mark.parametrize("parent", [-1, 30, True, "0", 1.0, 0])
def test_a_bad_parent_is_null_and_the_row_kept(parent):
    assert tool.clean_agent({**GOOD, "parent": parent}) == GOOD  # (0: the row's own ref)


def test_a_parent_naming_a_dropped_row_is_null():
    child = {**GOOD, "ref": 1, "parent": 0}
    assert tool.clean_agents([{**GOOD, "label": "C:\\x"}, child]) == [{**child, "parent": None}]
    forward = {**GOOD, "parent": 1}
    assert tool.clean_agents([forward, {**GOOD, "ref": 1}]) == [forward, {**GOOD, "ref": 1}]  # a forward ref is kept


def test_a_ref_that_is_not_the_row_s_position_drops_the_row():
    assert tool.clean_agent({**GOOD, "ref": 3}) == {**GOOD, "ref": 3}  # (alone: any index)
    assert tool.clean_agent({**GOOD, "ref": 3}, 2) is None and tool.clean_agent({**GOOD, "ref": 2}, 2) is not None
    rows = [GOOD, {**GOOD, "ref": 5}, {**GOOD, "ref": 2, "parent": 1}]
    assert tool.clean_agents(rows) == [GOOD, {**GOOD, "ref": 2, "parent": None}]  # its parent's row was dropped


def test_the_table_indents_a_child_under_its_parent_s_ref():
    rows = [GOOD, {**GOOD, "ref": 1, "parent": 0, "label": "Atlas (Plan)"}]
    assert tool.agents_table(rows, mark=">") == ["#  label              kind    status   min  reason",
                                                 "0  Atlas              claude  working    3  -",
                                                 "1    >0 Atlas (Plan)  claude  working    3  -"]
    assert tool.child_mark("utf-8") == tool.CHILD_MARK == "\u21b3"
    assert tool.child_mark("cp1252") == ">" and tool.child_mark("no-such-codec") == ">"


def test_the_counts_line_shows_waiting_idle_and_your_turn():
    counts = tool.clean_counts({"needs_you": {"total": 3, "decision": 1, "approval": 2}, "working": 4, "waiting": 2,
                                "idle": 5, "your_turn": 6, "stuck": 0})
    assert tool.counts_line(counts) == ("needs you: 3 (2 approvals, 1 loop decision) | working: 4 | waiting: 2 | "
                                        "idle: 5 | your turn: 6 | stuck: 0")


def test_app_counts_are_the_route_s_shape(store):
    """agents_status --app derives the same counts from the page's own answers."""
    build(store)
    live, attention = page(store)
    assert sr.app_counts(attention, live, 1) == answer(parts_of(build_again(store)), [ask(RID)])["counts"]


def test_an_old_loop_card_closing_clears_the_decision(store):
    made = build(store)
    loop = R["loop"]
    collector.store_launch_events(made, [fx.script(loop, "loop.card", fx.at(5), {"card": 1, "version": 1,
                                                                                 "status": "approved"},
                                                   native=f"loop:{loop}:card:1:approved")])
    parts = parts_of(made)
    _live, attention = page(store)
    assert parts["decision"] == attention["cards_waiting"] == 0
    assert dict(sr.ranked_rows(parts, []))[loop]["status"] == "working"


def test_stale_rows_have_no_turn_state(store):
    made = build(store)
    later = fx.NOW + timedelta(hours=12)
    rows = made.tracker.snapshot(later, relevant_only=True)
    sr.with_turns(made, rows)
    assert all(not rows[r].stale for r in made.status_facts.turns)
    assert to_ts(later)  # (the stale rule: idle past STALE_IDLE_S)


# --- item 3 (planner, 2026-11-24): a `claude -p` / SDK run is never Your turn ------------------------------------------------
def yt_ids(events, now=fx.NOW) -> list:
    """Your turn by the page's own tracker (turns=True) and the shared rule."""
    rows = pj.StatusTracker().feed(events).snapshot(now, relevant_only=True)
    return [t.run_id for t in your_turn.your_turn(rows, now)]


def headless_events(run_id, *, entry="sdk-cli", desktop=None, prompt=None):
    start = da.started(run_id, fx.at(3600), project=fx.ATLAS)
    start["agent"]["entrypoint"] = entry
    events = [start, da.status(run_id, fx.at(900), "working"),
              da.prompted(run_id, fx.at(880), "sdk", claim="unknown"),  # the C9 shape: claims that are not live
              da.prompted(run_id, fx.at(880), "user", claim="unknown")]
    if desktop is not None:
        events.append(fx.info(run_id, fx.at(3500), desktop))
    if prompt is not None:  # a live UserPromptSubmit ("absent": no source, which counts as the user's)
        events.append(da.prompted(run_id, fx.at(870), None if prompt == "absent" else prompt))
    return events + [da.usage(run_id, fx.at(150), 1), da.turn_ended(run_id, fx.at(120)),
                     da.status(run_id, fx.at(118), "idle")]


@pytest.mark.parametrize("entry", ["sdk-cli", "sdk-ts", "sdk-py"])
def test_a_headless_run_is_never_your_turn(entry):
    run = R["headless"]
    assert yt_ids(headless_events(run, entry=entry)) == []
    facts = pj.StatusTracker().feed(headless_events(run, entry=entry)).snapshot(fx.NOW)[run].turn
    assert facts.sdk_entry and not facts.user_prompt and not facts.machine_prompt  # the claims never reached it


@pytest.mark.parametrize("entry", ["cli", "claude-desktop", None])
def test_an_interactive_cli_or_desktop_run_is_still_your_turn(entry):
    assert yt_ids(headless_events(R["headless"], entry=entry)) == [R["headless"]]


def test_an_sdk_run_with_a_desktop_id_is_still_your_turn():
    """Defence in depth: the Claude app is an SDK host and the user types there."""
    assert yt_ids(headless_events(R["headless"], desktop=23)) == [R["headless"]]


@pytest.mark.parametrize("prompt", ["user", "absent", "loop_wakeup"])
def test_an_sdk_run_with_a_live_prompt_is_still_your_turn(prompt):
    """Any live UserPromptSubmit (the user's, or a machine's other than sdk: B4's script rule is unchanged)."""
    assert yt_ids(headless_events(R["headless"], prompt=prompt)) == [R["headless"]]


def test_a_headless_run_still_needs_you_and_can_still_be_stuck():
    """Item 3 is Your turn only: an approval still needs you, a failing tool streak is still stuck."""
    run, other = R["headless"], R["headless_wait"]
    waits = headless_events(other)[:-3] + [da.status(other, fx.at(100), "waiting_approval", "permission prompt")]
    looping = headless_events(run)[:-3] + [da.status(run, fx.at(400), "working")]
    for i in range(5):
        looping += [da.b4_tool_started(run, fx.at(101 - 10 * i), f"toolu_h{i}"),
                    da.b4_tool_ended(run, fx.at(100 - 10 * i), f"toolu_h{i}", False, error_kind="failed")]
    rows = pj.StatusTracker().feed(waits + looping).snapshot(fx.NOW, relevant_only=True)
    assert [r["run_id"] for r in pj.needs_attention(rows)] == [other]
    found, turns = your_turn.needs_you_lists(rows, fx.NOW, {}, {}, False)
    assert [(s.run_id, s.rule) for s in found] == [(run, "tool_failures")] and turns == []


def test_item3_on_both_sides_of_the_mixed_store(store):
    """The page and the route judge item 3's runs alike (the shared rule): the finished `claude -p` is off Your turn
    (the page's base listed it), the waiting one needs you."""
    made = build(store)
    live, attention = page(store)
    rows = dict(sr.ranked_rows(parts_of(made), []))
    assert R["headless"] not in [t["run_id"] for t in attention["your_turn"]] and rows[R["headless"]]["status"] == "idle"
    assert R["headless_wait"] in [i["run_id"] for i in attention["items"]]
    assert (rows[R["headless_wait"]]["status"], rows[R["headless_wait"]]["reason"]) == ("needs_you", "approval")


def test_item3_changes_the_page_only_by_the_headless_run(store, tmp_path):
    """With item 3's runs the page differs from the base only by the finished `claude -p` leaving Your turn (the base,
    44c5d78, listed it: its Your turn was these three plus it)."""
    build(store)
    _live, attention = page(store)
    assert {t["run_id"] for t in attention["your_turn"]} == {R["your_turn"], R["idle"], R["transcript_only"]}


# --- second review ----------------------------------------------------------------------------------------------------------
def test_r_n_1_a_transcript_only_session_is_your_turn_on_both_sides(store):
    """On the board only through _relevant clause 4 (no run.status, no hooks; its turn ended 10 min ago): Your turn on
    the page and in the route (the collector's tracker keeps the turn end that clause reads)."""
    run = R["transcript_only"]
    assert not any(e["run_id"] == run and e["type"] == "run.status" for e in fx.everything())
    made = build(store)
    live, attention = page(store)
    assert run in made.tracker.snapshot(fx.NOW, relevant_only=True)  # clause 4 (its turn end) keeps it
    assert run in [t["run_id"] for t in attention["your_turn"]]
    assert dict(sr.ranked_rows(parts_of(made), []))[run]["status"] == "your_turn"
    assert made.tracker._runs[run].b4.transcript_end == fx.at(600)


def test_r_n_2_an_api_retry_burst_is_stuck_on_both_sides(store):
    run = R["retries"]
    made = build(store)
    _live, attention = page(store)
    assert (run, "api_retries") in [(s["run_id"], s["rule"]) for s in attention["stuck"]]
    parts = parts_of(made)
    assert run in parts["stuck_ids"] and dict(sr.ranked_rows(parts, []))[run]["status"] == "stuck"


def test_r_n_3_health_counts_no_client_script_failure(store, monkeypatch):
    """/health on the mixed store: D1 feeds the launch path's runs, so its live counts and store runs include the script
    runs (intended); its attention number is the badge's rule on its rows: a client's failing script is never counted
    (b9b S1), nor a loop's own session, so it equals the page's attention items."""
    made = build(store)

    class Now(datetime_cls):
        @classmethod
        def now(cls, tz=None):
            return fx.NOW

    monkeypatch.setattr(collector, "datetime", Now)
    monkeypatch.setattr(pj, "datetime", Now)  # (needs_attention's failure window reads the clock)
    made._refresh_snapshot()
    health = made._snapshot
    _live, attention = page(store)
    assert health["attention"] == len(attention["items"]) == 5  # approval x2, input, headless_wait, failed
    assert R["client_fail"] in made.tracker._runs and made.tracker._runs[R["client_fail"]].client_script
    assert health["store"]["runs"] == len(R) - len(fx.WIO_RUNS)  # (wi-o's graders are not in this store)
    assert health["live"] == {"working": 10, "idle": 8, "waiting_approval": 4, "waiting_input": 1, "starting": 0,
                              "stopping": 0, "unknown": 0}
    rows = made.tracker.snapshot(fx.NOW, relevant_only=True)  # the script runs now in them (D1): the quiet script, loop
    assert [(rows[R[k]].status, rows[R[k]].source) for k in ("quiet_script", "loop")] == [("working", "observed")] * 2
    # the user's failure counts, the client script's does not (both are failures in their window, on these rows)
    assert len(pj.needs_attention({r: rows[r] for r in (R["failed"], R["client_fail"])})) == 2


def test_r_n_4_a_failing_catch_up_costs_that_run_s_facts_not_the_counts(store, monkeypatch, caplog):
    made = build(store)
    real = store.events

    good = answer(parts_of(build_again(store)))["counts"]
    meta_too = []

    def events(*a, **k):
        catch_up = (a[1] if len(a) > 1 else k.get("limit")) != sr.META_PAGE
        if k.get("run_id") == R["your_turn"] and (catch_up or meta_too):
            raise ValueError("a malformed row")
        return real(*a, **k)

    monkeypatch.setattr(store, "events", events)
    made.status_facts = None
    with caplog.at_level("WARNING"):
        parts = parts_of(made)
    assert parts is not None and parts["working"] > 0
    assert R["your_turn"] not in made.status_facts.turns and R["idle"] in made.status_facts.turns
    assert "status turn catch-up error ValueError" in caplog.text and "malformed" not in caplog.text
    rows = dict(sr.ranked_rows(parts, []))
    assert rows[R["your_turn"]]["status"] == "idle"  # no facts: not Your turn (never partial facts)
    assert answer(parts)["counts"]["your_turn"] == good["your_turn"] - 1
    # a failing meta read (the list's facts): the counts are still served, the list is "not known"
    meta_too.append(True)
    made.status_meta = None
    made.status_facts = None
    caplog.clear()
    with caplog.at_level("WARNING"):
        parts = parts_of(made)
    assert parts is not None and parts["working"] == good["working"] and parts["agents"] is None
    assert "status meta read error ValueError" in caplog.text
    monkeypatch.setattr(store, "events", real)
    made.status_meta = None
    assert dict(sr.ranked_rows(parts_of(made), []))[R["your_turn"]]["status"] == "your_turn"  # read again next time


def test_r_n_8_script_and_client_script_runs_get_no_catch_up():
    assert sr._scripted(types.SimpleNamespace(kind=schema.AGENT_KIND_SCRIPT, client_script=False))
    assert sr._scripted(types.SimpleNamespace(kind="claude-code", client_script=True))
    assert not sr._scripted(types.SimpleNamespace(kind="claude-code", client_script=False)) and not sr._scripted(None)


# --- wi-o: the loop graders in the mixed store ----------------------------------------------------------------------------------
def page_labels(live) -> dict:
    """run id -> the label the list must give the run, from the page's own answer at privacy off: its project (or "no
    project"), then a subagent's type word in brackets, as row_label words it."""
    out = {}

    def walk(nodes):
        for n in nodes:
            text = n["project"] or sr.NO_PROJECT
            out[n["run_id"]] = f"{text} ({n['agent_type']})" if n["link"] == "subagent" and n["agent_type"] else text
            walk(n["children"])

    for g in live["groups"]:
        walk(g["runs"])
    return out


@pytest.mark.parametrize("wio", [False, True])
def test_wi_o_the_list_is_the_page_s_own_with_the_loop_graders_labels_included(store, wio):
    """The agreement test on the mixed store with and without wi-o's graders: the counts are the page's, each listed row
    has the page's status, and (wi-o) each listed board row the page's own label, the graders' (the loop's name) too."""
    made = build(store, wio=wio)
    parts = parts_of(made)
    live, attention = page(store, level="off")
    counts = answer(parts)["counts"]
    assert {k: counts[k] for k in ("working", "waiting", "idle")} == {k: live["counts"][k] for k in
                                                                       ("working", "waiting", "idle")}
    assert counts["needs_you"]["total"] == attention["count"] and counts["your_turn"] == len(attention["your_turn"])
    ranked = sr.ranked_rows(parts, [])
    want = page_rows(live, attention, pending_loops=[R["loop"]])
    got = {run_id: (row["status"], row["reason"]) for run_id, row in ranked}
    assert len(ranked) == min(len(want), sr.MAX_AGENT_ROWS)
    assert all(want[run_id] == state for run_id, state in got.items())
    labels = page_labels(live)
    listed = {run_id: row["label"] for run_id, row in ranked if run_id in labels}
    assert listed and all(labels[run_id] == label for run_id, label in listed.items())
    if wio:
        graders = [R[k] for k in ("grader", "grader_claim")]
        assert all(listed[g] == listed[R["loop2"]] == "#bbbbbb" for g in graders)
        assert listed[R["grader_renamed"]] == "Graders" and listed[R["loop_not_loop"]] == "#111111"
