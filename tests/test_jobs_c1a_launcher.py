"""Stage 5.1 C1a: saved jobs through the real launcher (docs/briefs/s5-c1a-jobs.md; plan section 3).

The launcher over temp git repos with B7's fakes (no real claude, no real process: FakeJobs "runs" each command by writing
its output; the job's summary file is written by the test where the job would write it), B8b's injected toolchain, and an
injected app-port finder (the collector's route is checked to pass the real one, bound to the app's own connection). The
launch repo is the dashboard's own checkout, as for the stage-end checks."""
import functools
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path

import pytest

from core.agents import api, channel, collector, jobs, launcher, schema, stage_checks
from core.agents.store import Store
from tests.test_agents_b7 import SALT, H, _temp_home, approve, by_type, commit_files, git, tjson  # noqa: F401
from tests.test_agents_b8a import GoneJobs, committed_templates
from tests.test_agents_b8b import PYTEST_OUT, TOOLS
from tests.test_agents_b8c import on

pytestmark = pytest.mark.timeout(120)  # real git launches; each agent git call also checks the repo's config (SG): process starts on this PC sometimes stall

ROOT = Path(__file__).resolve().parent.parent
SECRET = "PL" "ANTED-C1A-LAUNCH-SECRET-9b2f"
APP_PORT = 51234
CODE = {"core/a.py": "A = 1\n", "tools/agents_soak.py": "print('soak')\n", "frontend/e2e-tauri/release.mjs": "// r\n",
        "frontend/e2e-tauri/soak.mjs": "// s\n", "server.py": "S = 1\n", "docs/notes.md": SECRET}


def job_files() -> dict:
    return {f"pipeline-templates/jobs/{p.name}": p.read_text(encoding="utf-8")
            for p in sorted((ROOT / "pipeline-templates" / "jobs").glob("*.json"))}


def jh(tmp_path, *, toolchain=lambda **_needs: TOOLS, extra=None, **kw) -> H:  # (C2b: needs as keywords)
    """B8b's harness with the job files and some code committed: the launch repo IS the dashboard."""
    files = {f"pipeline-templates/{d['id']}.json": tjson(d) for d in committed_templates()}
    files.update({"README.md": "x", ".gitignore": ".venv/\n", **CODE, **job_files(), **(extra or {})})
    h = H(tmp_path, launch_files=files, jobs=kw.pop("jobs", None) or GoneJobs(), start=False, **kw)
    h.launcher.dashboard = h.work
    h.launcher.toolchain = toolchain
    h.launcher.start()
    return h


def body(h, job="soak", **over):
    b = {"job_id": job, "repo": h.repo_id, "params": {}}
    b.update(over)
    return b


def port_finder(port=APP_PORT):
    calls = []

    def find():
        calls.append(1)
        return port
    find.calls = calls
    return find


def prepare(h, job="soak", app_port=None, **over):
    return h.launcher.prepare(body(h, job, **over), app_port=app_port if app_port is not None else port_finder())


def commit(h, prepared, port=APP_PORT):
    """The app's commit: its connection's port finder goes with it (fix round L4: looked up again)."""
    body = {"launch_id": prepared["launch_id"], "nonce": prepared["nonce"], "signature": h.proof(prepared)}
    return h.launcher.commit(body, app_port=lambda: port)


def start(h, job="soak", app_port=None, **over):
    status, prepared = prepare(h, job, app_port, **over)
    assert status == 200, prepared
    status, answer = commit(h, prepared)
    assert status == 200, answer
    return prepared, h.record(prepared["launch_id"])


def out_path(spawned) -> Path:
    return Path(spawned["argv"][spawned["argv"].index("--out") + 1])


def finish(h, output=b"", code=0):
    h.jobs.finish(h.jobs.spawned[-1]["pid"], output, code=code)
    h.launcher.tick()


