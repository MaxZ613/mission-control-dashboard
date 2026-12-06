"""Stage 5.2 U3: the demo server's timeline answer (tools/demo_timeline.py; docs/briefs/s5-2-u3-timeline-cost.md).

The answer must be shaped exactly like the collector's (core/agents/loop_wiring.py `LoopWiring.timeline`): the same
keys, passing the agents API's re-check unchanged, the same privacy rule (the goal at off only, the repo's name at off and
semi), and the realistic shape the brief asks for (CLAUDE.md §3: three loops over five weeks, several runs, setup spend
no version carries, a revert, a stopped loop with no approval at its cost cap, a missing cost, a month boundary in the
middle). The route is signed with the demo key and wins over the real (collector-forwarding) route on the same path.
Synthetic data only: nothing is read from disk but the committed Vitest copy.
"""

import calendar
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import api, lineage, loop_runner  # noqa: E402
from tools import demo_timeline as dt  # noqa: E402

NOW = dt.FIXTURE_NOW
LOOP_KEYS = {"repo", "name", "goal", "repo_name", "readable", "history_incomplete", "active", "versions",
             "versions_total", "versions_truncated", "approvals", "stops", "active_line"}  # LoopWiring.timeline's loops
ANSWER_KEYS = {"ok", "format", "loops", "version_spend_by_day", "run_spend", "transfer"}


def signed(client, body, key=api.DEMO_KEY):
    raw = json.dumps(body).encode()
    auth = api.sign_api_request(key, "POST", dt.PATH, raw)
    response = client.post(dt.PATH, content=raw, headers={"X-MC-Auth": auth, "Content-Type": "application/json"})
    response.verified = api.verify_api_response(key, auth, response.status_code, response.content,
                                                response.headers.get("X-MC-Auth-Response"))
    return response


def month_start(now: float) -> float:
    t = time.gmtime(now)
    return float(calendar.timegm((t.tm_year, t.tm_mon, 1, 0, 0, 0)))  # UTC midnight of the 1st


def every_cost(answer: dict) -> list[tuple[float | None, float]]:
    """(time, amount) of each served cost: versions, and each kept run's spend its versions don't carry."""
    out, carried = [], {}
    for loop in answer["loops"]:
        for v in loop["versions"]:
            if v["cost_usd"] is not None:
                out.append((v["at"], v["cost_usd"]))
                if v["run_id"] is not None:
                    carried[v["run_id"]] = carried.get(v["run_id"], 0.0) + v["cost_usd"]
    for r in answer["run_spend"]:
        if r["usd"] is not None:
            out.append((r["at"], max(0.0, r["usd"] - carried.get(r["run_id"], 0.0))))
    return out


# --- the shape: the collector's own -------------------------------------------------------------------------------------

def test_the_vitest_copy_is_current():
    assert dt.FIXTURE.read_text(encoding="utf-8") == dt.render_fixture()
    assert dt.main(["--check-fixture"]) == 0


@pytest.mark.parametrize("privacy", dt.PRIVACY_LEVELS)
@pytest.mark.parametrize("heavy", [False, True])
def test_the_answer_has_the_collectors_keys_and_passes_the_api_recheck_unchanged(privacy, heavy):
    answer = dt.build(NOW, privacy, heavy)
    assert set(answer) == ANSWER_KEYS and answer["format"] == lineage.FORMAT
    assert all(set(loop) == LOOP_KEYS for loop in answer["loops"])
    assert api._loop_json(answer) == answer  # the agents API re-checks a loop answer as plain data
    for loop in answer["loops"]:
        assert api.LOOP_REPO_RX.fullmatch(loop["repo"])
        assert loop["active"] is None or lineage.ID_RX.fullmatch(loop["active"])
        assert all(lineage.ID_RX.fullmatch(v["id"]) and v["state"] in lineage.STATES for v in loop["versions"])
        assert all(s["reason"] in loop_runner.STOP_REASONS for s in loop["stops"])
        runs = [v["run_id"] for v in loop["versions"] if v["run_id"] is not None] + [a["run_id"] for a in loop["approvals"]]
        assert all(loop_runner.RUN_ID_RX.fullmatch(r) for r in runs)
        assert loop["versions_total"] == len(loop["versions"]) + loop["versions_truncated"]


