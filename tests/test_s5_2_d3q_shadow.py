"""5.2 D3q (docs/briefs/s5-2-d3q-shadow-dashboard.md): the dashboard side of the calendar shadow.

- M1: a shadow is offered only when the pinned grader's `immutable/shadow/manifest.json` counts enough fresh days for
  the next batch; otherwise the card says "not enough fresh days", and nothing is started, written or spent.
- The loop's `shadow` block may carry its own `margin`, used in place of the default.
- L3: used batches are keyed on the days (the git tree id of immutable/shadow/ at the pin), not on the pin; a line from
  before D3q (only its pin_hash) is read through that pin's tree when it can be read, else for its pin.
- L2: a killed shadow eval is charged its running cost plus the calls in flight; with no count of them, the running
  cost, said as "about".

The wiring runs on tests/shadow_fixture.py's synthetic loop (no model, no cost, no real loop repo).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.agents import launcher
from core.agents import lineage as lg
from core.agents import loop_gates as G
from core.agents import loop_runner as lr
from core.agents import loop_wiring as W
from core.agents import loops
from core.agents.loops import LoopError
from loop_wiring_harness import add_rule, commit
from shadow_fixture import manifest

pytestmark = pytest.mark.timeout(900)

C1, C2, C3 = "1" * 40, "2" * 40, "3" * 40
T1, T2, T3 = "a" * 64, "b" * 64, "c" * 64
V1, V2, V3 = f"{C1}:{T1}", f"{C2}:{T2}", f"{C3}:{T3}"
PIN_A, PIN_B, PIN_C = "d" * 64, "e" * 64, "f" * 64
TREE_X, TREE_Y = "7" * 40, "8" * 40
NOW = 1_800_000_000.0
PER_ITEM = lr.EVAL_ITEM_USD["haiku"]  # the toy loop's eval model


# --- M1: the manifest ---------------------------------------------------------------------------------------------------
def test_the_manifest_gives_its_day_count_only_when_it_is_exactly_format_1_and_a_whole_count():
    assert loops.shadow_manifest_days(manifest(60).encode()) == 60
    assert loops.shadow_manifest_days(b'{"days": 0, "format": 1}') == 0
    for bad in (None, b"", b"not json", b"[1, 60]", b'{"format": 1}', b'{"days": 60}',
                b'{"format": 1, "days": 60, "extra": 1}', b'{"format": 2, "days": 60}', b'{"format": true, "days": 60}',
                b'{"format": 1.0, "days": 60}', b'{"format": 1, "days": -1}', b'{"format": 1, "days": 6.0}',
                b'{"format": 1, "days": true}', b'{"format": 1, "days": "60"}', b"\xff\xfe",
                b'{"format": 1, "days": 60}' + b" " * loops.SHADOW_MANIFEST_MAX):
        assert loops.shadow_manifest_days(bad) is None, bad


# --- the per-loop margin ------------------------------------------------------------------------------------------------
def toy_doc(tmp_path) -> dict:
    from loop_wiring_harness import from_template
    from tools import new_loop
    loop = tmp_path / "loop"
    from_template(loop, "loop", lambda target, _env: new_loop.new_loop(target))
    return json.loads((loop / "loop.json").read_text(encoding="utf-8"))


def test_the_shadow_block_takes_an_optional_margin_within_its_bounds_and_nothing_else(tmp_path):
    doc = toy_doc(tmp_path)
    plain = loops.parse_loop_spec(json.dumps({**doc, "shadow": {"items": 40, "batches": 3}}).encode())
    assert (plain.shadow, plain.shadow_margin) == ((40, 3), None)  # absent: the default margin is used
    for margin in (0.01, 0.05, 0.5, 1 / 3):
        spec = loops.parse_loop_spec(json.dumps({**doc, "shadow": {"items": 40, "batches": 3, "margin": margin}}).encode())
        assert (spec.shadow, spec.shadow_margin) == ((40, 3), margin)
    assert loops.parse_loop_spec(json.dumps(doc).encode()).shadow_margin is None
    for bad in (0.0099, 0.51, 0, -0.05, "0.05", True, None, [0.05]):
        with pytest.raises(LoopError) as caught:
            loops.parse_loop_spec(json.dumps({**doc, "shadow": {"items": 40, "batches": 3, "margin": bad}}).encode())
        assert "{items, batches, margin}" in str(caught.value)
    for bad in ({"items": 40, "batches": 3, "margin": 0.05, "seed": 1}, {"items": 40, "margin": 0.05},
                {"margin": 0.05}):
        with pytest.raises(LoopError) as caught:
            loops.parse_loop_spec(json.dumps({**doc, "shadow": bad}).encode())
        assert "not {items, batches} or {items, batches, margin}" in str(caught.value)
    with pytest.raises(LoopError):  # a NaN margin (Python's json writes it) is no number in range
        loops.parse_loop_spec(json.dumps({**doc, "shadow": {"items": 40, "batches": 3, "margin": float("nan")}}).encode())


def test_the_card_names_the_margin_a_possible_shadow_would_use():
    plan = {"items": 55, "noun": "days", "margin": 0.05}
    text, recommend = W.golive_words(3, 2, None, plan, None, "days")
    assert recommend == "shadow" and "on 55 new days (margin 0.05)" in text
    text, _r = W.golive_words(3, 2, None, {**plan, "margin": 0.03}, None, "days")
    assert "(margin 0.03)" in text


# --- L3: batches keyed on the days --------------------------------------------------------------------------------------
def created(vid: str) -> tuple:
    c, t = vid.split(":")
    return ("entry.created", NOW, {"id": vid, "commit": c, "tree_hash": t, "rules_id": t, "made_from": None,
                                   "parent_id": None, "source": "run", "state": "approved", "decision": "user",
                                   "was_active": False, "edit": None, "first_seen": NOW})


def numbers(verdict: str = "running", **over) -> dict:
    n = {"pin_hash": PIN_A, "batch": 1, "items": 40, "needed": 12, "margin": 0.03, "cost_cap_usd": 2.0,
         "spent_usd": 0.0, "verdict": verdict, "mean_diff": None, "lower": None}
    n.update(over)
    return n


def shadow_pair(vid: str, **over) -> list:
    return [("promotion", NOW, {"action": "shadow_started", "id": vid, "active": V1, "purpose": "mc-shadow-v1",
                                "shadow": numbers(**over)}),
            ("promotion", NOW, {"action": "shadow_ended", "id": vid, "active": V1, "purpose": None,
                                "shadow": numbers("ended_early", **over)})]


def fold(events) -> lg.Store:
    return lg.fold(lg.encode_events(events)[0])


BASE = [created(V1), created(V2), created(V3), ("promotion", NOW, {"action": "go_live", "id": V1, "active": None,
                                                                    "purpose": "mc-golive-v1", "shadow": None})]


def test_used_batches_follow_the_days_tree_across_pins_and_new_days_start_at_one():
    store = fold(BASE + shadow_pair(V2, batch=1, tree=TREE_X) + shadow_pair(V2, batch=2, pin_hash=PIN_B, tree=TREE_X))
    # a re-pin (PIN_C) that left the days (TREE_X) as they were keeps both batches; new days (TREE_Y) start afresh
    assert lg.shadow_batches(store, PIN_C, TREE_X) == {1, 2}
    assert lg.shadow_batches(store, PIN_A, TREE_Y) == set()
    # a caller with no tree (before D3q) still reads them per pin
    assert lg.shadow_batches(store, PIN_A) == {1} and lg.shadow_batches(store, PIN_B) == {2}


def test_a_line_from_before_d3q_counts_through_its_pins_tree_and_else_for_its_pin():
    store = fold(BASE + shadow_pair(V2, batch=1) + shadow_pair(V2, batch=2, pin_hash=PIN_B))  # no tree: old lines
    trees = {PIN_A: TREE_X, PIN_B: TREE_Y}
    asked: list = []

    def tree_of(pin_hash):
        asked.append(pin_hash)
        return trees.get(pin_hash)

    # read through each old pin's tree: only PIN_A's line is on the days TREE_X, whatever the pin now
    assert lg.shadow_batches(store, PIN_C, TREE_X, tree_of) == {1}
    assert lg.shadow_batches(store, PIN_C, TREE_Y, tree_of) == {2}
    assert sorted(set(asked)) == [PIN_A, PIN_B] and len(asked) == 4  # each old pin looked up once per call
    # a tree that can't be read: the line counts for its own pin only
    assert lg.shadow_batches(store, PIN_A, TREE_Y, lambda _k: None) == {1}
    assert lg.shadow_batches(store, PIN_C, TREE_Y, lambda _k: None) == set()
    assert lg.shadow_batches(store, PIN_A, TREE_Y) == {1}  # (no lookup given: the same)
    # a known old tree wins over the pin: PIN_A's line was on TREE_X, so it is not used on TREE_Y even under PIN_A
    assert lg.shadow_batches(store, PIN_A, TREE_Y, tree_of) == {2}


def test_the_archive_header_keeps_the_highest_batch_per_days_tree_and_per_old_pin():
    store = fold(BASE + shadow_pair(V2, batch=1) + shadow_pair(V2, batch=2, tree=TREE_X)
                 + shadow_pair(V2, batch=3, tree=TREE_X))
    _archive, live = lg.compact(store, [V2], "0123456789abcdef.archive-1.jsonl", NOW)
    again = lg.fold(live)
    assert V2 not in again.entries
    assert (again.archived_trees, again.archived_batches) == ({TREE_X: 3}, {PIN_A: 1})
    assert lg.shadow_batches(again, PIN_B, TREE_X) == {3}  # the next batch on these days is 4
    assert lg.shadow_batches(again, PIN_B, TREE_Y, lambda k: TREE_Y if k == PIN_A else None) == {1}
    assert lg.shadow_batches(again, PIN_B, TREE_Y, lambda k: None) == set()
    assert lg.shadow_batches(again, PIN_A, TREE_Y, lambda k: None) == {1}
    # archived again: the header carries both maps on
    _a, live2 = lg.compact(again, [V3], "0123456789abcdef.archive-2.jsonl", NOW)
    assert (lg.fold(live2).archived_trees, lg.fold(live2).archived_batches) == ({TREE_X: 3}, {PIN_A: 1})
    # a header with a malformed tree map refuses the file
    for bad in ({TREE_X: 0}, {"x": 1}, {TREE_X: "2"}, [TREE_X], {"g" * 40: 1}):
        doc = json.loads(live.split(b"\n")[0])
        doc["data"]["shadow_trees"] = bad
        with pytest.raises(lg.LineageError):
            lg.fold(lg.encode_events([("archived", NOW, doc["data"])])[0])


def test_a_shadow_line_takes_a_tree_id_and_an_about_flag_and_nothing_else():
    fold(BASE + shadow_pair(V2, tree=TREE_X, spent_about=True))
    fold(BASE + shadow_pair(V2, tree="9" * 64))  # a sha256 repository's tree id
    for over in ({"tree": "x" * 40}, {"tree": None}, {"tree": TREE_X[:39]}, {"spent_about": False},
                 {"spent_about": 1}, {"seed": 3}):
        with pytest.raises(lg.LineageError):
            fold(BASE + shadow_pair(V2, **over))


# --- L2: the calls in flight --------------------------------------------------------------------------------------------
def test_calls_in_flight_are_started_minus_finished_only_when_the_file_says_both(tmp_path):
    out = tmp_path / "out.json"
    assert W.calls_in_flight(out) is None and W.calls_in_flight(None) is None  # no file yet
    cases = [({"cost_usd": 0.1, "model_calls": 10, "model_calls_started": 13}, 3),
             ({"model_calls": 10, "model_calls_started": 10}, 0),
             ({"cost_usd": 0.1, "model_calls": 10}, None),  # the calendar grader today: finished calls only
             ({"model_calls_started": 4}, None), ({"model_calls": 10, "model_calls_started": 9}, None),
             ({"model_calls": -1, "model_calls_started": 2}, None), ({"model_calls": 1, "model_calls_started": 2.0}, None),
             ({"model_calls": True, "model_calls_started": 2}, None), ([1, 2], None)]
    for doc, want in cases:
        out.write_text(json.dumps(doc), encoding="utf-8")
        assert W.calls_in_flight(out) == want, doc
    out.write_text("{not json", encoding="utf-8")
    assert W.calls_in_flight(out) is None


# --- the wiring ---------------------------------------------------------------------------------------------------------
def refused(fn, *args):
    with pytest.raises(launcher.LaunchError) as caught:
        fn(*args)
    return caught.value


def record(h) -> lg.Store:
    """The repo's lineage as written on disk, folded again (what a restart reads)."""
    return lg.fold(h.wiring._lineage_path(h.repo_id).read_bytes())