def summary_doc(**over):
    doc = {"minutes": 5, "ticks": 150, "missed_ticks": 0, "passed": True, "note": SECRET,
           "answers": {a: {"ok": 150, "error": 0, "unverified": 0, "down": 0} for a in jobs.SOAK_ANSWERS},
           "collector": {"ram_mb": {"max": 52.0, "budget": 80.0}, "restarts": 0},
           "checks": {"every_answer_verified_and_ok": True, "collector_answered_every_tick": True,
                      "ram_under_budget": True}}
    doc.update(over)
    return doc


# --- prepare: the summary, the params, the port, the wall --------------------------------------------------------------------
def test_a_soak_prepare_shows_the_real_profile_the_export_the_port_and_every_resolved_argv(tmp_path):
    h = jh(tmp_path)
    finder = port_finder()
    status, prepared = prepare(h, params={"minutes": 5}, app_port=finder, privacy="off")
    assert status == 200 and prepared["may_run_commands"] is True and finder.calls == [1]
    summary = prepared["summary"]
    assert api.SUMMARY_RX.fullmatch(summary) and not h.jobs.spawned  # nothing started
    record = h.launcher._pending[prepared["launch_id"]].record
    head = git(h.work, "rev-parse", "HEAD")
    assert summary.startswith("Job: Real-agent soak (soak), version ")
    assert f"Code: the dashboard's committed code at {head}, exported blob by blob" in summary and "never the working tree" in summary
    assert "Environment: real. Runs with your real profile: it can read the app secret" in summary
    assert f"Params: minutes 5; api {APP_PORT} (the app's port: found from its own signed request" in summary
    out = h.launcher.folder / f"job-{record.launch_id}" / "out" / "summary-0.json"
    assert (f"  > {TOOLS.python} -I -S tools/agents_soak.py --minutes 5 --api http://127.0.0.1:{APP_PORT} --out {out}"
            in summary)
    assert "Command 1 (soak; check json_summary; in .; timeout 600 s = minutes x 60 s + 300 s):" in summary
    assert "Time: the commands' timeouts 600 s plus 300 s; wall limit 7200 s" in summary
    assert record.job == {"id": "soak", "env": "real", "where": "export", "params": {"minutes": 5, "api": APP_PORT},
                          "summary": None, "summary_state": None}
    assert record.base_commit == head and record.kind == "script" and record.worktree == str(
        h.launcher.folder / f"job-{record.launch_id}" / "code")


def test_a_param_default_is_used_and_a_bad_param_is_refused_before_anything_is_held(tmp_path):
    h = jh(tmp_path)
    status, prepared = prepare(h)
    assert status == 200 and "Params: minutes 60;" in prepared["summary"]
    for params, error in (({"minutes": 111}, "invalid params"), ({"minutes": "5"}, "invalid params"),
                          ({"api": 8000}, "invalid params"), ({"free": "text"}, "invalid params")):
        status, answer = prepare(h, params=params)
        assert (status, answer["error"]) == (400, error) and api.LAUNCH_MESSAGE_RX.fullmatch(answer["message"])
    assert len(h.launcher._pending) == 1


@pytest.mark.parametrize("port", [None, 0, 70000, True, "51234"])
def test_no_app_port_refuses_the_soak_with_the_plain_sentence(tmp_path, port):
    h = jh(tmp_path)
    status, answer = h.launcher.prepare(body(h), app_port=(lambda: port))
    assert (status, answer["error"], answer["message"]) == (409, "no app port", jobs.NO_PORT)
    status, answer = h.launcher.prepare(body(h))  # no finder at all (not the app's own request)
    assert (status, answer["error"]) == (409, "no app port") and not h.launcher._pending


@pytest.fixture
def short_tmp():
    """A short root for the jobs whose resolved argv carries two paths: every summary line stays within 300 characters
    with real-length paths, but pytest's tmp_path alone is about 100 characters."""
    root = Path(tempfile.mkdtemp(prefix="c1a"))
    yield root
    shutil.rmtree(root, ignore_errors=True)