def test_privacy_the_goal_at_off_only_the_repo_name_at_off_and_semi_the_label_always():
    named = lambda privacy: {l["repo"]: l for l in dt.build(NOW, privacy)["loops"] if l["name"] is not None}  # noqa: E731
    off, semi, full = named("off"), named("semi"), named("full")
    assert off and set(off) == set(semi) == set(full)
    for repo in off:
        assert off[repo]["goal"] and semi[repo]["goal"] is None and full[repo]["goal"] is None
        assert off[repo]["repo_name"] and semi[repo]["repo_name"] == off[repo]["repo_name"] and full[repo]["repo_name"] is None
        assert off[repo]["name"] == semi[repo]["name"] == full[repo]["name"]


def test_version_spend_by_day_is_the_versions_costs_per_utc_day():
    answer = dt.build(NOW)
    expected: dict[str, float] = {}
    for loop in answer["loops"]:
        for v in loop["versions"]:
            if v["cost_usd"]:
                day = time.strftime("%Y-%m-%d", time.gmtime(v["at"]))
                expected[day] = expected.get(day, 0.0) + v["cost_usd"]
    assert {d["day"]: d["usd"] for d in answer["version_spend_by_day"]} == {d: round(u, 6) for d, u in expected.items()}
    assert [d["day"] for d in answer["version_spend_by_day"]] == sorted(expected)


# --- the realistic shape (CLAUDE.md §3) ----------------------------------------------------------------------------------

def test_three_named_loops_over_five_weeks_with_several_runs_and_a_history_only_repo():
    answer = dt.build(NOW)
    named = [l for l in answer["loops"] if l["name"] is not None]
    assert len(named) == 3
    times = [v["at"] for l in answer["loops"] for v in l["versions"] if v["at"] is not None] \
        + [r["at"] for r in answer["run_spend"]]
    assert (NOW - min(times)) >= 34 * dt.DAY and max(times) <= NOW
    runs = {}
    for r in answer["run_spend"]:
        runs.setdefault(r["repo"], set()).add(r["run_id"])
    assert sum(1 for l in named if len(runs[l["repo"]]) >= 2) == 2  # calendar and tests ran more than once
    orphan = next(l for l in answer["loops"] if l["name"] is None)
    assert orphan["history_incomplete"] and orphan["repo"] not in runs
    assert any(v["run_id"] is None for v in orphan["versions"])  # a run not recorded
    assert any(v["at"] is None and v["cost_usd"] is None for v in orphan["versions"])  # no time, no cost
    assert orphan["versions_truncated"] == 3 and orphan["versions_total"] == len(orphan["versions"]) + 3


def test_a_revert_a_cost_cap_stop_with_no_approval_and_a_missing_cost():
    loops = {l["name"]: l for l in dt.build(NOW)["loops"]}
    line = [s["id"] for s in loops["calendar"]["active_line"]]
    assert loops["calendar"]["active"] == line[-1]
    moves = [x for i, x in enumerate(line) if i == 0 or x != line[i - 1]]  # the live version repeats between moves
    assert len(moves) < len(line)  # as the collector writes it
    assert any(m in moves[:i] for i, m in enumerate(moves))  # a version live before is live again: a revert
    pipe = loops["pipeline"]
    assert [s["reason"] for s in pipe["stops"]] == ["cost_cap"] and pipe["approvals"] == [] and pipe["active"] is None
    assert any(v["cost_usd"] is None for v in loops["calendar"]["versions"])
    assert {s["reason"] for l in loops.values() for s in l["stops"]} >= {"plateau", "cost_cap", "user", "iterations"}


def test_each_kept_run_spent_at_least_what_its_versions_carry_and_setup_spend_exists():
    answer = dt.build(NOW)
    carried: dict[str, float] = {}
    for loop in answer["loops"]:
        for v in loop["versions"]:
            if v["run_id"] is not None and v["cost_usd"] is not None:
                carried[v["run_id"]] = carried.get(v["run_id"], 0.0) + v["cost_usd"]
    assert all(r["usd"] >= carried.get(r["run_id"], 0.0) for r in answer["run_spend"])
    assert any(r["run_id"] not in carried and r["usd"] > 0 for r in answer["run_spend"])  # a run still setting up
    assert round(sum(a for _, a in every_cost(answer)), 2) == 17.54