def tick(h, n: int = 6) -> None:
    for _ in range(n):
        h.clock.advance(1)
        h.wiring.tick()


def restart(h):
    from loop_wiring_harness import LH
    h.launcher.close()
    return LH(h.tmp, jobs=h.jobs, clock=h.clock)


def vid_of(h, run_id: str, number: int) -> str:
    v = h.run(run_id).runner._version(number)
    return lg.version_id(v["commit"], v["tree_hash"])


def two_versions(tmp_path, **kw):
    """Version 2 live, version 3 approved from a second run on the pin, both runs stopped (as in
    test_s5_2_d3_wiring.two_versions); `kw` goes to shadow_harness (items, batches, days, margin)."""
    from shadow_fixture import shadow_harness
    h = shadow_harness(tmp_path, **kw)
    first = h.start_loop(iterations=1)
    h.drive(first)
    h.approve_and_go_live(first)
    second = h.start_loop(iterations=1, start="pin")
    h.drive(second, propose=add_rule("sub", "mul", "div"))
    h.decide(second)
    h.settle(second)
    return h, vid_of(h, first, 2), vid_of(h, second, 3)


def candidate(h) -> dict:
    (c,) = h.wiring.promotion_view(h.repo_id, "semi")["candidates"]
    return c


def held_shadow(h, v3, running: dict | None = None) -> dict:
    """A shadow started with its first eval held (left running); `running` is then written as its running file."""
    h.jobs.hold_evals = True
    h.promote("shadow", v3)
    tick(h, 2)
    child = h.wiring._shadows[h.repo_id]["child"]
    if running is not None:
        Path(child["out"]).write_text(json.dumps(running), encoding="utf-8")
    return child