def test_a_job_without_an_app_port_param_never_looks_for_one(short_tmp):
    h = jh(short_tmp)
    finder = port_finder()
    status, answer = prepare(h, "full-tests", app_port=finder, params={"commit": git(h.work, "rev-parse", "HEAD")})
    assert status == 200 and finder.calls == [], answer


def test_the_wall_limit_refuses_a_soak_that_would_be_cut(tmp_path):
    h = jh(tmp_path)
    assert prepare(h, params={"minutes": 110})[0] == 200  # 6600 + 300 = 6900, + 300 margin = 7200
    h2 = jh(tmp_path / "b", wall_s=7000)
    status, answer = prepare(h2, params={"minutes": 110})
    assert (status, answer["error"]) == (409, "wall too short")
    assert "(6900 s)" in answer["message"] and "raise the wall limit in Settings -> Launch & approvals" in answer["message"]
    assert prepare(h2, params={"minutes": 105})[0] == 200  # 6600 + 300 = 6900 <= 7000


@pytest.mark.parametrize("over,status,error", [
    ({"model": "opus"}, 400, "invalid request"), ({"base": "HEAD"}, 400, "invalid request"),
    ({"template_id": "soak"}, 400, "invalid request"), ({"parent_launch": str(uuid.uuid4())}, 400, "invalid request"),
    ({"resume_from": str(uuid.uuid4())}, 400, "invalid request"), ({"privacy": "none"}, 400, "invalid request"),
    ({"template_version": "0" * 64}, 409, "version mismatch"), ({"job_id": "Soak"}, 400, "invalid template"),
    ({"job_id": "nope"}, 404, "no template"), ({"repo": "h:0000000000000000"}, 400, "unknown repo"),
])
def test_a_job_prepare_outside_its_shape_is_refused(tmp_path, over, status, error):
    h = jh(tmp_path)
    got, answer = h.launcher.prepare({**body(h), **over}, app_port=port_finder())
    assert (got, answer["error"]) == (status, error) and not h.launcher._pending


def test_jobs_run_only_in_the_dashboard_s_own_launch_repo_and_need_a_toolchain(tmp_path):
    h = H(tmp_path)  # B7's harness: the launch repo is not the dashboard
    status, answer = h.launcher.prepare(body(h), app_port=port_finder())
    assert (status, answer["error"]) == (409, "not the dashboard")
    assert h.launcher.options({"repo": h.repo_id})[1]["jobs"] == []
    h2 = jh(tmp_path / "b", toolchain=None)
    assert prepare(h2)[1]["error"] == "no toolchain"


def test_the_job_is_read_from_the_committed_ref_only(tmp_path):
    h = jh(tmp_path)
    doc = json.loads((h.work / "pipeline-templates" / "jobs" / "soak.json").read_text())
    doc["params"]["minutes"]["max"] = 5000  # an uncommitted edit (it would also break the timeout rule)
    (h.work / "pipeline-templates" / "jobs" / "soak.json").write_text(json.dumps(doc))
    assert prepare(h, params={"minutes": 110})[0] == 200  # the committed job, not the working tree's
    git(h.work, "checkout", "--", "pipeline-templates/jobs/soak.json")
    doc["params"]["minutes"]["max"] = 110
    copy = {**doc, "id": "soak-copy"}
    (h.work / "pipeline-templates" / "soak-copy.json").write_text(json.dumps(copy))  # a job doc outside jobs/, committed
    commit_files(h.work, {})
    options = h.launcher.options({"repo": h.repo_id})[1]
    assert options["refused"] == 1 and {j["id"] for j in options["jobs"]} == {"soak", "full-tests",
                                                                          "restart-collector"}  # (C2)
    assert h.launcher.prepare({"template_id": "soak-copy", "repo": h.repo_id, "model": "haiku"})[1]["error"] in (
        "template refused", "invalid request")