def test_the_month_boundary_is_in_the_middle_with_no_event_within_twelve_hours_of_it():
    answer = dt.build(NOW)
    boundary = month_start(NOW)
    stamps = [at for at, _ in every_cost(answer)] + [s["at"] for l in answer["loops"] for s in l["stops"]] \
        + [a["at"] for l in answer["loops"] for a in l["approvals"]] + [s["at"] for l in answer["loops"] for s in l["active_line"]]
    assert any(t < boundary for t in stamps) and any(t >= boundary for t in stamps)
    assert all(abs(t - boundary) >= 12 * 3600 for t in stamps)  # the same month in any zone from UTC-12 to UTC+12
    december = sum(a for at, a in every_cost(answer) if at >= boundary)
    assert round(december, 2) == 8.00  # the Vitest figures ($8.00, $4.00 per approved) rest on this
    assert sum(1 for l in answer["loops"] for a in l["approvals"] if a["at"] >= boundary) == 2


@pytest.mark.parametrize("now", [NOW, NOW + 3 * dt.DAY + 777.0, month_start(NOW) + 3600.0])
def test_the_heavy_loop_puts_this_month_past_80_percent_but_under_100(now):
    boundary = month_start(now)
    heavy = dt.build(now, heavy=True)
    month = sum(a for at, a in every_cost(heavy) if at is not None and at >= boundary)
    assert 400 <= month < 500
    bulk = next(l for l in heavy["loops"] if l["name"] == "bulk")
    assert all(now - 300 <= v["at"] <= now for v in bulk["versions"])  # its last few minutes
    assert round(sum(v["cost_usd"] for v in bulk["versions"]), 6) == dt.HEAVY_USD
    assert "bulk" not in {l["name"] for l in dt.build(now)["loops"]}


def test_times_follow_the_clock():
    a, b = dt.build(NOW), dt.build(NOW + 600)
    assert a["loops"][1]["versions"][0]["at"] + 600 == pytest.approx(b["loops"][1]["versions"][0]["at"])


# --- the route ---------------------------------------------------------------------------------------------------------

@pytest.fixture
def app():
    app = FastAPI()

    @app.post(dt.PATH)
    def real_route():  # the real server's collector-forwarding route on the same path: the demo's must win
        return {"real": True}

    demo = dt.add_timeline_routes(app, dt.DemoTimeline(clock=lambda: NOW))
    return app, demo


def test_the_route_answers_signed_at_the_privacy_asked_and_wins_over_the_real_route(app):
    client = TestClient(app[0])
    got = signed(client, {"privacy": "semi"})
    assert got.status_code == 200 and got.verified
    assert got.json() == dt.build(NOW, "semi")
    assert signed(client, {}).json() == dt.build(NOW, "full")  # the collector's default


def test_the_route_refuses_unsigned_bad_privacy_and_unknown_keys(app):
    client = TestClient(app[0])
    assert client.post(dt.PATH, json={"privacy": "off"}).status_code == 401
    assert signed(client, {"privacy": "off"}, key=b"\x01" * 32).status_code == 401
    for body in ({"privacy": "loud"}, {"privacy": "off", "repo": "h:c0ffee00c0ffee01"}, ["off"]):
        bad = signed(client, body)
        assert bad.status_code == 400 and bad.verified


def test_heavy_and_reset(app):
    client = TestClient(app[0])
    assert client.post("/api/demo/timeline/heavy").json() == {"ok": True}
    assert "bulk" in {l["name"] for l in signed(client, {"privacy": "off"}).json()["loops"]}
    assert client.post("/api/demo/timeline/reset").json() == {"ok": True}
    assert "bulk" not in {l["name"] for l in signed(client, {"privacy": "off"}).json()["loops"]}


def test_the_demo_server_serves_it(tmp_path):
    from tools import demo_server
    (tmp_path / "demo").mkdir()
    app = demo_server.build_app("ok", tmp_path / "demo", start_refresher=False)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        got = signed(client, {"privacy": "off"})
        assert got.status_code == 200 and got.verified
        assert [l["name"] for l in got.json()["loops"]] == [None, "calendar", "pipeline", "tests"]
