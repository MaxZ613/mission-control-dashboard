"""Stage 5.1 C6: the loop fixtures (tools/gen_loop_fixtures.py) and the demo server's loop routes (tools/demo_loops.py).

The fixtures are made by the real loop runner; these tests make sure the committed file is what the generator makes
today (no drift), that it speaks plain words (plan section 8: never the split code names), and that the demo routes
serve it signed, rebase the feed times, carry a decision or a stop through prepare and commit, and win over any real
loop route on the same path.
"""

import copy
import json
import re
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import api  # noqa: E402
from tools import demo_loops as dl  # noqa: E402
from tools import gen_loop_fixtures as gen  # noqa: E402

BANNED = re.compile(r"\b(train|dev|holdout)\b", re.IGNORECASE)
KEYS = ("setting-up", "mid-loop", "crash-streak", "pending", "superseded", "approved", "repeats",  # RG: repeats
        "outer",  # 5.2 D4: the arithmetic loop (free checks, advice, the rough band)
        "plateau", "stopped-by-you")  # s5-loops-list: older ended calendar runs
DETAIL_ONLY = ("slices",  # 5.2 D5: the sliced loop, a loop page fixture only (never a list row)
               "hygiene")  # 5.2 D6: the worn calendar run with a re-export's segment (likewise)


def signed(client, method, path, body=None, key=api.DEMO_KEY):
    raw = b"" if body is None else json.dumps(body).encode()
    auth = api.sign_api_request(key, method, path, raw)
    headers = {"X-MC-Auth": auth}
    if body is not None:
        headers["Content-Type"] = "application/json"
    response = client.request(method, path, content=raw if body is not None else None, headers=headers)
    response.verified = api.verify_api_response(key, auth, response.status_code, response.content,
                                                response.headers.get("X-MC-Auth-Response"))
    return response


class Clock:
    def __init__(self, now: float):
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture(scope="module")
def fixtures() -> dict:
    return dl.load_fixtures()


@pytest.fixture
def loops(fixtures):
    clock = Clock(1_800_000_000.0)
    app = FastAPI()
    demo = dl.add_loop_routes(app, dl.DemoLoops(copy.deepcopy(fixtures), clock=clock))
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield client, demo, clock


def run_of(fixtures: dict, key: str) -> str:
    return next(rid for rid, entry in fixtures["loops"].items() if entry["key"] == key)


# --- the fixture file -------------------------------------------------------------------------------------------------------
def test_the_fixture_file_is_what_the_generator_makes_today(fixtures):
    assert gen.main(["--check"]) == 0  # the runner and the file agree (exit 1 when stale)
    assert fixtures == json.loads(gen.render(gen.build()))


def test_the_fixtures_cover_every_stage_once_with_a_list_row_each(fixtures):
    assert sorted(entry["key"] for entry in fixtures["loops"].values()) == sorted(KEYS + DETAIL_ONLY)
    ids = [row["run_id"] for row in fixtures["list"]]
    listed = {rid for rid, entry in fixtures["loops"].items() if entry["key"] not in DETAIL_ONLY}
    assert len(ids) == len(set(ids)) and set(ids) == listed  # (the file's keys are sorted)
    statuses = {entry["key"]: entry["detail"]["status"] for entry in fixtures["loops"].values()}
    assert statuses["setting-up"] == "setting_up" and statuses["crash-streak"] == "stopped"
    pending = fixtures["loops"][run_of(fixtures, "pending")]["detail"]
    assert pending["card"] is not None and pending["card"]["status"] == "pending"
    assert fixtures["loops"][run_of(fixtures, "superseded")]["detail"]["superseded"]
    mirrors = {entry["detail"]["ref_mirror"] for entry in fixtures["loops"].values()}
    assert mirrors == {"ok", "differs", "unknown"}


def test_the_older_calendar_runs_ended_by_a_plateau_and_by_the_user(fixtures):
    """s5-loops-list: several runs per task (7 calendar, 2 pipeline), the two added ones ended, listed oldest last."""
    names = [row["name"] for row in fixtures["list"]]
    assert names.count("calendar") == 7 and names.count("pipeline") == 2
    plateau = fixtures["loops"][run_of(fixtures, "plateau")]["detail"]
    user = fixtures["loops"][run_of(fixtures, "stopped-by-you")]["detail"]
    assert (plateau["status"], plateau["stop_reason"], plateau["streaks"]["turndowns"]) == ("stopped", "plateau", 3)
    assert (user["status"], user["stop_reason"]) == ("stopped", "user")
    assert [row["run_id"] for row in fixtures["list"]][-2:] == [plateau["run_id"], user["run_id"]]