def test_a_job_id_that_is_also_a_template_id_is_refused(tmp_path):
    h = jh(tmp_path)  # review R8: versions, "changed since last launch" and links key by the id
    doc = json.loads((h.work / "pipeline-templates" / "jobs" / "soak.json").read_text())
    commit_files(h.work, {"pipeline-templates/soak.json": json.dumps(doc)})
    options = h.launcher.options({"repo": h.repo_id})[1]
    assert "soak" not in {j["id"] for j in options["jobs"]} and options["refused_jobs"] >= 1
    status, answer = prepare(h)
    assert (status, answer["error"]) == (400, "template refused") and "also a template" in answer["message"]


def test_a_port_lookup_that_raises_is_no_port_not_a_crash(tmp_path):
    h = jh(tmp_path)  # review R4

    def broken():
        raise jobs.RealLookupRefused("boom")
    status, answer = h.launcher.prepare(body(h), app_port=broken)
    assert (status, answer["error"]) == (409, "no app port")


def test_the_options_list_each_job_s_typed_params_and_the_commits_a_commit_param_may_pick(tmp_path):
    h = jh(tmp_path)
    options = h.launcher.options({"repo": h.repo_id})[1]
    found = {j["id"]: j for j in options["jobs"]}
    assert found["soak"]["params"] == [{"name": "minutes", "type": "int", "min": 1, "max": 110, "default": 60},
                                       {"name": "api", "type": "app_port"}]
    assert found["soak"]["env"] == "real" and found["soak"]["where"] == "export"
    assert "release-checks" not in found and all("build_folder" not in j for j in found.values())
    head = git(h.work, "rev-parse", "HEAD")
    assert found["full-tests"]["where"] == "worktree" and found["full-tests"]["params"][0]["choices"][0] == head
    served = api.b8a_options_reply(options)[1]
    assert [j["id"] for j in served["jobs"]] == sorted(found)


def test_an_unsafe_dashboard_tree_refuses_the_export_at_prepare(tmp_path):
    h = jh(tmp_path, extra={".gitattributes": "tools/** export-ignore\n"})
    status, answer = prepare(h)
    assert (status, answer["error"]) == (409, "export refused") and "gitattributes" in answer["message"]
    assert prepare(h, "full-tests", params={"commit": git(h.work, "rev-parse", "HEAD")})[0] == 200  # no export


# --- the run --------------------------------------------------------------------------------------------------------------
def test_a_soak_runs_the_exported_committed_code_with_the_real_profile_and_reports_numbers_only(tmp_path):
    h = jh(tmp_path)
    (h.work / "tools" / "agents_soak.py").write_text(f"print('{SECRET} uncommitted')\n")  # H3: never what runs
    prepared, record = start(h, params={"minutes": 5})
    folder = h.launcher.folder / f"job-{record.launch_id}"
    code = folder / "code"
    spawned = h.jobs.spawned[-1]
    assert spawned["cwd"] == str(code) and spawned["argv"][:4] == [TOOLS.python, "-I", "-S", "tools/agents_soak.py"]
    assert (code / "tools" / "agents_soak.py").read_text() == "print('soak')\n"
    assert not (code / "docs").exists() and not (code / "pipeline-templates").exists()
    assert set(spawned["env"]) == jobs.ENV_KEYS and spawned["env"]["USERPROFILE"] == os.environ["USERPROFILE"]
    assert spawned["env"]["LOCALAPPDATA"] == os.environ["LOCALAPPDATA"] and spawned["env"]["TEMP"] == str(folder / "temp")
    assert spawned["stdin"].closed and h.jobs.kill_on_close_jobs
    out_path(spawned).write_text(json.dumps(summary_doc()))
    finish(h, f"stdout {SECRET}\n".encode(), 0)
    assert record.status == "ended" and record.outcome == "success" and record.checks_passed is True
    assert record.job["summary_state"] == "ok" and record.job["summary"]["ticks"] == 150
    assert record.job["summary"]["answers_total"] == 600 and not folder.exists()  # the code, the summary, all gone
    mine = [e for e in h.events if e["data"].get("launch_id") == record.launch_id or e["run_id"] == record.run_id]
    for e in mine:
        schema.validate_event(e)
    launched = by_type(mine, "run.launched")[0]["data"]
    assert launched["job"] == {"env": "real", "where": "export", "params": {"minutes": 5, "api": APP_PORT}}
    assert launched["template_id"] == "soak" and launched["kind"] == "script" and launched["params"] == {}
    ended = by_type(mine, "launch.ended")[0]["data"]
    assert ended["job_summary"]["ram_mb_max"] == 52.0 and ended["job_summary_state"] == "ok"
    assert by_type(mine, "checks.command")[0]["data"]["argv"][-1] == "{out_file}"  # symbolic: no path
    score = by_type(mine, "eval.score")[0]["data"]
    assert score["dataset_id"] == "soak" and score["metrics"]["ticks"] == 150 and "passed" not in score["metrics"]
    assert by_type(mine, "run.started")[0]["data"]["script_name"] == "soak"
    item = {i["launch_id"]: i for i in h.launcher.snapshot()["launches"]}[record.launch_id]
    assert item["job"]["summary"]["ticks"] == 150 and item["job"]["env"] == "real"
    served = api._launch_item(item, "full", {}, {}, {})
    assert served["job"] == item["job"]
    for text in (json.dumps(h.events), json.dumps(h.launcher.snapshot())):
        assert SECRET not in text and str(tmp_path) not in json.dumps(launched)