def nothing_starts(h, v3) -> None:
    """The card offers no shadow and recommends none, a prepare is refused, and no eval or record line follows."""
    evals, lines = h.jobs.eval_runs, len(record(h).events)
    spawned = len(h.jobs.spawned)
    c = candidate(h)
    assert (c["shadow_possible"], c["no_shadow"], c["recommend"]) == (False, "not_enough_fresh_days", "go_live")
    noun = h.wiring._spec_of(h.repo_id, str(h.loop)).item_noun_plural
    assert f"Not enough fresh {noun} in the frozen grader yet for a shadow test. You can still make the version live with Go live." in c["question"]
    assert "Shadow test first" not in c["question"]
    assert refused(h.prepare_promotion, "shadow", v3).error == "no shadow"
    tick(h, 2)
    assert (h.jobs.eval_runs, len(h.jobs.spawned), len(record(h).events)) == (evals, spawned, lines)
    assert record(h).shadow is None


@pytest.mark.parametrize("days", [None, 39, '{"format": 1, "days": 120, "extra": 1}'],
                         ids=["no_shadow_folder", "below_one_batch", "malformed"])
def test_no_manifest_a_bad_one_or_too_few_days_for_one_batch_offer_no_shadow(tmp_path, days):
    h, _v2, v3 = two_versions(tmp_path, days=days)
    nothing_starts(h, v3)