def test_older_ended_runs_keep_older_dates_on_the_demo_newest_first(loops, fixtures):
    """s5-loops-list fix round L5: the ended runs share one clock on the demo, so in list order (newest first) each one
    started before the one above it, days ago, and a running run's newest line is still the moment it was made."""
    client, _demo, clock = loops
    ended = [r["run_id"] for r in fixtures["list"] if r["status"] == "stopped"]
    assert len(ended) == 4
    starts = []
    for rid in ended:
        feed = signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()["feed"]
        # 5.2 LX3: the run's own start is its newest Started line (the approved run's feed also holds an earlier run)
        starts.append(next(line["at"] for line in feed if isinstance(line["details"].get("run_id"), str)))
        assert max(line["at"] for line in feed) < clock.now - 12 * 3600  # ended at least half a day ago
    assert starts == sorted(starts, reverse=True)
    rid = run_of(fixtures, "mid-loop")
    feed = signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()["feed"]
    assert max(line["at"] for line in feed) == pytest.approx(clock.now)


def test_the_details_are_the_runner_view_model_plus_meta_and_the_mirror(fixtures):
    fresh = set(gen.lr.view_model(gen.setting_up().sim.runner))  # the runner's view model keys today
    for entry in fixtures["loops"].values():
        detail = entry["detail"]
        # the wiring adds meta, the mirror and (5.2 D6) the look warning to the runner's view model
        assert set(detail) - {"meta", "ref_mirror", "hygiene"} == fresh, entry["key"]
        assert "hygiene" in detail, entry["key"]
        assert set(detail["meta"]) == {"repo", "pin_commit"} and re.fullmatch(r"[0-9a-f]{40}", detail["meta"]["pin_commit"])


def test_no_split_code_names_in_any_fixture_string(fixtures):
    found = []

    def walk(value, path):
        if isinstance(value, dict):
            for key, inner in value.items():
                walk(inner, f"{path}.{key}")
        elif isinstance(value, list):
            for i, inner in enumerate(value):
                walk(inner, f"{path}[{i}]")
        elif isinstance(value, str) and BANNED.search(value):
            found.append(path)

    walk(fixtures, "")
    assert found == []


# --- the demo routes --------------------------------------------------------------------------------------------------------
def test_the_list_and_a_detail_are_signed_and_the_feed_times_follow_the_clock(loops, fixtures):
    client, _demo, clock = loops
    listed = signed(client, "GET", "/api/agents/loops?privacy=off")
    assert listed.status_code == 200 and listed.verified
    assert listed.json() == {"loops": fixtures["list"], "state_note": None}
    rid = run_of(fixtures, "mid-loop")
    entry = fixtures["loops"][rid]
    got = signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off")
    assert got.status_code == 200 and got.verified
    ages = [entry["now"] - line["at"] for line in entry["detail"]["feed"]]
    assert [round(clock.now - line["at"], 3) for line in got.json()["feed"]] == pytest.approx(ages)
    same = {k: v for k, v in got.json().items() if k not in ("feed", "outer")}  # (5.2 D4: the demo adds the record)
    assert same == {k: v for k, v in entry["detail"].items() if k != "feed"}
    assert fixtures["loops"][rid]["detail"]["feed"][0]["at"] == entry["detail"]["feed"][0]["at"]  # the source is untouched


def test_an_unsigned_or_wrongly_signed_request_is_refused_without_a_proof(loops):
    client, _demo, _clock = loops
    assert client.get("/api/agents/loops?privacy=off").status_code == 401
    wrong = signed(client, "GET", "/api/agents/loops?privacy=off", key=b"x" * 32)
    assert wrong.status_code == 401 and "X-MC-Auth-Response" not in wrong.headers
    # the signature covers the query too
    auth = api.sign_api_request(api.DEMO_KEY, "GET", "/api/agents/loops?privacy=off")
    assert client.get("/api/agents/loops?privacy=full", headers={"X-MC-Auth": auth}).status_code == 401