def test_a_missing_or_malformed_summary_is_recorded_and_the_exit_code_decides(tmp_path):
    h = jh(tmp_path)
    _, record = start(h, params={"minutes": 5})
    finish(h, b"", 1)  # it wrote no summary and failed
    assert record.job["summary_state"] == "missing" and record.job["summary"] is None
    assert record.outcome == "fail" and record.checks_passed is False
    _, record = start(h, params={"minutes": 5})
    out_path(h.jobs.spawned[-1]).write_bytes(b'{"ticks": 1, "ticks": 2}')
    finish(h, b"", 0)
    assert record.job["summary_state"] == "invalid" and record.outcome == "success"
    ended = [e for e in by_type(h.events, "launch.ended") if e["data"]["launch_id"] == record.launch_id][0]["data"]
    assert "job_summary" not in ended and ended["job_summary_state"] == "invalid"


def test_a_resolved_command_too_long_to_show_whole_is_refused_never_cut(tmp_path):
    h = jh(tmp_path / ("deep" * 12))
    status, answer = prepare(h, privacy="off")
    assert (status, answer["error"]) == (409, "template refused") and "too long to show" in answer["message"]
    assert not h.launcher._pending


def test_full_tests_run_pytest_in_a_fresh_worktree_at_the_picked_commit_in_the_sandbox(tmp_path):
    h = jh(tmp_path)
    old = git(h.work, "rev-parse", "HEAD")
    commit_files(h.work, {"core/a.py": "A = 2\n"})
    status, answer = prepare(h, "full-tests", params={"commit": "f" * 40})
    assert (status, answer["error"]) == (400, "invalid params")  # not one of the commits offered
    assert prepare(h, "full-tests")[1]["error"] == "invalid params"  # a commit must be picked
    status, prepared = prepare(h, "full-tests", params={"commit": old}, privacy="off")
    assert status == 200
    assert f"Code: a new worktree at commit {old} (branch mc/full-tests-" in prepared["summary"]
    assert "Environment: sandbox, built new from an allowlist" in prepared["summary"]
    commit(h, prepared)
    record = h.record(prepared["launch_id"])
    spawned = h.jobs.spawned[-1]
    assert spawned["cwd"] == record.worktree and git(Path(record.worktree), "rev-parse", "HEAD") == old
    assert spawned["argv"] == [TOOLS.python, "-m", "pytest", "-q"]
    folder = h.launcher.folder / f"job-{record.launch_id}"
    assert spawned["env"]["USERPROFILE"] == str(folder / "home") and not (folder / "code").exists()
    finish(h, PYTEST_OUT, 0)
    assert record.outcome == "success" and record.commands[0]["counts"] == {"pytest_passed": 1234, "pytest_skipped": 3}
    assert record.job["where"] == "worktree" and record.job["params"] == {"commit": old} and not folder.exists()


