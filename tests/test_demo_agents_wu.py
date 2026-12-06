"""5.2 WU: the demo's warm-up feed for the live board (tools/demo_agents.py; docs/briefs/s5-2-wu-warmup-flicker.md).

A restarted backend reads its store from the start: "loading", then "late" with the half-read board until it reaches the
head. The probe (docs/briefs/s5-2-wu-report.md) recorded that board's shape: an old run shown working (its end not read
yet), another beside it, an empty board, then real rows in another order with a pill that changes. The demo replays that
shape over its own full answer, one step per call, so the Agents page and its e2e can watch a warm-up. Synthetic data
only: tidy hand-made answers for the rule, then the real demo store and the demo app for the realistic replay.
"""

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from core.agents import api
from tools import demo_agents as da
from tools import demo_server as demo

pytestmark = pytest.mark.timeout(120)


@pytest.fixture(autouse=True)
def _live_restored(monkeypatch):
    """The feed wraps core.agents.api.live for the demo process; here the wrapper is undone after each test, so no other
    test in this worker meets it (a demo app built elsewhere leaves only a pass-through for views with no feed)."""
    monkeypatch.setattr(api, "live", api.live)

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


def node(n: int, pill: str = "working", *, stale: bool = False, children=()) -> dict:
    return {"run_id": f"run-{n}", "pill": pill, "status": pill, "waiting_for": "x" if pill == "waiting" else None,
            "stale": stale, "children": list(children)}


def real_answer() -> dict:
    """A tidy full answer: two board rows (the first with a child), three older runs, a tree, finished and hidden runs."""
    groups = [{"root_run_id": "run-1", "runs": [node(1, "waiting", children=[node(11)])]},
              {"root_run_id": "run-2", "runs": [node(2)]}]
    older = [node(n, "idle", stale=True) for n in (7, 8, 9)]
    return {"store": "ok", "partial": False, "privacy": "off", "generated_at": "t", "warmup": "ready",
            "counts": {"working": 2, "waiting": 1, "idle": 0, "older_idle": 3}, "groups": groups, "older": older,
            "stale_after_s": 21600, "tree": {"nodes": [], "edges": []}, "finished": [node(5)], "finished_total": 1,
            "hidden": [node(6)], "hidden_total": 1}


def board(answer: dict) -> list[tuple[str, str]]:
    return [(r["run_id"], r["pill"]) for g in answer["groups"] for r in g["runs"]]


# --- the rule: each step's shape ----------------------------------------------------------------------------------------
def test_step_0_is_loading_with_nothing_in_it():
    a = da.warmup_answer(real_answer(), 0)
    assert (a["warmup"], a["partial"]) == ("loading", True)
    assert a["groups"] == [] and a["older"] == [] and a["finished"] == [] and a["hidden"] == []
    assert a["counts"] == {"working": 0, "waiting": 0, "idle": 0, "older_idle": 0}


def test_steps_1_and_2_show_older_runs_as_working_phantoms_and_grow():
    one, two = (da.warmup_answer(real_answer(), s) for s in (1, 2))
    assert board(one) == [("run-7", "working")]
    assert board(two) == [("run-7", "working"), ("run-8", "working")]  # the first step's row is kept: it grows
    phantom = two["groups"][0]["runs"][0]
    assert phantom["stale"] is False and phantom["children"] == [] and phantom["waiting_for"] is None
    assert [r["run_id"] for r in two["older"]] == ["run-9"]  # a run shown on the board is not also in Older
    assert two["counts"] == {"working": 2, "waiting": 0, "idle": 0, "older_idle": 1}


def test_step_3_is_an_empty_board():
    a = da.warmup_answer(real_answer(), 3)
    assert a["groups"] == [] and len(a["older"]) == 3
    assert a["counts"]["working"] + a["counts"]["waiting"] + a["counts"]["idle"] == 0


def test_step_4_is_the_real_rows_reversed_with_the_first_ones_pill_changed():
    a = da.warmup_answer(real_answer(), 4)
    assert board(a) == [("run-2", "idle"), ("run-1", "waiting")]  # run-2 was working: changed to idle
    assert a["groups"][0]["runs"][0]["status"] == "idle"
    assert a["counts"] == {"working": 1, "waiting": 1, "idle": 1, "older_idle": 3}  # run-1's child counts as working
    flipped = real_answer()
    flipped["groups"].reverse()  # a first row that is not working is changed to working
    assert board(da.warmup_answer(flipped, 4))[0] == ("run-1", "working")