def test_an_unknown_loop_is_a_signed_404_and_the_route_matches_only_run_ids(loops):
    client, _demo, _clock = loops
    got = signed(client, "GET", "/api/agents/loops/00000000-0000-4000-8000-000000000000?privacy=off")
    assert got.status_code == 404 and got.verified and got.json()["detail"]["error"] == "unknown loop"
    # review L-h: a fixed path is never taken for a run id (it reaches no detail route: no signed answer)
    for path in ("/api/agents/loops/options?privacy=off", "/api/agents/loops/no-such-loop?privacy=off"):
        other = signed(client, "GET", path)
        assert other.status_code in (404, 405) and not other.verified


def test_guided_setup_options_pin_prepare_and_commit(loops):
    client, demo, _clock = loops
    options = signed(client, "POST", "/api/agents/loops/options", {"privacy": "off"}).json()
    # s5-loops-list: loop.json's names, as the collector sends them (the Loops list matches a task by name and goal)
    assert [r["name"] for r in options["repos"]] == ["calendar", "pipeline", "notes"]
    assert [r.get("approved") for r in options["repos"]] == [{"commit": "a" * 40, "version": 2, "unseen": 0.68}, None, None]
    assert options["repos"][2]["problem"] and options["loop_wall_s"] == dl.LOOP_WALL_S
    pin = signed(client, "POST", "/api/agents/loops/pin", {"repo": dl.REPO_CAL, "privacy": "off"}).json()
    assert pin["commit"] == dl.PIN_NEW and pin["last_pin"] == dl.PIN_OLD and pin["changed"] == ["immutable/eval.py"]
    first = signed(client, "POST", "/api/agents/loops/pin", {"repo": dl.REPO_PIPE, "privacy": "off"}).json()
    assert first["last_pin"] is None and first["changed"] is None and first["loop"]["runs_candidate_code"] is True
    bad = signed(client, "POST", "/api/agents/loops/pin", {"repo": dl.REPO_CAL, "commit": "3" * 40, "privacy": "off"})
    assert bad.status_code == 400 and bad.verified
    request = {"repo": dl.REPO_CAL, "pin": dl.PIN_NEW, "iterations": 10, "best_of": 1, "cost_cap_usd": 8,
               "plateau": 4, "models": {"proposer": "sonnet", "eval": "haiku"}, "privacy": "off"}
    prepared = signed(client, "POST", "/api/agents/loops/prepare", request)
    assert prepared.status_code == 200 and prepared.verified
    p = prepared.json()
    lines = p["summary"].split("\n")
    assert lines[0].startswith("First step: score the starting version") and "about $0.45" in lines[0]
    assert "(3 times in all on check days, to measure the noise)" in lines[0]  # C9 second review L4: 3 runs, not 4
    assert "Limits: 10 tries, best of 1, cost cap $8.00, stop after 4 versions in a row are rejected by the rules, 4 h" in lines
    assert not BANNED.search(p["summary"])
    assert signed(client, "POST", "/api/agents/loops/prepare", {**request, "iterations": 99}).status_code == 400
    wrong_nonce = signed(client, "POST", "/api/agents/loops/commit",
                         {"launch_id": p["launch_id"], "nonce": "0" * 32, "signature": "c2ln"})
    assert wrong_nonce.status_code == 409
    done = signed(client, "POST", "/api/agents/loops/commit",
                  {"launch_id": p["launch_id"], "nonce": p["nonce"], "signature": "c2ln"})
    assert done.status_code == 200 and done.verified and len(demo.launched) == 1
    again = signed(client, "POST", "/api/agents/loops/commit",
                   {"launch_id": p["launch_id"], "nonce": p["nonce"], "signature": "c2ln"})
    assert again.status_code == 409  # single use


def test_a_prepared_action_expires(loops):
    client, _demo, clock = loops
    request = {"repo": dl.REPO_PIPE, "pin": dl.PIN_NEW, "iterations": 5, "best_of": 3, "cost_cap_usd": 25,
               "plateau": 4, "models": {"proposer": "opus", "eval": "haiku"}, "privacy": "off"}
    p = signed(client, "POST", "/api/agents/loops/prepare", request).json()
    assert p["may_run_commands"] is True and "Runs code: yes" in p["summary"]
    clock.now += dl.PREPARE_TTL_S + 1
    late = signed(client, "POST", "/api/agents/loops/commit",
                  {"launch_id": p["launch_id"], "nonce": p["nonce"], "signature": "c2ln"})
    assert late.status_code == 409