def test_a_failed_export_at_the_start_ends_the_launch_as_error_and_leaves_nothing(tmp_path, monkeypatch):
    h = jh(tmp_path)
    status, prepared = prepare(h)

    def broken(*args, **kw):
        raise jobs.JobError("export refused", "A file in the export does not match the committed file.")
    monkeypatch.setattr(jobs, "export_tree", broken)
    commit(h, prepared)
    record = h.record(prepared["launch_id"])
    assert record.status == "ended" and record.end_reason == "error" and not h.jobs.spawned
    assert not (h.launcher.folder / f"job-{record.launch_id}").exists()


def test_stop_ends_the_job_s_tree_and_its_folder_and_a_restart_ends_it_as_lost(tmp_path):
    h = jh(tmp_path)
    _, record = start(h, params={"minutes": 5})
    folder = h.launcher.folder / f"job-{record.launch_id}"
    assert h.launcher.stop({"launch_id": record.launch_id})[0] == 200
    h.launcher.tick()
    assert record.status == "ended" and record.end_reason == "stopped" and not folder.exists()
    assert record.job["summary_state"] is None  # a stopped soak's summary is never read
    _, record = start(h, params={"minutes": 5})
    folder = h.launcher.folder / f"job-{record.launch_id}"
    again = launcher.Launcher(h.launcher.folder, settings_path=h.settings_path, dashboard=h.work,
                              git=launcher.GitRunner(), jobs=h.jobs, cli=lambda: None, presence=h.presence,
                              emit=h.events.extend, hash_value=SALT.hash, wall=h.clock.wall, mono=h.clock.mono,
                              start=lambda fn: fn(), toolchain=lambda **_needs: TOOLS)
    again.start()
    assert again._records[record.launch_id].end_reason == "lost" and not folder.exists()


def test_a_job_counts_toward_max_runs(tmp_path):
    h = jh(tmp_path, max_runs=1)
    start(h, params={"minutes": 5})
    assert prepare(h)[1]["error"] == "limit reached"


# --- launch requests for jobs ------------------------------------------------------------------------------------------------
def job_ask(h, **over):
    b = {"job": "soak", "repo": h.repo_id, "params": {"minutes": "30"}}
    b.update(over)
    return h.launcher.request_launch({k: v for k, v in b.items() if v is not None})


def test_an_agent_asks_for_a_job_and_the_app_s_approval_fills_the_port(tmp_path):
    h = jh(tmp_path)
    on(h)
    status, answer = job_ask(h, claimed_session="0a1b2c3d-0000-4000-8000-0000000000aa")
    assert status == 200 and answer["state"] == "open"
    view = h.launcher.snapshot()["requests"][0]
    assert view["job"] is True and view["params"] == {"minutes": 30} and view["template_id"] == "soak"
    requested = by_type(h.events, "launch.requested")[-1]
    schema.validate_event(requested)
    assert requested["data"]["job_params"] == {"minutes": 30} and "model" not in requested["data"]
    mine = job_ask(h, claimed_session="0a1b2c3d-0000-4000-8000-0000000000aa")
    assert mine == (200, {"ok": True, "request_id": answer["request_id"], "state": "open"})  # the same: a no-op
    assert job_ask(h) == (200, {"ok": True, "state": "open"})  # planner addition: no id for another asker
    status, refused = h.launcher.prepare({"request_id": answer["request_id"]})  # not from the app: no port
    assert (status, refused["error"]) == (409, "no app port")
    assert h.launcher.snapshot()["requests"]  # a transient refusal: still open
    finder = port_finder()
    status, prepared = h.launcher.prepare({"request_id": answer["request_id"]}, app_port=finder)
    assert status == 200 and finder.calls == [1]
    assert prepared["summary"].startswith("Requested by an agent") and "Params: minutes 30; api 51234" in prepared["summary"]
    commit(h, prepared)
    assert not h.launcher.snapshot()["requests"] and h.record(prepared["launch_id"]).job["params"]["minutes"] == 30
    items = api.b8c_request_items({"requests": [view]}, "full", {}, type("S", (), {"meta": {}})())
    assert items[0]["job"] is True and items[0]["params"] == {"minutes": 30}


