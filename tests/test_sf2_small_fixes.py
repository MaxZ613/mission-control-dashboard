"""Stage 5.2 SF2 (docs/briefs/s5-2-sf-small-fixes.md, part SF2): four small core fixes, each replaying the shape of the
friction it came from (shape only: synthetic command lines, ids, numbers and times; never a real transcript or record).

1. SC: a focused pytest run (a folder, a file list, -k, -m, --lf, a node id, -x) is no longer filed as a full suite.
2. S-3 in the collector: the loop goal is masked in the options and pin answers at privacy semi and full.
3. The timeline's active line no longer repeats the live version each time its record changes.
4. Each appearance in the lineage answer carries its run's ordinal, by the A/B pickers' rule, even when the answer is cut.
"""
from __future__ import annotations

import json

import pytest

from core.agents import lineage as lg
from core.agents import loop_wiring as W
from core.agents.adapters import claude_transcript as ct
from loop_wiring_harness import LH

GOAL = "Answer small arithmetic questions correctly"  # the toy loop's own goal (loop template), not user content


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


# --- 1. SC: the run scope -----------------------------------------------------------------------------------------------
VENV = '"C:\\w\\Dash Project\\.venv\\Scripts\\python.exe"'  # a quoted interpreter path holding a space (shape only)

SUITE = [  # the whole suite: only these are "suite"
    "pytest", "pytest -n 6 -q", "pytest tests", "pytest tests/", "pytest ./tests", "pytest ./", "pytest .", "pytest tests\\",
    f"MC_TEST_RECORD=0 {VENV} -m pytest -n 6 -q", f"{VENV} -m pytest -q -p no:cacheprovider --tb=short",
    "python -m pytest -n auto --durations 20 --timeout 120", "pytest -n6 -q -rA", "pytest -q -r fE",
    "pytest -W ignore::DeprecationWarning", "pytest --deselect tests/test_a.py::test_x -n 6",
    "pytest --ignore tests/test_slow.py", "pytest --cov --cov-report=term-missing", "pytest --cov core tests",
    "pytest -n 6 -q 2>&1 | tail -5", "pytest -q > out.txt", "uv run pytest -n 6", "timeout 600 pytest -q",
    "pytest -o cache_dir=x -c pytest.ini", "py -3 -m pytest -q", "pytest C:\\w\\proj\\tests",
    'bash -c "pytest -n 6 -q"', "pytest -vv -s -l", "pytest --max-worker-restart 0 -n 6", "pytest --verbosity 2",
    "pytest --cov-context test --cov core",
]
FOCUSED = [  # the brief's shapes, tidy and in the untidy forms they come in
    "pytest tests/agents", "pytest tests\\agents\\", "pytest core", "pytest tests/test_a.py tests/test_b.py",
    f"{VENV} -m pytest tests/test_eta.py tests/test_sf2_small_fixes.py -q",
    "pytest -k eta", "pytest -keta -q", "pytest -m live", "python -m pytest -m live", "pytest -mslow",
    "pytest --lf", "pytest --last-failed -n 6", "pytest --sw", "pytest --stepwise", "pytest -x", "pytest -xq",
    "pytest -qx", "pytest -vxs", "pytest --exitfirst", "pytest --maxfail=1", "pytest --maxfail 2",
    "pytest --co -q", "pytest --collect-only", "pytest tests/test_a.py::test_one", "pytest test_a.py::Cls::test",
    f"MC_TEST_RECORD=0 {VENV} -m pytest -n 6 -q tests/test_a.py", "pytest -n 6 tests/agents -q 2>&1 | tail -3",
    "pytest --timeout 60 -x tests", "pytest --some-plugin-option value",  # an unknown option's value: not full
    'bash -c "pytest tests/agents"', "pytest --lf -q; pytest tests/test_b.py -x && pytest -k a",
    "pytest --cov -x", "pytest --cov --lf", "pytest --tb -x",  # an optional value never swallows an option
]


@pytest.mark.parametrize("command", SUITE)
def test_a_run_over_the_whole_suite_is_suite(command):
    assert ct.classify_scope(command) == ct.SCOPE_SUITE