def test_approving_a_card_takes_it_away_and_the_reset_brings_it_back(loops, fixtures):
    client, demo, _clock = loops
    rid = run_of(fixtures, "pending")
    card = fixtures["loops"][rid]["detail"]["card"]
    wrong = signed(client, "POST", "/api/agents/loops/card/prepare",
                   {"run_id": rid, "card_id": "nope", "decision": "approve", "privacy": "off"})
    assert wrong.status_code == 409 and wrong.verified
    prepared = signed(client, "POST", "/api/agents/loops/card/prepare",
                      {"run_id": rid, "card_id": card["id"], "decision": "approve", "privacy": "off"})
    assert prepared.status_code == 200 and prepared.verified
    p = prepared.json()
    assert p["summary"].startswith(f"Change: make version {card['version']} the active version")
    # review M-b: the signed text alone names the loop, the version, the decision and the numbers
    lines = p["summary"].split("\n")
    detail = fixtures["loops"][rid]["detail"]
    assert f"Decision: approve version {card['version']}" in lines
    assert f"Loop: {detail['loop']['goal']} (run {rid[:8]})" in lines
    assert (f"Evidence: {card['improvement']:+.3f} against version {card['against']} on {card['unseen_items']} "
            f"unseen days; it needed more than ±{card['bar']:.3f} to count") in lines
    assert f"Cost to find: ${card['cost_usd']:.2f}" in lines and f"Grader pin: {detail['meta']['pin_commit']}" in lines
    looks = card["unseen_looks"]  # C9: the collector's "Unseen looks:" line
    assert (f"Unseen looks: the unseen days have been scored {'once' if looks == 1 else f'{looks} times'} under this "
            f"grader pin") in lines
    assert not BANNED.search(p["summary"])
    assert signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()["card"] is not None  # prepare changes nothing
    empty = signed(client, "POST", "/api/agents/loops/card/commit",
                   {"prepare_id": p["prepare_id"], "nonce": p["nonce"], "signature": ""})
    assert empty.status_code == 409  # a signature is needed
    p = signed(client, "POST", "/api/agents/loops/card/prepare",
               {"run_id": rid, "card_id": card["id"], "decision": "approve", "privacy": "off"}).json()
    done = signed(client, "POST", "/api/agents/loops/card/commit",
                  {"prepare_id": p["prepare_id"], "nonce": p["nonce"], "signature": "c2ln"})
    assert done.status_code == 200 and done.verified
    after = signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()
    assert after["card"] is None
    # the story agrees with the card being gone (review M7): nothing needed, the version is the active one
    story = after["story"]
    assert story["needs"]["kind"] == "nothing" and story["pending"] is None and not story["now"]["waiting_for_ok"]
    assert story["active"]["version"] == card["version"] and story["best_vs_baseline"] == "better"
    point = next(p for p in after["chart"]["points"] if p["version"] == card["version"])
    assert point["status"] == "approved" and after["chart"]["noise_band"]["center"] == point["unseen_mean"]
    row = next(r for r in signed(client, "GET", "/api/agents/loops?privacy=off").json()["loops"] if r["run_id"] == rid)
    assert row["pending_version"] is None and row["active_version"] == card["version"]
    assert client.post("/api/demo/loops/reset").json() == {"ok": True}
    assert signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()["card"] == card
    assert demo.launched == []


def test_turning_down_says_so_in_the_summary(loops, fixtures):
    client, _demo, _clock = loops
    rid = run_of(fixtures, "superseded")
    card = fixtures["loops"][rid]["detail"]["card"]
    p = signed(client, "POST", "/api/agents/loops/card/prepare",
               {"run_id": rid, "card_id": card["id"], "decision": "turn_down", "privacy": "off"}).json()
    assert p["summary"].startswith(f"Change: turn down version {card['version']}")
    before = fixtures["loops"][rid]["detail"]["story"]["active"]["version"]
    done = signed(client, "POST", "/api/agents/loops/card/commit",
                  {"prepare_id": p["prepare_id"], "nonce": p["nonce"], "signature": "c2ln"})
    assert done.status_code == 200
    after = signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()
    assert after["story"]["active"]["version"] == before and after["story"]["needs"]["kind"] == "nothing"
    assert next(p for p in after["chart"]["points"] if p["version"] == card["version"])["status"] == "rejected"


def test_stop_stops_a_running_loop_and_says_the_user_stopped_it(loops, fixtures):
    client, _demo, _clock = loops
    rid = run_of(fixtures, "mid-loop")
    done = signed(client, "POST", "/api/agents/loops/stop", {"run_id": rid})
    assert done.status_code == 200 and done.verified
    detail = signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()
    assert (detail["status"], detail["stop_reason"]) == ("stopped", "user")
    assert signed(client, "POST", "/api/agents/loops/stop", {"run_id": "nope"}).status_code == 404
    assert signed(client, "POST", "/api/agents/loops/stop", [1, 2]).status_code == 400  # not an object