@pytest.mark.parametrize("over,error", [
    ({"params": {"minutes": "abc"}}, "not an option"), ({"params": {"minutes": "111"}}, "not an option"),
    ({"params": {"api": "8000"}}, "not an option"),  # a filled-in param is never asked for
    ({"params": {"minutes": "30", "free": "x"}}, "not an option"), ({"job": "nope"}, "not an option"),
    ({"model": "opus"}, "not an option"), ({"brief": "docs/briefs/b.md"}, "not an option"),
    ({"slot": 3}, "not an option"), ({"template": "smoke"}, "bad request"), ({"params": "minutes=30"}, "bad request"),
    ({"params": {"minutes": 30}}, "bad request"), ({"params": {f"p{i}": "1" for i in range(9)}}, "bad request"),
])
def test_a_job_request_outside_what_the_dialog_offers_is_refused(tmp_path, over, error):
    h = jh(tmp_path)
    on(h)
    status, answer = job_ask(h, **over)
    assert answer == {"error": error} and not h.launcher.snapshot()["requests"]


def test_params_are_only_for_a_job_request_and_jobs_only_in_the_dashboard_repo(tmp_path):
    h = jh(tmp_path)
    on(h)
    assert h.launcher.request_launch({"template": "smoke", "repo": h.repo_id, "params": {"a": "1"}}) == (
        400, {"error": "bad request"})
    h2 = H(tmp_path / "b")
    on(h2)
    assert job_ask(h2) == (400, {"error": "not an option"})
    h.launcher._is_dashboard = lambda *a: False  # the job files are there, the repo is not the dashboard's
    assert job_ask(h) == (400, {"error": "not an option"}) and not h.launcher.snapshot()["requests"]


def test_a_job_request_survives_a_restart_and_an_old_state_file_still_loads(tmp_path):
    h = jh(tmp_path)
    on(h)
    rid = job_ask(h)[1]["request_id"]
    ask = h.launcher._requests[rid]
    restored = launcher.ask_from(json.loads(json.dumps(launcher.asdict(ask))))
    assert restored is not None and restored.job_params == {"minutes": 30}
    old = {k: v for k, v in launcher.asdict(h.launcher._requests[rid]).items() if k != "job_params"}
    old.update(template_id="smoke", model="haiku")
    assert launcher.ask_from(old).job_params is None  # a request saved before C1a
    for bad in ({"path": "C:\\x"}, {"n": -1}, {"N": 1}, "x"):
        assert launcher.ask_from({**launcher.asdict(ask), "job_params": bad}) is None
    assert launcher.ask_from({**launcher.asdict(ask), "brief": "docs/briefs/b.md"}) is None


