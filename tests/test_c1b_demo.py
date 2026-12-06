"""C1b: the demo server's saved-job fixtures (tools/demo_agents.py, the C1b section): the options' jobs, a job's prepare
(the real job templates and their refusal sentences), a refused commit, the "no app port" switch and the planted job runs
(launcher records and store events), all forgotten by the launch reset."""
import time

from test_agents_b7 import demo_client, signed  # noqa: F401  (the B7 demo server fixture and helpers)

from core.agents import api
from core.agents import jobs as saved_jobs
from core.agents import launcher
from tools import demo_agents as da

REPO = da.DEMO_LAUNCH_REPO


def _options(client) -> dict:
    answer = signed(client, "POST", "/api/agents/launch/options", {"repo": REPO, "privacy": "semi"})
    assert answer.status_code == 200 and answer.verified, answer.json()
    return answer.json()


def _prepare(client, job_id, params, **extra):
    return signed(client, "POST", "/api/agents/launch/prepare",
                  {"job_id": job_id, "repo": REPO, "params": params, "privacy": "semi", **extra})


def test_the_options_list_both_jobs_as_the_launcher_would_with_the_commit_list(demo_client):
    client, _app = demo_client
    jobs = {j["id"]: j for j in _options(client)["jobs"]}
    assert set(jobs) == {"soak", "full-tests", "restart-collector"}  # (C2u: the restart option, tests/test_c2u_demo.py)
    soak = jobs["soak"]
    assert soak["env"] == "real" and soak["where"] == "export"
    assert soak["params"] == [{"name": "minutes", "type": "int", "min": 1, "max": 110, "default": 60},
                              {"name": "api", "type": "app_port"}]
    assert soak["version"] == da.c1b_job("soak").version  # the real template's own version
    full = jobs["full-tests"]
    assert full["env"] == "sandbox" and full["where"] == "worktree"
    assert full["params"] == [{"name": "commit", "type": "commit", "choices": list(da.C1B_COMMITS)}]


def test_a_soak_prepare_fills_the_app_port_and_lays_the_summary_out_as_the_launcher(demo_client):
    client, _app = demo_client
    answer = _prepare(client, "soak", {"minutes": 30}, template_version=da.c1b_job("soak").version)
    assert answer.status_code == 200 and answer.verified, answer.json()
    body = answer.json()
    lines = body["summary"].split("\n")
    assert lines[0].startswith("Job: Real-agent soak (soak), version ")
    assert lines[1] == f"About: {da.c1b_job('soak').about}"  # wi-i2 review R-2: as the launcher
    assert any(line.startswith("Environment: real. Runs with your real profile: it can read the app secret")
               for line in lines)
    params = next(line for line in lines if line.startswith("Params: "))
    assert params.startswith(f"Params: minutes 30; api {da.C1B_APP_PORT} (the app's port")
    assert any(line.startswith("Command 1 (soak; check json_summary; in .; timeout 2100 s = minutes x 60 s + 300 s)")
               for line in lines)
    assert any("--minutes 30 --api http://127.0.0.1:8123 --out" in line for line in lines)
    assert all(len(line) <= 300 for line in lines)
    assert body["may_run_commands"] is True and body["presence"] is True


def test_a_full_tests_prepare_names_its_commit_and_the_sandbox(demo_client):
    client, _app = demo_client
    commit = da.C1B_COMMITS[1]
    answer = _prepare(client, "full-tests", {"commit": commit})
    assert answer.status_code == 200, answer.json()
    summary = answer.json()["summary"]
    assert f"Code: a new worktree at commit {commit}" in summary
    assert "Environment: sandbox" in summary and "real profile" not in summary
    assert f"Params: commit {commit}" in summary


def test_the_refusals_are_the_job_modules_own_sentences(demo_client):
    client, _app = demo_client
    over = _prepare(client, "soak", {"minutes": 111})
    assert over.status_code == 400 and over.json()["detail"]["message"] == "minutes is a whole number from 1 to 110."
    unknown = _prepare(client, "full-tests", {"commit": "f" * 40})
    assert unknown.status_code == 400
    assert unknown.json()["detail"]["message"] == "commit is not one of the commits offered."
    stale = _prepare(client, "soak", {}, template_version="0" * 64)
    assert stale.status_code == 409 and stale.json()["detail"]["error"] == "version mismatch"
    # the "no app port" switch, and back
    assert client.post("/api/demo/agents/c1b-app-port?found=false").json() == {"ok": True, "found": False}
    missing = _prepare(client, "soak", {})
    assert missing.status_code == 409
    assert missing.json()["detail"] == {"error": "no app port", "message": saved_jobs.NO_PORT}
    assert _prepare(client, "full-tests", {"commit": da.C1B_COMMITS[0]}).status_code == 200  # no port needed
    client.post("/api/demo/agents/c1b-app-port?found=true")
    assert _prepare(client, "soak", {}).status_code == 200