def test_a_kill_charges_the_calls_in_flight_and_days_for_some_batches_offer_only_those(tmp_path):
    """Items 40 a batch, 120 fresh days: batches 1 to 3 are scorable, batch 4 is not (it needs 160). Batch 1 ends early
    and batch 2 hits the cap, each with calls in flight; batch 3 dies with a restart whose running file has no count of
    calls in flight ("about"). Then the card says there aren't enough fresh days, and nothing more is started."""
    h, v2, v3 = two_versions(tmp_path, batches=4, days=120, margin=0.05)
    # git can't answer now: said as an unreadable pin (not as missing days), and asked again next time
    real_git = h.wiring.loop_git
    h.wiring._fresh.clear()
    h.wiring.loop_git = lambda repo, argv, **kw: (type("Failed", (), {"code": 128, "complete": True, "refusal": None,
                                                                      "out": b""})()
                                                  if "cat-file" in argv else real_git(repo, argv, **kw))
    c = candidate(h)
    assert (c["shadow_possible"], c["no_shadow"]) == (False, "no_pin")
    h.wiring.loop_git = real_git
    c = candidate(h)
    assert (c["shadow_possible"], c["recommend"]) == (True, "shadow") and "(margin 0.05)" in c["question"]
    p = h.prepare_promotion("shadow", v3)
    assert any("by more than 0.050" in line for line in p["summary"].split("\n"))
    plan = h.wiring._promotions[p["prepare_id"]].values["plan"]
    assert (plan["margin"], plan["batch"], plan["days"]) == (0.05, 1, 120)
    assert plan["needed"] == G.shadow_items_needed(G.ShadowNoise(*plan["noise"]), 0.05)
    # batch 1, ended early with 3 calls in flight: running cost + 3 x the cost per item, exact
    held_shadow(h, v3, {"cost_usd": 0.1, "model_calls": 10, "model_calls_started": 13})
    assert h.wiring.shadow_stop({"repo": h.repo_id})["status"] == "ended_early"
    r = record(h).shadow_results[v3]
    assert (r["verdict"], r["batch"], r["margin"]) == ("ended_early", 1, 0.05)
    assert r["spent_usd"] == pytest.approx(0.1 + 3 * PER_ITEM) and "spent_about" not in r
    # batch 2, stopped at the cap with 2 calls in flight: those count too
    child = held_shadow(h, v3, {"cost_usd": 2.5, "model_calls": 10, "model_calls_started": 12})
    tick(h, 3)
    r = record(h).shadow_results[v3]
    assert (r["verdict"], r["batch"]) == ("over_cap", 2) and h.jobs.terminated
    assert r["spent_usd"] == pytest.approx(2.5 + 2 * PER_ITEM) and "spent_about" not in r
    assert child["killed"] == "cap"
    # batch 3, lost with a restart: its running file says only the calls finished, so the running cost, "about"
    held_shadow(h, v3, {"cost_usd": 0.05, "model_calls": 5})
    h.jobs.hold_evals = False
    h2 = restart(h)
    r = record(h2).shadow_results[v3]
    assert (r["verdict"], r["batch"], r["spent_usd"], r["spent_about"]) == ("failed", 3, 0.05, True)
    summary = h2.prepare_promotion("go_live", v3)["summary"].split("\n")
    assert any(line.startswith("Shadow test: failed") and line.endswith("spent about $0.05") for line in summary)
    # batch 4 needs 160 fresh days: no shadow, no batch used, nothing spent
    tree = r["tree"]
    assert lg.shadow_batches(record(h2), r["pin_hash"], tree) == {1, 2, 3}
    nothing_starts(h2, v3)
    assert record(h2).active == v2


