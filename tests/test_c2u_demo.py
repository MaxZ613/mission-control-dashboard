"""C2u: the demo server's collector-restart fixtures (tools/demo_agents.py, the C2u section): the restart option exactly as
C2 serves it, its prepare (a summary laid out as the launcher's, a refused commit) and the planted restart runs (an "ok" one,
a "no health" one and one still handed to the helper), served on the launches list and in Run details, forgotten by the
launch reset."""
import time

from test_agents_b7 import demo_client, signed  # noqa: F401  (the B7 demo server fixture and helpers)

from core.agents import api
from core.agents import schema
from tools import demo_agents as da

REPO = da.DEMO_LAUNCH_REPO


def _prepare(client, params, **extra):
    return signed(client, "POST", "/api/agents/launch/prepare",
                  {"job_id": "restart-collector", "repo": REPO, "params": params, "privacy": "semi", **extra})


def test_the_restart_option_is_served_exactly_as_c2_serves_it(demo_client):
    client, _app = demo_client
    answer = signed(client, "POST", "/api/agents/launch/options", {"repo": REPO, "privacy": "semi"})
    assert answer.status_code == 200 and answer.verified
    jobs = {j["id"]: j for j in answer.json()["jobs"]}
    assert jobs["restart-collector"] == {
        "id": "restart-collector", "title": "Restart the collector", "version": da.c1b_job("restart-collector").version,
        "env": "real", "where": "special", "special": "collector-restart", "params": []}
    # the same item api.c1a_job_options keeps (it re-checks every field)
    assert api.c1a_job_options([da.c2u_restart_option()]) == [jobs["restart-collector"]]


def test_a_restart_prepare_lays_the_summary_out_as_the_launcher_and_is_never_run(demo_client):
    client, _app = demo_client
    answer = _prepare(client, {}, template_version=da.c1b_job("restart-collector").version)
    assert answer.status_code == 200 and answer.verified, answer.json()
    body = answer.json()
    lines = body["summary"].split("\n")
    assert lines[0].startswith("Job: Restart the collector (restart-collector), version ")
    assert lines[0].endswith("; a dashboard job, no model")
    assert lines[1] == f"About: {da.c1b_job('restart-collector').about}"  # wi-i2 review R-2: as the launcher
    assert any(line.startswith("What happens: the collector stops; its logon task starts it again") for line in lines)
    assert lines[-1].startswith("Nothing else runs: no commands, no params")
    assert "real profile" not in body["summary"] and all(len(line) <= 300 for line in lines)
    done = signed(client, "POST", "/api/agents/launch/commit",
                  {"launch_id": body["launch_id"], "nonce": body["nonce"], "signature": "AA=="})
    assert done.status_code == 409 and done.json()["detail"]["message"] == da.C1B_REFUSED_COMMIT
    assert signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"] == []


def test_a_restart_prepare_refuses_params_and_a_stale_version(demo_client):
    client, _app = demo_client
    params = _prepare(client, {"minutes": 1})
    assert params.status_code == 400 and params.json()["detail"]["error"] == "invalid params"
    stale = _prepare(client, {}, template_version="0" * 64)
    assert stale.status_code == 409 and stale.json()["detail"]["error"] == "version mismatch"
    assert _prepare(client, {}).status_code == 200  # (C1b's jobs still prepare beside it: tests/test_c1b_demo.py)


def test_the_planted_restarts_are_served_on_the_list_and_in_run_details_and_the_reset_forgets_them(demo_client):
    client, _app = demo_client
    assert client.post("/api/demo/agents/plant-jobs").json() == {"ok": True, "planted": 6}
    served = {x["launch_id"]: x for x in signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"]}
    ok, no_health, handed = (served[i] for i in da.C2U_LAUNCHES)
    assert ok["restart"] == {"state": "done", "word": "ok", "seconds": 14} and ok["job"] is None
    assert ok["template_id"] == "restart-collector" and ok["kind"] == "script" and ok["outcome"] == "success"
    assert no_health["restart"] == {"state": "done", "word": "no health", "seconds": 75}
    assert no_health["outcome"] == "fail" and no_health["status"] == "ended"
    assert handed["restart"] == {"state": "handed", "word": None, "seconds": None} and handed["status"] == "running"
    time.sleep(api.REFRESH_MIN_S + 0.1)  # (the view reads the store again at most every REFRESH_MIN_S)
    detail = signed(client, "GET", f"/api/agents/run?id={ok['run_id']}&privacy=off")
    assert detail.status_code == 200 and detail.json()["launch"]["restart"] == ok["restart"]
    going = signed(client, "GET", f"/api/agents/run?id={handed['run_id']}&privacy=off").json()["launch"]
    assert going["status"] == "running" and going["restart"] is None  # (the feed has a restart only once it's done)
    assert client.post("/api/demo/agents/reset-launches").json()["ok"]
    assert signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"] == []


def test_the_planted_restart_events_pass_the_schema():
    events = da.c2u_events(da.datetime(2026, 11, 22, 12, tzinfo=da.timezone.utc))
    results = [e for e in events if e["type"] == "job.result"]
    assert [(e["data"]["word"], e["data"]["seconds"]) for e in results] == [("ok", 14), ("no health", 75)]
    assert all(e["data"]["word"] in schema.RESTART_WORD for e in results)
    assert sum(e["type"] == "launch.ended" for e in events) == 2  # the handed one has not ended
    assert all("job" not in e["data"] for e in events if e["type"] == "run.launched")