def test_the_demo_routes_win_over_a_real_loop_route_on_the_same_path(fixtures):
    app = FastAPI()

    @app.get("/api/agents/loops")
    def real_list():  # what C5b's route would answer (no auth in this stand-in)
        return {"loops": "the real one"}

    dl.add_loop_routes(app, dl.DemoLoops(copy.deepcopy(fixtures)))

    @app.get("/api/agents/loops/{run_id}")
    def real_detail(run_id: str):  # added after the demo's: still behind it
        return {"real": run_id}

    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        assert signed(client, "GET", "/api/agents/loops?privacy=off").json() == {"loops": fixtures["list"],
                                                                                         "state_note": None}
        rid = run_of(fixtures, "pending")
        assert signed(client, "GET", f"/api/agents/loops/{rid}?privacy=off").json()["run_id"] == rid


def test_the_demo_server_registers_the_loop_routes(tmp_path, fixtures):
    from tools import demo_server
    (tmp_path / "demo").mkdir()
    app = demo_server.build_app("ok", tmp_path / "demo")
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        listed = signed(client, "GET", "/api/agents/loops?privacy=off")
        assert listed.status_code == 200 and listed.verified and len(listed.json()["loops"]) == len(KEYS)
        assert client.post("/api/demo/loops/reset").json() == {"ok": True}


def test_rg_the_demo_summary_says_repeats_and_cost_in_the_collectors_sentences(loops):
    """RG review L2: the demo's Hello summary uses loop_wiring.launch_summary's sentences, setup estimate included."""
    client, _demo, _clock = loops
    request = {"repo": dl.REPO_CAL, "pin": dl.PIN_NEW, "iterations": 10, "best_of": 1, "cost_cap_usd": 8,
               "plateau": 4, "repeats": 3, "models": {"proposer": "sonnet", "eval": "haiku"}, "privacy": "off"}
    lines = signed(client, "POST", "/api/agents/loops/prepare", request).json()["summary"].split("\n")
    assert ("Runs per version: 3 on the unseen days (the starting version too); each day's score is its average, "
            "and the day-by-day check is added") in lines
    assert ("Cost estimate (list prices): setup about $0.74; each try at most about $0.80, of which $0.14 is the "
            "unseen days (3 x $0.05)") in lines
    assert not any(line.startswith("Warning:") for line in lines)  # 12 unseen days
    assert ("Setup, first: score version 1 once on the practice days, 3 times on the check days (to measure the noise) "
            "and 3 times on the unseen days") in lines  # C9: the collector's setup line
    one = signed(client, "POST", "/api/agents/loops/prepare", {**request, "repeats": 1}).json()["summary"].split("\n")
    assert "Runs per version: 1 on the unseen days" in one
    pipe = signed(client, "POST", "/api/agents/loops/prepare",
                  {**request, "repo": dl.REPO_PIPE, "pin": dl.PIN_NEW}).json()
    assert ("Warning: only 4 unseen tasks, so the task-by-task check can never pass (it needs at least 5)"
            in pipe["summary"].split("\n")), pipe
    assert signed(client, "POST", "/api/agents/loops/prepare", {**request, "repeats": 4}).status_code == 400


def test_the_demo_pin_carries_k_like_the_collector():
    from core.agents import loop_runner

    assert dl.DEMO_RERUNS == loop_runner.K_RERUNS  # RG follow-up (L7): the demo pin's reruns match the collector's K


def test_the_detail_only_fixtures_get_a_list_row_until_the_next_reset(fixtures):
    """5.2 D6: POST /api/demo/loops/detail-only (the browser test's way to open the loop-page-only fixtures)."""
    demo = dl.DemoLoops(copy.deepcopy(fixtures), clock=lambda: 1_800_000_000.0)
    listed = len(demo.list()["loops"])
    assert demo.show_detail_only() == len(DETAIL_ONLY)
    rows = demo.list()["loops"]
    keys = {fixtures["loops"][r["run_id"]]["key"] for r in rows}
    assert len(rows) == listed + len(DETAIL_ONLY) and set(DETAIL_ONLY) <= keys
    assert demo.show_detail_only() == 0  # once
    demo.reset()
    assert len(demo.list()["loops"]) == listed