def test_a_kill_is_never_charged_less_than_the_last_running_cost_and_a_restart_counts_calls_in_flight(tmp_path):
    h, _v2, v3 = two_versions(tmp_path, batches=5)
    child = held_shadow(h, v3)  # nothing written yet: the time estimate (one item a second)
    elapsed = h.clock.mono() - child["started_mono"]
    h.wiring.shadow_stop({"repo": h.repo_id})
    r = record(h).shadow_results[v3]
    assert r["spent_usd"] == pytest.approx(elapsed / W.SHADOW_ITEM_S * PER_ITEM) and r["spent_usd"] > 0
    assert r["spent_about"] is True
    # a file with finished calls only: the running cost read, "about"
    held_shadow(h, v3, {"cost_usd": 0.07, "model_calls": 7})
    h.wiring.shadow_stop({"repo": h.repo_id})
    r = record(h).shadow_results[v3]
    assert (r["batch"], r["spent_usd"], r["spent_about"]) == (2, 0.07, True)
    # the running cost read last stands even when the file is gone by the kill (a grader's failure removes it)
    child = held_shadow(h, v3, {"cost_usd": 0.3, "model_calls": 30, "model_calls_started": 31})
    tick(h, 1)
    Path(child["out"]).unlink()
    h.wiring.shadow_stop({"repo": h.repo_id})
    r = record(h).shadow_results[v3]
    assert r["batch"] == 3 and r["spent_usd"] >= 0.3 and r["spent_about"] is True
    # a restart: the running file left in the shadow's folder counts, calls in flight too (exact)
    held_shadow(h, v3, {"cost_usd": 0.2, "model_calls": 20, "model_calls_started": 24})
    h.jobs.hold_evals = False
    h2 = restart(h)
    r = record(h2).shadow_results[v3]
    assert (r["verdict"], r["batch"]) == ("failed", 4) and "spent_about" not in r
    assert r["spent_usd"] == pytest.approx(0.2 + 4 * PER_ITEM)
    assert not h2.wiring._shadow_dir(h2.repo_id).exists()  # read once, then deleted
    # a restart during the second eval: the first eval's spend (memory only) counts too
    h2.promote("shadow", v3)
    for _ in range(6):  # the first eval runs and is read; the second is spawned and held
        if h2.wiring._shadows[h2.repo_id]["step"] == 1 and h2.wiring._shadows[h2.repo_id]["child"] is not None:
            break
        h2.jobs.hold_evals = h2.wiring._shadows[h2.repo_id]["child"] is not None  # (the first one already ran)
        tick(h2, 1)
    sh = h2.wiring._shadows[h2.repo_id]
    assert sh["step"] == 1 and sh["child"] is not None and sh["spent"] == pytest.approx(0.01)  # the fixture's cost
    Path(sh["child"]["out"]).write_text(json.dumps({"cost_usd": 0.03, "model_calls": 3, "model_calls_started": 4}),
                                        encoding="utf-8")
    h2.jobs.hold_evals = False
    h3 = restart(h2)
    r = record(h3).shadow_results[v3]
    assert (r["verdict"], r["batch"]) == ("failed", 5) and "spent_about" not in r
    assert r["spent_usd"] == pytest.approx(0.01 + 0.03 + PER_ITEM)