@pytest.mark.parametrize("command", FOCUSED)
def test_a_focused_pytest_run_is_never_filed_as_the_full_suite(command):
    assert ct.classify_command(command) == ct.TEST_LABEL  # still a test run
    assert ct.classify_scope(command) == ct.SCOPE_FOCUSED


def test_a_line_with_one_full_run_among_focused_ones_is_still_a_suite():
    assert ct.classify_scope("pytest -n 6 -q; pytest tests/test_a.py") == ct.SCOPE_SUITE
    assert ct.classify_scope("pytest --lf && pytest -n 6") == ct.SCOPE_SUITE


def test_other_runners_keep_their_rule():
    assert ct.classify_scope("pnpm verify") == ct.SCOPE_SUITE
    assert ct.classify_scope("npx playwright test -c e2e/playwright.config.ts") == ct.SCOPE_SUITE
    assert ct.classify_scope("pnpm exec vitest run src/x.test.tsx") == ct.SCOPE_FOCUSED
    assert ct.classify_scope("python tools/mutation_check.py --prefix sf2: -- tests/x.py") == ct.SCOPE_UNTIMED


def test_the_adapter_version_says_the_rule_changed():
    assert ct.ADAPTER_VERSION == "1.17.0"


# --- 2. S-3 in the collector: the goal in the options and pin answers ---------------------------------------------------
@pytest.mark.parametrize("privacy", ["off", "semi", "full"])
def test_the_options_and_pin_answers_show_the_goal_only_at_privacy_off(tmp_path, privacy):
    h = LH(tmp_path)
    options = h.wiring.options({"privacy": privacy})
    pin = h.wiring.pin({"repo": h.repo_id, "privacy": privacy})
    shown = GOAL if privacy == "off" else None
    assert [r["goal"] for r in options["repos"]] == [shown]
    assert pin["loop"]["goal"] == shown
    assert options["repos"][0]["name"] == "toy-arithmetic" and pin["loop"]["noun_plural"] == "questions"  # labels stay
    assert (GOAL in json.dumps(options) + json.dumps(pin)) == (privacy == "off")


def test_a_request_without_a_privacy_level_gets_the_masked_goal(tmp_path):
    h = LH(tmp_path)
    assert h.wiring.options({})["repos"][0]["goal"] is None
    assert h.wiring.pin({"repo": h.repo_id})["loop"]["goal"] is None


# --- shared synthetic lineage records ------------------------------------------------------------------------------------
REPO = "h:" + "c" * 16
RUNS = ["r" * 31 + str(i) for i in range(4)]  # shape only; never served beyond the record's own run ids


def vid(n: int) -> str:
    return f"{n:040x}:{n:064x}"


def app(run, number, at, *, status="candidate", cost=0.1) -> dict:
    return {"run_id": run, "number": number, "proposed_at": at, "status": status, "cost_usd": cost,
            "decided_at": None, "scores": {"train": None, "dev": 0.5, "holdout": None}, "loop_version_id": None}


def entry(n: int, seq: int, state: str, apps: list) -> dict:
    return {"id": vid(n), "commit": f"{n:040x}", "tree_hash": f"{n:064x}", "rules_id": None, "made_from": None,
            "parent_id": None, "state": state, "decision": None, "was_active": state == "active", "edit": None,
            "first_seen": 1.0, "source": "run", "kind": None, "appearances": apps, "created_seq": seq}