# --- the collector's route: the port comes only from the app's own connection --------------------------------------------------
def test_the_prepare_route_binds_the_real_finder_to_the_app_s_connection_and_nothing_else_gets_one():
    seen = {}

    class Recorder:
        def prepare(self, body, app_port=None):
            seen["prepare"] = app_port
            return 200, {"ok": True}

        def commit(self, body, **kw):
            seen["commit"] = kw
            return 200, {"ok": True}

    c = type("C", (), {"launcher": Recorder(), "stop": type("E", (), {"is_set": staticmethod(lambda: False)})()})()
    routes = {r.path: r for r in collector.launch_routes(c, b"k" * 32)}
    request = channel.Request("POST", "/launch/prepare", {}, b"{}", {"job_id": "soak"}, peer=(8766, 61001))
    routes["/launch/prepare"].handler(request)
    finder = seen["prepare"]
    assert isinstance(finder, functools.partial) and finder.func is jobs.find_app_port
    assert finder.args == (b"k" * 32, (8766, 61001))
    routes["/launch/commit"].handler(channel.Request("POST", "/launch/commit", {}, b"{}", {}, peer=(8766, 61001)))
    finder = seen["commit"]["app_port"]  # fix round L4: the commit looks the port up again, on the same connection
    assert isinstance(finder, functools.partial) and finder.args == (b"k" * 32, (8766, 61001))
    assert all(r.principal.__class__ is channel.AppPrincipal for r in collector.launch_routes(c, b"k" * 32))


def test_the_channel_tells_a_handler_its_connection_s_ports():
    seen = []

    def handler(request):
        seen.append(request.peer)
        return 200, {"ok": True}
    key = b"z" * 32
    server = channel.ChannelServer(0, [channel.Route("POST", "/x", channel.AppPrincipal(key), handler)])
    import threading
    import http.client
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        raw = b"{}"
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        conn.request("POST", "/x", body=raw, headers={"Content-Type": "application/json", "Host": f"127.0.0.1:{server.port}",
                                                      "X-MC-Auth": channel.sign_request(key, "POST", "/x", raw)})
        assert conn.getresponse().status == 200
        local = conn.sock.getsockname()[1] if conn.sock else None
        conn.close()
    finally:
        server.shutdown()
        server.server_close()
    assert seen and seen[0][0] == server.port and (local is None or seen[0][1] == local)


def test_the_tool_reports_an_identical_open_request_without_an_id():
    from tools import request_launch as tool  # planner addition: the duplicate answer for another session
    assert tool.describe(200, {"ok": True, "state": "open"}) == (
        0, "an identical request is already open (waiting for the user's review and Windows Hello)")
    assert tool.describe(200, {"ok": True, "state": "open", "x": 1})[0] == 1
    assert tool.describe(200, {"ok": True, "state": "closed"})[0] == 1


# --- fix round ----------------------------------------------------------------------------------------------------------------
def test_the_app_port_is_looked_up_again_at_commit_and_a_change_or_none_refuses(tmp_path):
    h = jh(tmp_path)  # L4
    for port in (APP_PORT + 1, None):
        prepared = prepare(h, params={"minutes": 5})[1]
        status, answer = commit(h, prepared, port=port)
        assert (status, answer["error"], answer["message"]) == (409, "no app port", jobs.PORT_CHANGED)
    prepared = prepare(h, params={"minutes": 5})[1]
    assert h.commit(prepared)[1]["error"] == "no app port"  # a commit with no finder at all (not the app's connection)
    assert not h.jobs.spawned and not any(r.job for r in h.launcher._records.values())
    prepared = prepare(h, "full-tests", params={"commit": git(h.work, "rev-parse", "HEAD")})[1]
    assert h.commit(prepared)[0] == 200  # a job without an app port needs no finder at commit
    assert start(h, params={"minutes": 5})[1].status in ("starting", "running")  # the same port: it starts


def test_a_job_request_keys_on_its_values_with_the_defaults_filled_in(tmp_path):
    h = jh(tmp_path)  # L3: `--job soak` and `--job soak --param minutes=60` are one request
    on(h)
    me = "0a1b2c3d-0000-4000-8000-0000000000aa"
    rid = job_ask(h, params=None, claimed_session=me)[1]["request_id"]
    assert job_ask(h, params={"minutes": "60"}, claimed_session=me) == (
        200, {"ok": True, "request_id": rid, "state": "open"})
    assert h.launcher.snapshot()["requests"][0]["params"] == {"minutes": 60}
    assert job_ask(h, params={"minutes": "59"}, claimed_session=me)[1]["request_id"] != rid