def test_a_re_pin_that_keeps_the_days_keeps_the_used_batches_and_new_days_start_at_one(tmp_path):
    h, v2, v3 = two_versions(tmp_path, batches=5)
    pin_hash = h.run(next(iter(h.wiring.runs))).meta["pin_hash"]
    # batch 1, on the days the pin has (its line names their tree)
    held_shadow(h, v3)
    h.wiring.shadow_stop({"repo": h.repo_id})
    first = record(h).shadow_results[v3]
    tree = first["tree"]
    assert first["batch"] == 1 and first["pin_hash"] == pin_hash
    started = [d["shadow"] for t, _at, d in record(h).events if t == "promotion" and d["action"] == "shadow_started"]
    assert [s["tree"] for s in started] == [tree]  # the start line, the one the batches are read from, names the days
    # batch 2, as a collector from before D3q wrote it: its pin_hash only
    old = {k: v for k, v in first.items() if k not in ("tree", "spent_about")}
    h.wiring._promote_line(h.repo_id, {"action": "shadow_started", "id": v3, "active": v2, "purpose": "mc-shadow-v1",
                                       "shadow": {**old, "batch": 2, "verdict": "running", "spent_usd": 0.0}})
    h.wiring._promote_line(h.repo_id, {"action": "shadow_ended", "id": v3, "active": v2, "purpose": None,
                                       "shadow": {**old, "batch": 2, "verdict": "ended_early"}})
    h.jobs.hold_evals = False

    def re_pin(files: dict, rule: str) -> str:
        commit(h.loop, files, "re-pin")
        run = h.start_loop(iterations=1, start="pin")
        h.drive(run, propose=add_rule(rule))
        h.settle(run)
        return h.run(run).meta["pin_hash"]

    def next_batch() -> str:
        lines = h.prepare_promotion("shadow", v3)["summary"].split("\n")
        return next(line for line in lines if line.startswith("Fresh items:"))

    # a re-pin that changes the grader but not its shadow folder: both batches stay used, batch 3 is next
    eval_base = (h.loop / "immutable" / "eval_base.py").read_text(encoding="utf-8")
    second_hash = re_pin({"immutable/eval_base.py": eval_base + "\n# re-pinned: the days are unchanged\n"}, "sub")
    assert second_hash != pin_hash
    assert ", batch 3 under grader pin" in next_batch()
    # new days (a new shadow tree): batch 1 again
    re_pin({"immutable/shadow/manifest.json": manifest(400)}, "mul")
    assert ", batch 1 under grader pin" in next_batch()
    assert lg.shadow_batches(record(h), pin_hash, tree) == {1, 2}