def realistic_store() -> lg.Store:
    """Four runs, numbered from 1 each before D1 (overlapping numbers), started on days 3, 1, 5 and (migrated, no times)
    never; run 0's ids sort after run 1's but it started later; one version tried in two runs; a not-recorded run."""
    day = 86400.0
    store = lg.Store()
    rows = [
        (1, RUNS[1], [(1, 1 * day), (2, 1 * day + 60), (3, 1 * day + 120)]),  # run 1: started day 1
        (2, RUNS[0], [(1, 3 * day), (2, 3 * day + 60)]),  # run 0: started day 3
        (3, RUNS[2], [(1, 5 * day), (2, 5 * day + 30), (3, 5 * day + 90), (4, 5 * day + 99)]),  # run 2: day 5
        (4, RUNS[3], [(1, None), (2, None)]),  # run 3: migrated, no recorded times
    ]
    seq, n = 0, 0
    for _order, run, items in rows:
        for number, at in items:
            n += 1
            store.entries[vid(n)] = entry(n, seq, "rejected", [app(run, number, at)])
            seq += 1
    store.entries[vid(1)]["appearances"].append(app(RUNS[2], 5, 5 * day + 200, status="start"))  # tried again later
    n += 1
    store.entries[vid(n)] = entry(n, seq, "candidate", [app(lg.NOT_RECORDED, 9, None)])
    return store


def serve(h: LH, store: lg.Store, monkeypatch) -> None:
    """Serve `store` as REPO's lineage (its file present, so the routes know the repo)."""
    folder = h.wiring._lineage_dir()
    folder.mkdir(parents=True, exist_ok=True)
    h.wiring._lineage_path(REPO).write_bytes(b"")
    monkeypatch.setattr(h.wiring, "_lineage_store", lambda repo_id: store if repo_id == REPO else None)


# --- 3. the timeline's active line ---------------------------------------------------------------------------------------
def test_the_active_line_drops_a_repeated_live_version_but_keeps_a_return(tmp_path, monkeypatch):
    store = realistic_store()
    a, b = vid(1), vid(5)
    store.entries[a]["state"] = "active"

    def live(at, vid_):
        store.events.append(("state.changed", at, {"id": vid_, "state": "active", "decision": "user"}))

    # live A, A's record changes twice (a repeat each time), B goes live, B repeats, A is put back, then other noise
    live(100.0, a)
    live(110.0, a)
    store.events.append(("appearance.added", 115.0, {"id": a}))
    live(120.0, a)
    live(200.0, b)
    store.events.append(("state.changed", 201.0, {"id": a, "state": "retired", "decision": "superseded"}))
    live(210.0, b)
    live(300.0, a)
    h = LH(tmp_path)
    serve(h, store, monkeypatch)
    loop = next(x for x in h.wiring.timeline({"privacy": "full"})["loops"] if x["repo"] == REPO)
    assert [(p["id"], p["at"]) for p in loop["active_line"]] == [(a, 100.0), (b, 200.0), (a, 300.0)]
    assert [p["number"] for p in loop["active_line"]] == [1, 2, 1]  # A's first number (two runs: 1 and 5), B's 2


def test_a_version_that_left_live_with_no_successor_and_came_back_is_a_new_point(tmp_path, monkeypatch):
    store = realistic_store()
    a = vid(2)
    store.events += [("state.changed", 10.0, {"id": a, "state": "active", "decision": "user"}),
                     ("state.changed", 20.0, {"id": a, "state": "retired", "decision": "user"}),
                     ("state.changed", 30.0, {"id": a, "state": "active", "decision": "user"}),
                     ("state.changed", 31.0, {"id": a, "state": "active", "decision": "user"})]
    h = LH(tmp_path)
    serve(h, store, monkeypatch)
    loop = next(x for x in h.wiring.timeline({"privacy": "full"})["loops"] if x["repo"] == REPO)
    assert [p["at"] for p in loop["active_line"]] == [10.0, 30.0]


def test_a_single_live_version_is_one_point(tmp_path, monkeypatch):
    store = realistic_store()
    store.events.append(("state.changed", 50.0, {"id": vid(2), "state": "active", "decision": "gate"}))
    h = LH(tmp_path)
    serve(h, store, monkeypatch)
    loop = next(x for x in h.wiring.timeline({"privacy": "full"})["loops"] if x["repo"] == REPO)
    assert loop["active_line"] == [{"id": vid(2), "number": 2, "at": 50.0}]


# --- 4. run_ordinal in the lineage answer -------------------------------------------------------------------------------
def ordinals_of(answer: dict) -> dict:
    return {(a["run_id"], a["number"]): a["run_ordinal"] for e in answer["entries"] for a in e["appearances"]}


