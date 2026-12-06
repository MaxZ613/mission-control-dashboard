"""s4-ui: the demo's planted launches for the Launched grouping (tools/demo_agents.py demo_plant_launches)."""
from collections import Counter

from test_agents_b7 import demo_client, signed  # noqa: F401  (the B7 demo server fixture and helpers)

from tools import demo_agents as da


def _launches(client) -> list[dict]:
    answer = signed(client, "GET", "/api/agents/launches?privacy=off")
    assert answer.status_code == 200 and answer.verified
    return answer.json()["launches"]


def test_the_planted_records_are_fifty_newest_first_with_one_live_and_two_pipelines():
    records = da.s4ui_records(1_800_000_000.0)
    assert len(records) == sum(da.S4UI_COUNTS.values()) == 50
    assert len({r.launch_id for r in records}) == 50 and len({r.run_id for r in records}) == 50
    assert [r.status for r in records].count("starting") == 1
    recent, old = da.S4UI_PIPELINES
    assert Counter(r.pipeline_id for r in records if r.pipeline_id) == {recent: 3, old: 2}
    assert Counter(r.template_id for r in records if not r.pipeline_id and r.status == "ended") == {
        "smoke": 34, "implementer": 10}
    # the recent pipeline is inside 24 h, the old one two days back
    assert all(1_800_000_000.0 - r.started_wall < 3 * 3600 for r in records if r.pipeline_id == recent)
    assert all(1_800_000_000.0 - r.started_wall > 48 * 3600 for r in records if r.pipeline_id == old)
    ended = [r for r in records if r.status == "ended"]
    assert all(r.ended_ts and r.end_reason == "completed" for r in ended)


def test_the_route_plants_them_the_launches_answer_serves_all_fifty_and_the_reset_forgets_them(demo_client):
    client, _app = demo_client
    assert _launches(client) == []
    assert client.post("/api/demo/agents/plant-launches").json() == {"ok": True, "planted": 50}
    served = _launches(client)
    assert len(served) == 50
    assert served[0]["status"] == "starting" and served[0]["template_id"] == "smoke"
    assert all(x["started_at"] for x in served)
    assert all(x["ended_at"] for x in served if x["status"] == "ended")
    assert [x["started_at"] for x in served] == sorted((x["started_at"] for x in served), reverse=True)
    verdicts = [x["verdict"] for x in served if x["pipeline_id"] == da.S4UI_PIPELINES[0]]
    assert verdicts == ["pass", "changes", None]  # newest first
    assert _launches(client)[0]["status"] == "starting"  # a poll's tick leaves the live one as it is
    assert client.post("/api/demo/agents/reset-launches").json()["ok"]
    assert _launches(client) == []


def test_a_plant_racing_a_reset_puts_nothing_into_a_dropped_launcher(demo_client, monkeypatch):
    """Second review L4: planting holds _DEMO_LOCK and checks the launcher is still the collector's."""
    _client, app = demo_client
    collector = app.state.b4_demo_collector
    made = da._demo_launcher(collector)
    monkeypatch.setattr(da, "_demo_launcher", lambda _collector: made)
    collector._launcher = None  # as a reset leaves it, between the plant's lookup and its writes
    assert da.demo_plant_launches(collector) == 0
    assert made._records == {}