@pytest.mark.parametrize("step", range(1, da.WARMUP_STEPS))
def test_every_half_read_step_is_late_partial_with_no_tree_and_nothing_finished_or_hidden(step):
    real = real_answer()
    a = da.warmup_answer(real, step)
    assert (a["warmup"], a["partial"]) == ("late", True)
    assert "tree" not in a  # the rows come from the groups
    assert (a["finished"], a["finished_total"], a["hidden"], a["hidden_total"]) == ([], 0, [], 0)
    assert real == real_answer()  # the full answer itself is never changed


def test_a_board_with_no_older_runs_and_no_rows_still_answers():
    empty = {**real_answer(), "groups": [], "older": []}
    for step in range(da.WARMUP_STEPS):
        assert da.warmup_answer(empty, step)["groups"] == []


def test_the_feed_is_off_until_started_steps_once_per_advance_and_is_off_after_the_last():
    feed = da.WarmupFeed()
    real = real_answer()
    assert feed.answer(real) is real and feed.advance() is None  # off: advancing does not start it
    assert feed.start() == 0 and feed.answer(real)["warmup"] == "loading"
    steps = [feed.advance() for _ in range(da.WARMUP_STEPS)]
    assert steps == [*range(1, da.WARMUP_STEPS), None]
    assert feed.answer(real) is real
    feed.start()
    feed.stop()
    assert feed.step is None and feed.answer(real) is real


# --- the realistic replay: the real demo store and the demo app --------------------------------------------------------
def view_of(path):
    return api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc, load_agents_settings=da.demo_settings)


def test_on_the_demo_store_the_live_answer_goes_through_the_steps_then_is_the_full_board_again(tmp_path):
    path = da.populate_demo_store(tmp_path / "demo.sqlite3", NOW)
    view, other = view_of(path), view_of(path)
    full = api.live(view, "off", NOW)
    assert not full["partial"] and full["groups"] and full["older"]  # the demo has rows and older runs to replay
    feed = da.install_warmup_feed(view)
    assert api.live(view, "off", NOW) == full  # installed but off: the answer is the real one
    feed.start()
    seen = [api.live(view, "off", NOW)]
    while feed.advance() is not None:
        seen.append(api.live(view, "off", NOW))
    assert [a["warmup"] for a in seen] == ["loading", "late", "late", "late", "late"]
    assert all(a["partial"] for a in seen)
    assert [len(board(a)) for a in seen] == [0, 1, 2, 0, 2]
    real_rows = {r["run_id"] for g in full["groups"] for r in g["runs"]}
    older_rows = {r["run_id"] for r in full["older"]}
    assert {rid for rid, _ in board(seen[2])} <= older_rows  # phantoms: older runs shown live
    assert {rid for rid, _ in board(seen[4])} <= real_rows
    assert api.live(view, "off", NOW) == full  # after the last step: the full answer
    feed.start()
    assert api.live(other, "off", NOW)["partial"] is False  # another view (another demo app) is never fed
    da.install_warmup_feed(view).stop()  # a second install wraps once and replaces the view's feed
    assert getattr(api.live, "wu_feed", False) is True
    assert api.live(view, "off", NOW) == full


def test_the_demo_app_routes_start_step_and_stop_the_feed_and_fire_a_change_notice(tmp_path):
    app = demo.build_app("ok", tmp_path, start_refresher=False)
    view = app.state.agents_view
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        swaps = view.swaps
        assert c.post("/api/demo/agents/warmup").json() == {"ok": True, "step": 0, "steps": da.WARMUP_STEPS}
        assert view.swaps == swaps + 1  # the notices compare it: an open page refetches at once
        assert api.live(view, "off")["warmup"] == "loading"
        for step in range(1, da.WARMUP_STEPS):
            assert c.post("/api/demo/agents/warmup/next").json() == {"ok": True, "step": step, "done": False}
            assert api.live(view, "off")["warmup"] == "late"
        assert c.post("/api/demo/agents/warmup/next").json() == {"ok": True, "step": None, "done": True}
        assert api.live(view, "off")["partial"] is False
        c.post("/api/demo/agents/warmup")
        assert c.post("/api/demo/agents/warmup/stop").json() == {"ok": True}
        assert api.live(view, "off")["warmup"] == "ready"
        assert view.swaps == swaps + 1 + da.WARMUP_STEPS + 2