def test_a_job_is_never_run_by_the_demo_and_an_agent_launch_still_reaches_the_launcher(demo_client):
    client, _app = demo_client
    prepared = _prepare(client, "soak", {}).json()
    done = signed(client, "POST", "/api/agents/launch/commit",
                  {"launch_id": prepared["launch_id"], "nonce": prepared["nonce"], "signature": "AA=="})
    assert done.status_code == 409 and done.json()["detail"]["message"] == da.C1B_REFUSED_COMMIT
    again = signed(client, "POST", "/api/agents/launch/commit",
                   {"launch_id": prepared["launch_id"], "nonce": prepared["nonce"], "signature": "AA=="})
    assert again.json()["detail"]["error"] != "demo only"  # the fixture's pending id is used once
    assert signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"] == []
    other = signed(client, "POST", "/api/agents/launch/options", {"repo": "h:0000000000000000"})
    assert "jobs" not in other.json() or other.json()["jobs"] == []  # only the demo launch repo lists jobs


def test_the_planted_job_runs_are_served_with_their_facts_open_in_run_details_and_the_reset_forgets_them(demo_client):
    client, _app = demo_client
    assert client.post("/api/demo/agents/plant-jobs").json() == {"ok": True, "planted": 6}  # (+3 C2u restart runs)
    served = signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"]
    by_id = {x["launch_id"]: x for x in served}
    soak, full, failed = (by_id[i] for i in da.C1B_LAUNCHES)
    assert soak["job"]["summary"]["answers_ok"] == 1124 and soak["job"]["summary_state"] == "ok"
    assert soak["kind"] == "script" and soak["outcome"] == "success"
    assert full["job"]["params"] == {"commit": da.C1B_COMMITS[0]}
    assert full["commands"][0]["counts"] == {"pytest_passed": 2931, "pytest_failed": 0, "pytest_skipped": 14}
    assert failed["outcome"] == "fail" and failed["job"]["summary"]["passed"] is False
    time.sleep(api.REFRESH_MIN_S + 0.1)  # (the view reads the store again at most every REFRESH_MIN_S)
    for item in (soak, full, failed):
        detail = signed(client, "GET", f"/api/agents/run?id={item['run_id']}&privacy=off")
        assert detail.status_code == 200, detail.json()
        assert detail.json()["launch"]["launch_id"] == item["launch_id"]
        assert detail.json()["launch"]["kind"] == "script"
    assert client.post("/api/demo/agents/reset-launches").json()["ok"]
    assert signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"] == []
    time.sleep(api.REFRESH_MIN_S + 0.1)
    gone = signed(client, "GET", f"/api/agents/run?id={soak['run_id']}&privacy=off")
    assert gone.status_code == 404


def test_the_reset_turns_the_app_port_back_on_and_forgets_pending_jobs(demo_client):
    client, _app = demo_client
    prepared = _prepare(client, "soak", {}).json()
    client.post("/api/demo/agents/c1b-app-port?found=false")
    client.post("/api/demo/agents/reset-launches")
    assert da._C1B_STATE["app_port"] is True and prepared["launch_id"] not in da._C1B_STATE["pending"]


def test_the_planted_events_pass_the_schema_and_the_records_carry_every_job_field():
    events = da.c1b_events(da.datetime(2026, 11, 22, 12, tzinfo=da.timezone.utc))
    assert {e["type"] for e in events} == {"run.launched", "run.started", "run.status", "checks.command", "run.ended",
                                           "launch.ended"}
    ended = [e for e in events if e["type"] == "launch.ended"]
    assert len(ended) == 3 and sum("job_summary" in e["data"] for e in ended) == 2
    assert all(set(r["job"]) == {"id", "env", "where", "params", "summary", "summary_state"} for r in da.c1b_job_runs())
    assert launcher.JOB_PREPARE_REQUIRED <= {"job_id", "repo", "params"}