def test_each_appearance_carries_its_runs_ordinal_by_start_time_and_untimed_runs_get_none(tmp_path, monkeypatch):
    h = LH(tmp_path)
    serve(h, realistic_store(), monkeypatch)
    got = ordinals_of(h.wiring.lineage({"repo": REPO, "privacy": "full"}))
    assert {got[(RUNS[1], n)] for n in (1, 2, 3)} == {1}  # started day 1 (its id sorts after run 0's)
    assert {got[(RUNS[0], n)] for n in (1, 2)} == {2}
    assert {got[(RUNS[2], n)] for n in (1, 2, 3, 4, 5)} == {3}  # its later try of version 1 too
    assert got[(RUNS[3], 1)] is None and got[(RUNS[3], 2)] is None  # no recorded time: no number
    assert got[(lg.NOT_RECORDED, 9)] is None


def test_the_ordinals_agree_with_the_ab_pickers(tmp_path, monkeypatch):
    store = realistic_store()
    h = LH(tmp_path)
    serve(h, store, monkeypatch)
    answer = h.wiring.lineage({"repo": REPO, "privacy": "full"})
    entries = sorted(store.entries.values(), key=lambda e: e["created_seq"], reverse=True)
    picks = {o["id"]: o["run"] for o in W.ab_options(entries, {e["id"]: h.wiring._number_of(e) for e in entries})}
    checked = 0
    for e in answer["entries"]:
        own = [a for a in e["appearances"] if a["number"] == e["number"] and a["run_ordinal"] is not None]
        if own and e["id"] in picks:
            assert min(a["run_ordinal"] for a in own) == picks[e["id"]], e["id"]
            checked += 1
    assert checked == 9  # every version of a timed run
    # the one known difference (reported to the planner): an untimed run gets no ordinal here, as on the page
    # (words.ts runOrdinals), while the pickers still list it after the timed runs
    untimed = [e["id"] for e in answer["entries"] if all(a["run_id"] == RUNS[3] for a in e["appearances"])]
    assert [picks[i] for i in untimed] == [4, 4]
    assert all(a["run_ordinal"] is None for e in answer["entries"] if e["id"] in untimed for a in e["appearances"])


def test_a_cut_answer_numbers_runs_from_the_whole_record(tmp_path, monkeypatch):
    """The oldest run's versions fall outside a cut answer: the runs left keep their numbers (2 and 3), never 1 and 2."""
    monkeypatch.setattr(W, "LINEAGE_ANSWER_ENTRIES", 9)
    h = LH(tmp_path)
    serve(h, realistic_store(), monkeypatch)
    answer = h.wiring.lineage({"repo": REPO, "privacy": "full"})
    assert answer["truncated"] == 3
    got = ordinals_of(answer)
    assert not any(run == RUNS[1] for run, _n in got)  # the oldest run's versions are all cut
    assert {got[(RUNS[0], n)] for n in (1, 2)} == {2} and {got[(RUNS[2], n)] for n in (1, 2, 3, 4)} == {3}


def test_entry_view_without_ordinals_gives_none_and_keeps_its_other_keys():
    e = realistic_store().entries[vid(1)]
    view = lg.entry_view(e)
    assert [a["run_ordinal"] for a in view["appearances"]] == [None, None]
    assert view["appearances"][0]["sim"] is None and view["appearances_total"] == 2
    assert "run_ordinal" not in e["appearances"][0]  # the record itself is not changed
    view = lg.entry_view(e, {RUNS[1]: 4})
    assert [a["run_ordinal"] for a in view["appearances"]] == [4, None]


def test_timed_run_ordinals_matches_the_pickers_numbers_for_timed_runs():
    entries = list(realistic_store().entries.values())
    starts, ordinal = W._run_order(entries)
    timed = W.timed_run_ordinals(entries)
    assert timed == {RUNS[1]: 1, RUNS[0]: 2, RUNS[2]: 3}
    assert ordinal[RUNS[3]] == 4 and starts[RUNS[3]] == float("inf")  # the pickers still list it, after the timed runs
