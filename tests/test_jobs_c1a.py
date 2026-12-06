"""Stage 5.1 C1a: saved jobs, the pure parts (core/agents/jobs.py; docs/briefs/s5-c1a-jobs.md; plan section 3).

The job template's every refusal, each param kind, the job-only argument rule (and that the checks keep theirs), the
computed timeouts against the wall, the two environments' exact key sets, the code export at the ref (real git over temp
repositories; a tampering git wrapper for the archive), both parsers, the app-port lookup (a fake TCP table and process
times; the signed health check against a loopback test server), the schema and server.py pass-through, and the request
tool. No real process, CLI or system table is reached: the real lookups refuse under tests (proven below)."""
import copy
import http.server
import json
import os
import socket

import children  # tests/children.py: test children die with this run (test_children rule)
import sys
import threading
from pathlib import Path

import pytest

from core.agents import api, channel, jobs, launcher, schema, stage_checks
from tests.test_agents_b7 import _temp_home, commit_files, git, make_repo  # noqa: F401 (the autouse temp home)
from tests.test_agents_b8b import TOOLS

pytestmark = pytest.mark.timeout(120)  # real git launches; each agent git call also checks the repo's config (SG): process starts on this PC sometimes stall

ROOT = Path(__file__).resolve().parent.parent
JOBS = ROOT / "pipeline-templates" / "jobs"
SECRET = "PL" "ANTED-C1A-SECRET-41d9"


def refuse(message):
    return launcher.TemplateError(message)


def soak_doc(**over) -> dict:
    doc = json.loads((JOBS / "soak.json").read_text(encoding="utf-8"))
    doc.update(over)
    return doc


def parse(doc, expect=None, own=True):
    raw = json.dumps(doc).encode()
    return jobs.parse_job_template(doc, raw, expect or doc.get("id"), refuse, own=own)


def job_with(**cmd_over) -> dict:
    """A minimal sandbox job with one command; `cmd_over` changes that command."""
    cmd = {"name": "run", "argv": ["python", "-m", "mod"], "cwd": ".", "timeout_s": 60, "check": "exit"}
    cmd.update(cmd_over)
    return {"id": "mini", "kind": "job", "title": "Mini", "env": "sandbox", "params": {}, "commands": [cmd]}


# --- the committed job files -------------------------------------------------------------------------------------------------
def test_the_committed_jobs_parse_with_their_plan_shapes_and_release_checks_are_held_back():
    found = {p.stem: jobs.parse_job_template(json.loads(p.read_bytes()), p.read_bytes(), p.stem, refuse, own=True)
             for p in sorted(JOBS.glob("*.json"))}
    # (planner, fix round: release checks wait for a pinned app; C2 adds the collector restart, a special job)
    assert set(found) == {"soak", "full-tests", "restart-collector"}
    assert found["restart-collector"].special == jobs.SPECIAL_RESTART and found["soak"].special is None
    soak = found["soak"]
    assert soak.env == "real" and soak.where is None and [p.type for p in soak.params] == ["int", "app_port"]
    assert soak.param("minutes") == jobs.Param("minutes", "int", 1, 110, 60)
    assert soak.commands[0].check == "json_summary" and soak.commands[0].timeout == jobs.Timeout(None, "minutes", 60, 300)
    assert soak.commands[0].argv == ("python", "-I", "-S", "tools/agents_soak.py", "--minutes", "{minutes}", "--api",
                                     "http://127.0.0.1:{api}", "--out", "{out_file}")
    full = found["full-tests"]
    assert full.env == "sandbox" and full.where == "commit" and full.commands[0].argv == ("python", "-m", "pytest", "-q")
    assert full.commands[0].check == "pytest" and "-n" not in full.commands[0].argv
    assert all(j.may_run_commands and j.version == launcher.hashlib.sha256((JOBS / f"{k}.json").read_bytes()).hexdigest()
               for k, j in found.items())


def test_the_soak_s_maximum_fits_the_default_wall_and_one_minute_more_would_not():
    soak = parse(soak_doc())
    assert sum(jobs.timeouts(soak, {"minutes": 110})) == 6900  # 110 x 60 + 300
    assert jobs.wall_refusal(6900, 7200) is None
    refused = jobs.wall_refusal(6901, 7200)
    assert refused.error == "wall too short" and "(6901 s)" in refused.message and "(7200 s)" in refused.message
    assert "raise the wall limit in Settings -> Launch & approvals" in refused.message
    assert api.LAUNCH_MESSAGE_RX.fullmatch(refused.message)
    assert stage_checks.MAX_TIMEOUT_S == 7200 and stage_checks.WALL_MARGIN_S == 300  # unchanged (plan 3.1)


# --- every refusal of the template --------------------------------------------------------------------------------------------
def test_a_job_outside_the_dashboard_s_jobs_folder_is_refused_even_by_the_template_parser():
    with pytest.raises(launcher.TemplateError, match="only in the dashboard's pipeline-templates/jobs/"):
        parse(soak_doc(), own=False)
    raw = json.dumps(soak_doc()).encode()  # a job doc committed as pipeline-templates/soak.json (not jobs/)
    with pytest.raises(launcher.TemplateError, match="only in the dashboard's pipeline-templates/jobs/"):
        launcher.parse_template(raw, "soak")


@pytest.mark.parametrize("change", [
    {"extra": 1}, {"kind": "script"}, {"kind": None}, {"id": "other"}, {"id": "Soak"}, {"title": "bad\ntitle"},
    {"title": ""}, {"env": "profile"}, {"env": None}, {"params": []}, {"commands": []}, {"commands": {}},
    {"params": {f"p{c}": {"type": "bool", "default": True} for c in "abcdefghi"}},
])
def test_a_job_document_outside_its_shape_is_refused(change):
    with pytest.raises(launcher.TemplateError):
        parse(soak_doc(**change), expect="soak")


@pytest.mark.parametrize("key", ["id", "kind", "title", "env", "params", "commands"])
def test_a_job_missing_a_required_key_is_refused(key):
    doc = soak_doc()
    del doc[key]
    with pytest.raises(launcher.TemplateError):
        parse(doc, expect="soak")


@pytest.mark.parametrize("name,spec", [
    ("Minutes", {"type": "int", "min": 1, "max": 2, "default": 1}),  # not lowercase
    ("out_file", {"type": "int", "min": 1, "max": 2, "default": 1}),  # a filled-in name
    ("out_file", {"type": "bool", "default": True}),  # a built-in's name
    ("n2", {"type": "bool", "default": True}),  # a digit (not in ARG_RX's placeholder alphabet)
    ("n", {"type": "text"}), ("n", {"type": "int", "min": 1, "max": 2}),  # an unknown kind; a missing key
    ("n", {"type": "int", "min": 1, "max": 2, "default": 1, "step": 1}),  # an extra key
    ("n", {"type": "int", "min": 3, "max": 2, "default": 2}), ("n", {"type": "int", "min": 1, "max": 2, "default": 3}),
    ("n", {"type": "int", "min": -1, "max": 2, "default": 0}), ("n", {"type": "int", "min": 1, "max": 10 ** 7, "default": 1}),
    ("n", {"type": "int", "min": True, "max": 2, "default": 1}), ("n", {"type": "int", "min": 1, "max": 2.0, "default": 1}),
    ("n", {"type": "choice", "choices": [], "default": "a"}), ("n", {"type": "choice", "choices": ["a", "a"], "default": "a"}),
    ("n", {"type": "choice", "choices": ["A b"], "default": "A b"}), ("n", {"type": "choice", "choices": ["a"], "default": "b"}),
    ("n", {"type": "choice", "choices": [f"c{i}" for i in range(17)], "default": "c0"}),
    ("n", {"type": "choice", "choices": "ab", "default": "a"}),
    ("n", {"type": "choice", "choices": ["fast", "x"], "default": "fast"}),  # review R9: a refused argument as a label
    ("n", {"type": "bool", "default": 1}), ("n", {"type": "bool", "default": "true"}),
    ("n", {"type": "app_port", "default": 8000}), ("n", {"type": "commit", "default": "a" * 40}),
])
def test_each_param_kind_refuses_anything_off_its_shape(name, spec):
    doc = job_with(argv=["python", "-m", "mod", f"{{{name}}}"] if name.isidentifier() else ["python"])
    doc["params"] = {name: spec}
    with pytest.raises(launcher.TemplateError):
        parse(doc)


def test_each_param_kind_parses_with_exactly_its_keys():
    doc = job_with(argv=["python", "-m", "mod", "{n}", "{c}", "{b}", "http://127.0.0.1:{p}"])
    doc["params"] = {"n": {"type": "int", "min": 0, "max": 5, "default": 5},
                     "c": {"type": "choice", "choices": ["fast", "full.v2"], "default": "fast"},
                     "b": {"type": "bool", "default": False}, "p": {"type": "app_port"}}
    job = parse(doc)
    assert [p.view() for p in job.params] == [
        {"name": "n", "type": "int", "min": 0, "max": 5, "default": 5},
        {"name": "c", "type": "choice", "choices": ["fast", "full.v2"], "default": "fast"},
        {"name": "b", "type": "bool", "default": False}, {"name": "p", "type": "app_port"}]
    assert [p.name for p in job.chosen] == ["n", "c", "b"]  # app_port is filled in, never chosen


def test_at_most_one_app_port_and_one_commit_and_a_commit_needs_where():
    doc = job_with(argv=["python", "-m", "mod", "{a}", "{b}"])
    doc["params"] = {"a": {"type": "app_port"}, "b": {"type": "app_port"}}
    with pytest.raises(launcher.TemplateError, match="at most one"):
        parse(doc)
    doc = job_with()
    doc["params"] = {"c": {"type": "commit"}}
    with pytest.raises(launcher.TemplateError, match="only for a job that runs in a fresh worktree"):
        parse(doc)
    doc["where"] = {"worktree": "c"}
    assert parse(doc).where == "c"


@pytest.mark.parametrize("where", [{"worktree": "nope"}, {"worktree": "n"}, {"tree": "c"}, {"worktree": "c", "x": 1},
                                   "c", None, {"worktree": 1}])
def test_where_must_name_the_job_s_commit_param(where):
    doc = job_with(argv=["python", "-m", "mod", "{n}"])
    doc["params"] = {"c": {"type": "commit"}, "n": {"type": "int", "min": 1, "max": 2, "default": 1}}
    doc["where"] = where
    with pytest.raises(launcher.TemplateError):
        parse(doc)


def test_a_real_job_never_runs_in_a_worktree():
    doc = json.loads((JOBS / "full-tests.json").read_text(encoding="utf-8"))
    doc["env"] = "real"
    with pytest.raises(launcher.TemplateError, match="real job runs only from the export"):
        parse(doc)


@pytest.mark.parametrize("cmd", [
    {"argv": ["cmd", "/c", "x"]}, {"argv": ["powershell"]}, {"argv": []}, {"argv": "python -m x"},
    {"argv": ["python", "-c", "print(1)"]}, {"argv": ["python", "-cimport os"]}, {"argv": ["node", "--eval=1"]},
    {"argv": ["python", "{unknown}"]}, {"argv": ["python", "{dashboard}"]},  # (no {dashboard}: release checks are held back)
    {"argv": ["python", "x{out_file}"]}, {"argv": ["python", "{out_file}x"]},  # a placeholder inside a literal
    {"argv": ["python", "https://127.0.0.1:{out_file}"]}, {"argv": ["python", "http://localhost:{out_file}"]},
    {"argv": ["python", "http://127.0.0.1:{out_file}{out_file}"]}, {"argv": ["python", "../tools/x.py"]},
    {"argv": ["python", "a b"]}, {"argv": ["python", "a" * 81]}, {"argv": ["python", 3]},
    {"argv": ["python"] + ["x"] * 24}, {"cwd": "C:/"}, {"cwd": ".."}, {"name": "Bad name"}, {"name": ""},
    {"timeout_s": 9}, {"timeout_s": 7201}, {"timeout_s": True}, {"timeout_s": 60.0}, {"check": "json"},
    {"check": "json_summary"},  # without {out_file}
    {"extra": 1},
])
def test_a_command_outside_its_rules_is_refused(cmd):
    with pytest.raises(launcher.TemplateError):
        parse(job_with(**cmd))


def test_commands_are_capped_unique_and_need_a_check():
    doc = job_with()
    doc["commands"] = [dict(doc["commands"][0], name=f"c{i}") for i in range(9)]
    with pytest.raises(launcher.TemplateError, match="1 to 8"):
        parse(doc)
    doc["commands"] = [doc["commands"][0], dict(doc["commands"][0])]
    with pytest.raises(launcher.TemplateError, match="unique"):
        parse(doc)
    with pytest.raises(launcher.TemplateError, match="runs no check"):
        parse(job_with(check=None))
    no_name = job_with()
    del no_name["commands"][0]["name"]
    with pytest.raises(launcher.TemplateError):
        parse(no_name)


@pytest.mark.parametrize("timeout,match", [
    (None, "neither or both"), ({"per": "n", "factor_s": 60}, "per, factor_s, plus_s"),
    ({"per": "c", "factor_s": 60, "plus_s": 0}, "an int param"), ({"per": "x", "factor_s": 60, "plus_s": 0}, "an int param"),
    ({"per": "n", "factor_s": 0, "plus_s": 300}, "an int param"), ({"per": "n", "factor_s": 3601, "plus_s": 0}, "an int param"),
    ({"per": "n", "factor_s": 60, "plus_s": -1}, "an int param"), ({"per": "n", "factor_s": True, "plus_s": 0}, "an int param"),
    ({"per": "n", "factor_s": 60, "plus_s": 1300}, "outside 10 to 7200"),  # 100 x 60 + 1300 = 7300
    ({"per": "n", "factor_s": 1, "plus_s": 0}, "outside 10 to 7200"),  # 1 x 1 + 0 = 1 at the minimum
])
def test_a_computed_timeout_must_fit_10_to_7200_s_over_its_param_s_whole_range(timeout, match):
    doc = job_with(argv=["python", "-m", "mod", "{n}", "{c}"])
    doc["params"] = {"n": {"type": "int", "min": 1, "max": 100, "default": 10},
                     "c": {"type": "choice", "choices": ["a"], "default": "a"}}
    del doc["commands"][0]["timeout_s"]
    if timeout is not None:
        doc["commands"][0]["timeout"] = timeout
    with pytest.raises(launcher.TemplateError, match=match):
        parse(doc)
    doc["commands"][0]["timeout_s"] = 60  # both
    doc["commands"][0]["timeout"] = {"per": "n", "factor_s": 60, "plus_s": 300}
    with pytest.raises(launcher.TemplateError, match="neither or both"):
        parse(doc)


def test_json_summary_needs_out_file_and_a_code_allowlist_for_the_job():
    doc = job_with(check="json_summary", argv=["python", "-m", "mod", "{out_file}"])
    with pytest.raises(launcher.TemplateError, match="summary allowlist"):
        parse(doc)  # "mini" has no SUMMARY_FIELDS entry: a template can never widen what is read
    doc["id"] = "soak"
    assert parse(doc).commands[0].check == "json_summary"


def test_a_param_that_is_never_used_is_refused():
    doc = job_with()
    doc["params"] = {"n": {"type": "int", "min": 1, "max": 2, "default": 1}}
    with pytest.raises(launcher.TemplateError, match="never used"):
        parse(doc)


# --- the argument rule: extended for jobs only ---------------------------------------------------------------------------------
def test_the_prefix_placeholder_rule_is_for_jobs_only():
    names = {"api", "out_file"}
    assert jobs.check_job_arg("http://127.0.0.1:{api}", names) and jobs.check_job_arg("{out_file}", names)
    assert not jobs.check_job_arg("http://127.0.0.1:{nope}", names)
    assert not jobs.check_job_arg("{pnpm_store}", names)  # the checks' placeholder is not a job's
    assert jobs.check_job_arg("--minutes", names) and not jobs.check_job_arg("-e", names)
    for other in ("--out={out_file}", "http://localhost:{api}", "x{api}", "{api}{out_file}", "{api}/x", "a}", "{api"):
        assert not jobs.check_job_arg(other, names), other  # one allowlisted prefix only, nothing after
    assert not stage_checks.check_arg("http://127.0.0.1:{pnpm_store}")  # the checks' rule is unchanged
    assert not stage_checks.check_arg("{api}") and stage_checks.check_arg("{pnpm_store}")
    checks = json.loads((ROOT / "pipeline-templates" / "stage-end-checks.json").read_text(encoding="utf-8"))
    checks["commands"][1]["argv"] = ["python", "-m", "pytest", "http://127.0.0.1:{pnpm_store}"]
    raw = json.dumps(checks).encode()
    with pytest.raises(launcher.TemplateError, match="plain arguments"):
        launcher.parse_template(raw, "stage-end-checks")


# --- params --------------------------------------------------------------------------------------------------------------------
def kinds_job():
    doc = job_with(argv=["python", "-m", "mod", "{n}", "{c}", "{b}", "{commit}"])
    doc["params"] = {"n": {"type": "int", "min": 2, "max": 9, "default": 5},
                     "c": {"type": "choice", "choices": ["fast", "full"], "default": "fast"},
                     "b": {"type": "bool", "default": False}, "commit": {"type": "commit"}}
    doc["where"] = {"worktree": "commit"}
    return parse(doc)


C1 = "1" * 40


def test_params_take_defaults_and_their_bounds():
    job = kinds_job()
    assert jobs.validate_params(job, {"commit": C1}, lambda: [C1]) == {"n": 5, "c": "fast", "b": False, "commit": C1}
    assert jobs.validate_params(job, {"n": 2, "c": "full", "b": True, "commit": C1}, lambda: [C1])["n"] == 2
    assert jobs.validate_params(job, {"n": 9, "commit": C1}, lambda: [C1])["n"] == 9


@pytest.mark.parametrize("given", [
    {"n": 1}, {"n": 10}, {"n": True}, {"n": 5.0}, {"n": "5"}, {"c": "slow"}, {"c": 1}, {"b": "true"}, {"b": 0},
    {"commit": "2" * 40}, {"commit": "HEAD"}, {"commit": "A" * 40}, {"commit": None}, {"extra": 1},
    {"commit": C1, "free": "text"},
])
def test_a_param_value_off_its_kind_is_refused(given):
    body = {"commit": C1, **given}
    with pytest.raises(jobs.JobError) as refused:
        jobs.validate_params(kinds_job(), body, lambda: [C1])
    assert refused.value.error == "invalid params" and api.LAUNCH_MESSAGE_RX.fullmatch(refused.value.message)


def test_a_filled_in_param_is_never_taken_from_the_caller():
    soak = parse(soak_doc())
    with pytest.raises(jobs.JobError):
        jobs.validate_params(soak, {"minutes": 5, "api": 8000}, lambda: [])
    with pytest.raises(jobs.JobError):
        jobs.params_from_text(soak, {"api": "8000"})
    with pytest.raises(jobs.JobError):
        jobs.validate_params(soak, "minutes=5", lambda: [])


def test_text_params_from_an_agent_have_strict_spellings():
    job = kinds_job()
    assert jobs.params_from_text(job, {"n": "7", "b": "true", "c": "full", "commit": C1}) == {
        "n": 7, "b": True, "c": "full", "commit": C1}
    for bad in ({"n": "-1"}, {"n": "7.0"}, {"n": "1e3"}, {"n": "٣"}, {"b": "True"}, {"b": "1"}, {"nope": "1"},
                {"n": 7}, {"n": "1" * 41}):
        with pytest.raises(jobs.JobError):
            jobs.params_from_text(job, bad)
    assert jobs.params_from_text(job, {"c": "free text"}) == {"c": "free text"}  # passes the spelling...
    with pytest.raises(jobs.JobError):
        jobs.validate_params(job, {"c": "free text", "commit": C1}, lambda: [C1])  # ...and never the type


def test_resolved_argv_holds_only_typed_values():
    soak = parse(soak_doc())
    values = {"minutes": 30, "api": 51234, "out_file": "C:\\L\\job-x\\out\\summary-0.json"}
    argv = jobs.resolve_argv(soak.commands[0], TOOLS, values)
    assert argv == [TOOLS.python, "-I", "-S", "tools/agents_soak.py", "--minutes", "30", "--api", "http://127.0.0.1:51234",
                    "--out", values["out_file"]]
    assert jobs.render_arg("{b}", {"b": True}) == "true" and jobs.event_params(soak, values) == {"minutes": 30,
                                                                                                "api": 51234}


# --- the environments ----------------------------------------------------------------------------------------------------------
REAL = {"USERPROFILE": "C:\\Users\\someone", "LOCALAPPDATA": "C:\\Users\\someone\\AppData\\Local",
        "APPDATA": "C:\\Users\\someone\\AppData\\Roaming", "MC_SECRET": SECRET, "GITHUB_TOKEN": SECRET, "PATH": "C:\\evil"}


def test_the_sandbox_env_is_the_checks_allowlist_without_ports_and_a_temp_home(tmp_path):
    env = jobs.build_env("sandbox", TOOLS, tmp_path, REAL)
    assert set(env) == jobs.ENV_KEYS == stage_checks.ENV_KEYS - {"VITE_PORT", "DEMO_PORT"}
    assert env["USERPROFILE"] == env["HOME"] == str(tmp_path / "home")
    assert env["LOCALAPPDATA"] == str(tmp_path / "local") and env["APPDATA"] == str(tmp_path / "roaming")
    assert SECRET not in json.dumps(env) and "C:\\evil" not in env["PATH"]


def test_the_real_env_has_the_same_keys_and_only_the_three_real_profile_folders(tmp_path):
    env = jobs.build_env("real", TOOLS, tmp_path, REAL)
    assert set(env) == jobs.ENV_KEYS
    assert (env["USERPROFILE"], env["HOME"], env["LOCALAPPDATA"], env["APPDATA"]) == (
        REAL["USERPROFILE"], REAL["USERPROFILE"], REAL["LOCALAPPDATA"], REAL["APPDATA"])
    assert env["TEMP"] == env["TMP"] == str(tmp_path / "temp")  # the job's own temp, even for a real job
    assert SECRET not in json.dumps(env) and env["USERNAME"] == stage_checks.CHILD_USERNAME
    sandbox = jobs.build_env("sandbox", TOOLS, tmp_path, REAL)
    assert {k for k in env if env[k] != sandbox[k]} == {"USERPROFILE", "HOME", "LOCALAPPDATA", "APPDATA"}


@pytest.mark.parametrize("var,value", [("USERPROFILE", None), ("APPDATA", "relative\\x"), ("LOCALAPPDATA", "\\\\srv\\s"),
                                       ("USERPROFILE", "C:\\a\0b")])
def test_a_real_env_without_a_usable_profile_folder_is_refused(tmp_path, var, value):
    real = {k: v for k, v in REAL.items() if k != var}
    if value is not None:
        real[var] = value
    with pytest.raises(jobs.JobError) as refused:
        jobs.build_env("real", TOOLS, tmp_path, real)
    assert refused.value.error == "no profile"
    with pytest.raises(jobs.JobError):
        jobs.build_env("profile", TOOLS, tmp_path, REAL)


# --- the export at the ref -----------------------------------------------------------------------------------------------------
CODE = {"core/a.py": "A = 1\n", "core/sub/b.py": "B = 2\r\n", "tools/agents_soak.py": "print('soak')\n",
        "frontend/e2e-tauri/release.mjs": "// r\n", "server.py": "S = 1\n", "docs/big.md": SECRET,
        "frontend/src/app.tsx": "x\n"}


def repo_with(tmp_path, files=None) -> tuple[Path, str]:
    repo = tmp_path / "dash"
    head = make_repo(repo, files or CODE)
    return repo, head


def add_entry(repo: Path, mode: str, path: str, content: bytes = b"target") -> str:
    """Commit an index entry that no file system needs to hold (a symlink, a submodule, a path Windows refuses)."""
    tmp = repo / "blob.tmp"
    tmp.write_bytes(content)
    blob = git(repo, "hash-object", "-w", str(tmp))
    tmp.unlink()
    if mode == "160000":
        blob = git(repo, "rev-parse", "HEAD")
    git(repo, "-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", f"{mode},{blob},{path}")
    git(repo, "commit", "-q", "-m", "entry")
    return git(repo, "rev-parse", "HEAD")


def test_the_export_holds_exactly_the_committed_files_under_its_paths(tmp_path):
    repo, head = repo_with(tmp_path)
    (repo / "tools" / "agents_soak.py").write_text("print('working tree, uncommitted')\n")  # never what runs
    (repo / "core" / "planted.py").write_text("x")
    dest = tmp_path / "launch" / "code"
    dest.parent.mkdir()
    digest = jobs.export_tree(launcher.GitRunner(), repo, head, jobs.EXPORT_PATHS, dest)
    got = sorted(str(p.relative_to(dest)).replace("\\", "/") for p in dest.rglob("*") if p.is_file())
    assert got == ["core/a.py", "core/sub/b.py", "server.py", "tools/agents_soak.py"]
    for p in dest.rglob("*"):  # fix round L6: every exported file is read-only
        if p.is_file():
            assert not os.access(p, os.W_OK)
    assert (dest / "tools" / "agents_soak.py").read_text() == "print('soak')\n"
    assert (dest / "core" / "sub" / "b.py").read_bytes() == b"B = 2\r\n"  # byte for byte (no eol conversion)
    assert len(digest) == 64 and sorted(p.name for p in (tmp_path / "launch").iterdir()) == ["code"]
    again = tmp_path / "launch" / "code2"
    assert jobs.export_tree(launcher.GitRunner(), repo, head, jobs.EXPORT_PATHS, again) == digest


def test_an_existing_export_folder_is_refused_and_left_alone(tmp_path):
    repo, head = repo_with(tmp_path)
    dest = tmp_path / "code"
    dest.mkdir()
    (dest / "keep.txt").write_text("mine")
    with pytest.raises(jobs.JobError, match="already exists"):
        jobs.export_tree(launcher.GitRunner(), repo, head, jobs.EXPORT_PATHS, dest)
    assert (dest / "keep.txt").read_text() == "mine"


@pytest.mark.parametrize("mode,path,match", [
    ("120000", "tools/link.py", "not a regular file"),  # a committed symlink (git archive exports it)
    ("160000", "core/sub/module", "not a regular file"),  # a submodule
    ("100644", "core/con.py", "unsafe path"), ("100644", "core/AUX", "unsafe path"), ("100644", "core/x.", "unsafe path"),
    ("100644", "core/A.PY", "case twin"),  # (a .git segment: git itself never commits one; safe_path refuses it too)
    ("100644", "core/semi;colon.py", "unsafe path"),
])
def test_the_export_refuses_anything_but_plain_files_at_safe_paths(tmp_path, mode, path, match):
    repo, _ = repo_with(tmp_path, {**CODE, "core/a.py": "A\n", "core/A.py.txt": "x"} if "A.PY" in path else None)
    head = add_entry(repo, mode, path if "A.PY" not in path else "core/A.py")
    dest = tmp_path / "code"
    with pytest.raises(jobs.JobError, match=match):
        jobs.export_tree(launcher.GitRunner(), repo, head, jobs.EXPORT_PATHS, dest)
    assert not dest.exists()


@pytest.mark.parametrize("where,text", [
    (".gitattributes", "core/** export-ignore\n"), (".gitattributes", "*.py export-subst\n"),
    ("tools/.gitattributes", "* filter=lfs\n"), ("core/sub/.gitattributes", "b.py ident\n"),
    (".gitattributes", "*.py -filter\n"), (".gitattributes", "[attr]evil export-ignore\n*.py evil\n"),
    (".gitattributes", "*.utf16 working-tree-encoding=UTF-16\n"),
])
def test_a_committed_gitattributes_that_changes_the_export_is_refused(tmp_path, where, text):
    repo, head = repo_with(tmp_path, {**CODE, where: text})
    with pytest.raises(jobs.JobError, match="gitattributes"):
        jobs.export_tree(launcher.GitRunner(), repo, head, jobs.EXPORT_PATHS, tmp_path / "code")
    assert not (tmp_path / "code").exists()


def test_harmless_attributes_and_comments_pass():
    assert not jobs.attributes_refused(b"# no export-ignore or filter here\n* text=auto eol=lf\n*.png binary\n")
    assert not jobs.attributes_refused(b"tests/fixtures/** -text\n\n")
    assert jobs.attributes_refused(b"x !export-ignore\n") and jobs.attributes_refused(b"x FILTER=a\n")


class TamperingGit:
    """Real git, except that `cat-file --batch` answers with crafted bytes (what a hostile git or filter could do)."""

    def __init__(self, tamper):
        self.real, self.tamper = launcher.GitRunner(), tamper

    def __call__(self, cwd, args, timeout=None, **kw):
        done = self.real(cwd, args, timeout=timeout, **kw)
        if "--batch" in args:
            return launcher.GitResult(done.code, self.tamper(done.out))
        return done


SMALL = {"core/a.py": "A = 1\n", "server.py": "S = 1\n", "docs/x.md": "x"}


def swap(old: bytes, new: bytes):
    return lambda out: out.replace(old, new, 1)


@pytest.mark.parametrize("tamper,match", [
    (swap(b"A = 1\n", b"A = 2\n"), "does not match"),  # rewritten bytes (a filter, export-subst)
    (lambda out: out[:out.index(b"\n") + 1], "does not match"),  # cut short (a dropped file)
    (lambda out: out + b"extra 0 blob\n\n", "more than the committed"),  # one more object
    (lambda out: out.replace(b" blob ", b" tree ", 1), "does not match"),  # another type
    (lambda out: b"x" * 40 + b" missing\n" + out, "does not match"),  # a missing object
    (lambda out: out.replace(b" blob 6\n", b" blob 7\n", 1), "does not match"),  # another size
    (lambda out: b"", "does not match"),
])
def test_a_batch_answer_that_does_not_match_the_tree_is_refused_and_removed(tmp_path, tamper, match):
    repo, head = repo_with(tmp_path, SMALL)
    dest = tmp_path / "code"
    with pytest.raises(jobs.JobError, match=match):
        jobs.export_tree(TamperingGit(tamper), repo, head, ("core", "server.py"), dest)
    assert not dest.exists()
    jobs.export_tree(TamperingGit(lambda out: out), repo, head, ("core", "server.py"), dest)  # the honest answer passes
    assert (dest / "core" / "a.py").read_bytes() == b"A = 1\n"


def test_a_failed_batch_or_listing_is_refused_and_cleaned_up(tmp_path):
    repo, head = repo_with(tmp_path, SMALL)

    def failing(cwd, args, timeout=None, **kw):
        return launcher.GitResult(1) if "--batch" in args else launcher.GitRunner()(cwd, args, timeout=timeout, **kw)
    with pytest.raises(jobs.JobError, match="did not export"):
        jobs.export_tree(failing, repo, head, ("core",), tmp_path / "code")
    assert not (tmp_path / "code").exists()
    with pytest.raises(jobs.JobError, match="could not be listed"):
        jobs.list_tree(lambda cwd, args, timeout=None: launcher.GitResult(128), repo, head, ("core",))
    with pytest.raises(jobs.JobError, match="too large to list"):
        jobs.list_tree(lambda cwd, args, timeout=None: launcher.GitResult(0, b"x" * (128 * 1024)), repo, head, ("core",))
    with pytest.raises(jobs.JobError, match="empty"):
        jobs.list_tree(launcher.GitRunner(), repo, head, ("nothing-here",))
    with pytest.raises(jobs.JobError, match="not a commit"):
        jobs.list_tree(launcher.GitRunner(), repo, "HEAD", ("core",))


def test_a_planted_filter_in_info_attributes_never_runs_and_the_export_still_matches(tmp_path):
    """Fix round M1: git archive ran $GIT_DIR/info/attributes, core.attributesFile and smudge filters before any check.
    SG: attributes alone (they only name drivers) export as committed; a repo whose config defines the driver is now
    refused before any git command runs, with the runner's plain sentence."""
    repo, head = repo_with(tmp_path, SMALL)
    marker = tmp_path / "filter-ran.txt"
    script = tmp_path / "smudge.py"
    script.write_text(f"import sys\nopen(r'{marker}', 'w').write('ran')\nsys.stdout.write(sys.stdin.read())\n")
    py = sys.executable.replace("\\", "/")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("* filter=x\n")
    global_attrs = tmp_path / "attrs"
    global_attrs.write_text("* filter=x export-subst\n")
    git(repo, "config", "core.attributesFile", str(global_attrs))
    dest = tmp_path / "code"
    jobs.export_tree(launcher.GitRunner(), repo, head, ("core", "server.py"), dest)
    assert (dest / "core" / "a.py").read_bytes() == b"A = 1\n" and (dest / "server.py").read_bytes() == b"S = 1\n"
    git(repo, "config", "filter.x.smudge", f'"{py}" "{script.as_posix()}"')
    git(repo, "config", "filter.x.process", f'"{py}" "{script.as_posix()}"')
    with pytest.raises(jobs.JobError, match=r"git settings run programs.*filter\.x\.process, filter\.x\.smudge\."):
        jobs.export_tree(launcher.GitRunner(), repo, head, ("core", "server.py"), tmp_path / "code2")
    assert not marker.exists() and not (tmp_path / "code2").exists()


def test_old_junk_branches_cannot_push_heads_commits_or_a_recent_tip_off_the_commit_list(tmp_path):
    repo, head = repo_with(tmp_path, SMALL)  # fix round L2
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_COMMITTER_DATE="2001-01-01T00:00:00+0000", GIT_AUTHOR_DATE="2001-01-01T00:00:00+0000",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@example.invalid")
    old = children.run(["git", "commit-tree", tree, "-m", "old"], cwd=repo, env=env, capture_output=True,
                         check=True, timeout=30).stdout.decode().strip()
    for i in range(jobs.MAX_COMMITS):
        git(repo, "branch", f"aaa-junk-{i:02d}", old)  # (they sort first by name)
    git(repo, "checkout", "-q", "-b", "zzz-recent")
    recent = commit_files(repo, {"core/r.py": "R = 1\n"})
    git(repo, "checkout", "-q", "main")
    choices = jobs.commit_choices(launcher.GitRunner(), repo)
    assert choices[0] == head and recent in choices and len(choices) <= 2 * jobs.MAX_COMMITS


def test_a_read_only_export_is_still_deleted(tmp_path):
    repo, head = repo_with(tmp_path, SMALL)  # fix round L6
    dest = tmp_path / "job" / "code"
    dest.parent.mkdir()
    jobs.export_tree(launcher.GitRunner(), repo, head, ("core", "server.py"), dest)
    assert not os.access(dest / "core" / "a.py", os.W_OK)
    jobs.remove_tree(tmp_path / "job")
    assert not (tmp_path / "job").exists()
    jobs.remove_tree(tmp_path / "never-there")  # (nothing to delete: no error)


def test_the_soak_runs_from_a_real_export_under_an_isolated_python(tmp_path):
    """Fix round L5: what the soak needs imports with `python -I -S` from a real export (of a temp repo holding this
    checkout's core/, tools/ and server.py: the mutation tool's scratch copy is not a git checkout)."""
    import shutil
    repo = tmp_path / "dash"
    for part in ("core", "tools"):
        shutil.copytree(ROOT / part, repo / part, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copy2(ROOT / "server.py", repo / "server.py")
    git(repo, "init", "-q", "-b", "main")
    head = commit_files(repo, {})
    dest = tmp_path / "code"
    jobs.export_tree(launcher.GitRunner(), repo, head, jobs.EXPORT_PATHS, dest)
    code = "import sys; sys.path.insert(0, '.'); import core.agents.api, core.agents.channel; print('ok')"
    done = children.run([sys.executable, "-I", "-S", "-c", code], cwd=dest, capture_output=True, timeout=60)
    assert done.returncode == 0 and done.stdout.strip() == b"ok", done.stderr[-500:]
    done = children.run([sys.executable, "-I", "-S", "tools/agents_soak.py", "--help"], cwd=dest, capture_output=True,
                          timeout=60)
    assert done.returncode == 0 and b"--minutes" in done.stdout, done.stderr[-500:]
    jobs.remove_tree(dest)


def test_the_export_caps_files_and_bytes(tmp_path, monkeypatch):
    repo, head = repo_with(tmp_path, SMALL)
    monkeypatch.setattr(jobs, "MAX_EXPORT_FILES", 1)
    with pytest.raises(jobs.JobError, match="caps"):
        jobs.list_tree(launcher.GitRunner(), repo, head, ("core", "server.py"))
    monkeypatch.setattr(jobs, "MAX_EXPORT_FILES", 10)
    monkeypatch.setattr(jobs, "MAX_EXPORT_BYTES", 5)
    with pytest.raises(jobs.JobError, match="caps"):
        jobs.list_tree(launcher.GitRunner(), repo, head, ("core", "server.py"))


@pytest.mark.parametrize("path,ok", [("core/a.py", True), ("frontend/e2e-tauri/soak.mjs", True), ("a b/c.py", True),
                                     ("", False), ("/abs", False), ("a//b", False), ("a/../b", False), ("a\\b", False),
                                     ("C:x", False), ("nul.txt", False), ("COM1", False), ("a/b ", False),
                                     ("a/.claude/x", False), (".git", False), ("a/\x01", False)])
def test_safe_path(path, ok):
    assert jobs.safe_path(path) is ok


# --- the parsers ---------------------------------------------------------------------------------------------------------------
def soak_summary(**over) -> dict:
    doc = {"minutes": 60, "interval_s": 2.0, "ticks": 1800, "partial_ticks": 0, "missed_ticks": 2, "passed": True,
           "answers": {a: {"ok": 1800, "error": 0, "unverified": 0, "down": 1 if a == "live" else 0, "ms": {"p50": 3}}
                       for a in jobs.SOAK_ANSWERS},
           "collector": {"ram_mb": {"max": 52.5, "budget": 80.0, "growth": 1.2}, "restarts": 0, "pid_sampled": True},
           "checks": {"every_answer_verified_and_ok": False, "collector_answered_every_tick": True,
                      "ram_under_budget": True},
           "runs_by_status": {"last": {"working": 3}}, "note": SECRET, "project": SECRET}
    doc.update(over)
    return doc


def write(path: Path, doc) -> Path:
    path.write_bytes(doc if isinstance(doc, bytes) else json.dumps(doc).encode())
    return path


def test_the_json_summary_reads_only_the_allowlist_and_deletes_the_file(tmp_path):
    path = write(tmp_path / "s.json", soak_summary())
    state, summary = jobs.read_summary(path, "soak")
    assert state == "ok" and not path.exists()
    assert summary == {"passed": True, "minutes": 60, "ticks": 1800, "missed_ticks": 2, "answers_ok": 7200,
                       "answers_total": 7201, "ram_mb_max": 52.5, "ram_mb_budget": 80.0, "collector_restarts": 0,
                       "every_answer_verified_and_ok": False, "collector_answered_every_tick": True,
                       "ram_under_budget": True}
    assert SECRET not in json.dumps(summary)


@pytest.mark.parametrize("over,gone", [
    ({"ticks": True}, "ticks"), ({"ticks": "1800"}, "ticks"), ({"ticks": -1}, "ticks"), ({"ticks": 1.5}, "ticks"),
    ({"ticks": 10 ** 13}, "ticks"), ({"passed": 1}, "passed"), ({"passed": "true"}, "passed"),
    ({"minutes": [60]}, "minutes"), ({"collector": {"ram_mb": "52"}}, "ram_mb_max"),
    ({"answers": {"health": {"ok": 1}}}, "answers_ok"),  # one path of a sum missing: no sum
    ({"answers": {a: {"ok": 10 ** 12, "error": 0, "unverified": 0, "down": 0} for a in jobs.SOAK_ANSWERS}},
     "answers_ok"),  # a sum past the cap
])
def test_a_summary_value_off_its_kind_is_left_out(tmp_path, over, gone):
    state, summary = jobs.read_summary(write(tmp_path / "s.json", soak_summary(**over)), "soak")
    assert state == "ok" and gone not in summary


@pytest.mark.parametrize("raw,state", [
    (b"{not json", "invalid"), (b'{"ticks": 1, "ticks": 2}', "invalid"), (b'{"minutes": NaN}', "invalid"),
    (b'{"minutes": Infinity}', "invalid"), (b"[1, 2]", "invalid"), (b'"text"', "invalid"), (b"\xff\xfe", "invalid"),
    (b"[" * 100000, "invalid"),
])
def test_a_malformed_summary_is_invalid_and_still_deleted(tmp_path, raw, state):
    path = write(tmp_path / "s.json", raw)
    assert jobs.read_summary(path, "soak") == (state, None) and not path.exists()


@pytest.mark.skipif(os.name != "nt", reason="a junction is Windows'")
def test_a_summary_whose_folder_is_a_junction_is_neither_read_nor_deleted(tmp_path):
    import _winapi  # review R7: the delete must never go through a junction
    target = tmp_path / "elsewhere"
    target.mkdir()
    victim = write(target / "s.json", json.dumps(soak_summary()).encode())
    _winapi.CreateJunction(str(target), str(tmp_path / "out"))
    assert jobs.read_summary(tmp_path / "out" / "s.json", "soak") == ("invalid", None)
    assert victim.exists()
    assert jobs.read_summary(tmp_path / "gone" / "s.json", "soak") == ("missing", None)


def test_an_oversized_missing_or_non_file_summary(tmp_path):
    path = write(tmp_path / "s.json", b" " * (jobs.MAX_SUMMARY_BYTES + 1))
    assert jobs.read_summary(path, "soak") == ("oversized", None) and not path.exists()
    assert jobs.read_summary(tmp_path / "none.json", "soak") == ("missing", None)
    folder = tmp_path / "dir.json"
    folder.mkdir()
    assert jobs.read_summary(folder, "soak") == ("invalid", None)
    edge = write(tmp_path / "edge.json", json.dumps(soak_summary()).encode().ljust(jobs.MAX_SUMMARY_BYTES))
    assert jobs.read_summary(edge, "soak")[0] == "ok"  # exactly the cap is read


def test_a_label_field_takes_only_its_fixed_labels(monkeypatch):
    monkeypatch.setitem(jobs.SUMMARY_FIELDS, "mini", {"verdict": ((("v",),), ("label", frozenset({"ok", "bad"})))})
    assert jobs.summary_from({"v": "ok"}, "mini") == {"verdict": "ok"}
    assert jobs.summary_from({"v": SECRET}, "mini") == {} and jobs.summary_from({"v": 1}, "mini") == {}
    assert jobs.summary_from({"v": "ok"}, "unknown-job") == {}


# --- the app's port (plan 3.5 as changed by C0 d) --------------------------------------------------------------------------------
COLLECTOR, CLIENT, APP, PID = 8766, 61001, 51234, 4242
L = "127.0.0.1"


def rows(*extra, client_pid=PID):
    return [jobs.TcpRow(5, L, COLLECTOR, L, CLIENT, 1),  # the collector's side of the connection
            jobs.TcpRow(5, L, CLIENT, L, COLLECTOR, client_pid),  # the client's side: its owner is the app's backend
            jobs.TcpRow(2, L, COLLECTOR, "0.0.0.0", 0, 1),  # the collector's own listener
            *extra]


def finder(table, *, health=lambda key, port: True, created=lambda pid: 99, key=b"k" * 32):
    calls = []

    def checked(k, port):
        calls.append(port)
        return health(k, port)
    port = jobs.find_app_port(key, (COLLECTOR, CLIENT), table=lambda: table, created=created, health=checked)
    return port, calls


def test_the_app_port_is_the_signed_listener_of_the_requesting_process():
    port, calls = finder(rows(jobs.TcpRow(2, L, APP, "0.0.0.0", 0, PID)))
    assert port == APP and calls == [APP]


def test_a_connection_from_the_client_port_to_another_server_is_not_the_app_s():
    stranger = 7777
    table = [jobs.TcpRow(5, L, CLIENT, L, 9999, stranger),  # the same client port, connected elsewhere
             jobs.TcpRow(2, L, APP, "0.0.0.0", 0, stranger)]
    assert finder(table) == (None, [])
    assert finder(rows(jobs.TcpRow(2, L, APP, "0.0.0.0", 0, PID), *table)) == (APP, [APP])  # only the app's own row


def test_a_wrong_proof_nothing_listening_or_no_connection_finds_no_port():
    assert finder(rows(jobs.TcpRow(2, L, APP, "0.0.0.0", 0, PID)), health=lambda k, p: False) == (None, [APP])
    assert finder(rows()) == (None, [])  # nothing listening
    assert finder(rows(jobs.TcpRow(2, "0.0.0.0", APP, "0.0.0.0", 0, PID))) == (None, [])  # not loopback only
    assert finder(rows(jobs.TcpRow(2, L, APP, "0.0.0.0", 0, PID + 1))) == (None, [])  # another process listens
    assert finder([jobs.TcpRow(2, L, APP, "0.0.0.0", 0, PID)]) == (None, [])  # the connection is gone
    two = rows(jobs.TcpRow(5, L, CLIENT, L, COLLECTOR, PID + 1), jobs.TcpRow(2, L, APP, "0.0.0.0", 0, PID))
    assert finder(two) == (None, [])  # an ambiguous owner


def test_a_lookup_step_that_raises_finds_no_port():
    def boom(*a):
        raise RuntimeError("boom")  # review R4
    app = jobs.TcpRow(2, L, APP, "0.0.0.0", 0, PID)
    assert finder(rows(app), created=boom) == (None, [])
    assert finder(rows(app), health=boom)[0] is None


def test_the_signed_listener_is_picked_among_candidates_and_a_reused_pid_is_refused():
    table = rows(jobs.TcpRow(2, L, 50000, "0.0.0.0", 0, PID), jobs.TcpRow(2, L, APP, "0.0.0.0", 0, PID))
    assert finder(table, health=lambda k, p: p == APP) == (APP, [50000, APP])
    seen = []  # the pid names another process after the first health answer

    def reused(pid):
        seen.append(pid)
        return 99 if len(seen) == 1 else 100
    assert finder(table, created=reused)[0] is None
    assert finder(table, created=lambda pid: None) == (None, [])
    many = rows(*[jobs.TcpRow(2, L, 50000 + i, "0.0.0.0", 0, PID) for i in range(9)])
    assert len(finder(many, health=lambda k, p: False)[1]) == jobs.MAX_CANDIDATES


@pytest.mark.parametrize("peer", [None, (COLLECTOR,), (COLLECTOR, 0), (COLLECTOR, 70000), ("8766", CLIENT), [COLLECTOR, CLIENT]])
def test_a_bad_peer_never_reads_the_table(peer):
    def table():
        raise AssertionError("read")
    assert jobs.find_app_port(b"k", peer, table=table, created=lambda p: 1, health=lambda k, p: True) is None


def test_an_unreadable_table_finds_no_port():
    def table():
        raise OSError(5, "denied")
    assert jobs.find_app_port(b"k", (COLLECTOR, CLIENT), table=table, created=lambda p: 1, health=lambda k, p: True) is None


def test_the_real_table_and_process_times_are_unreachable_from_tests():
    with pytest.raises(jobs.RealLookupRefused):
        jobs.tcp_table()
    with pytest.raises(jobs.RealLookupRefused):
        jobs.process_created(os.getpid())


class Health(http.server.BaseHTTPRequestHandler):
    key = b"a" * 32
    status, wrong = 200, False

    def do_GET(self):  # noqa: N802
        body = b'{"ok": true}'
        header = self.headers.get("X-MC-Auth") or ""
        good = self.path == jobs.HEALTH_PATH and api.verify_api_request(self.key, header, "GET", self.path, b"",
                                                                         channel.NonceCache())
        proof = api.sign_api_response(b"b" * 32 if self.wrong else self.key, header, self.status, body) if good else None
        self.send_response(self.status)
        if proof:
            self.send_header("X-MC-Auth-Response", proof)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def health_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Health)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_the_signed_health_check_needs_a_200_with_a_proof_from_the_app_key(health_server, monkeypatch):
    port = health_server.server_address[1]
    assert jobs.signed_health(Health.key, port) is True
    assert jobs.signed_health(b"c" * 32, port) is False  # signed with another key: the server gives no proof
    monkeypatch.setattr(Health, "wrong", True)
    assert jobs.signed_health(Health.key, port) is False  # a proof made without the app key (a squatter)
    monkeypatch.setattr(Health, "wrong", False)
    monkeypatch.setattr(Health, "status", 500)
    assert jobs.signed_health(Health.key, port) is False  # a signed refusal is not health
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free = probe.getsockname()[1]
    assert jobs.signed_health(Health.key, free) is False  # nothing listening


# --- the schema and server.py's pass-through -------------------------------------------------------------------------------------
def event(etype, data):
    return schema.build_event(etype, agent_kind="script", native_key="launch:x", ts="2026-11-22T12:00:00.000Z",
                              observed_ts="2026-11-22T12:00:00.000Z", run_id=schema.make_run_id("script", "s"),
                              data=data, source_kind="launcher", adapter_version="1.0.0", auth="internal")


LAUNCHED = {"launch_id": "0a1b2c3d-0000-4000-8000-000000000001", "template_id": "soak", "template_version": "a" * 64,
            "base_commit": "b" * 40, "repo": "h:0123456789abcdef", "limits": {"wall_s": 7200, "max_runs": 3},
            "session_id": "0a1b2c3d-0000-4000-8000-000000000002", "may_run_commands": True, "kind": "script"}


@pytest.mark.parametrize("job,ok", [
    ({"env": "real", "where": "export", "params": {"minutes": 60, "api": 51234}}, True),
    ({"env": "sandbox", "where": "worktree", "params": {"commit": "c" * 40, "fast": True, "mode": "full.v2"}}, True),
    ({"env": "real", "where": "export", "params": {"path": "C:\\Users\\someone\\secret"}}, False),
    ({"env": "real", "where": "export", "params": {"note": SECRET}}, False),
    ({"env": "real", "where": "export", "params": {"n": -1}}, False),
    ({"env": "home", "where": "export", "params": {}}, False), ({"env": "real", "where": "tree", "params": {}}, False),
    ({"env": "real", "where": "export", "params": {}, "extra": 1}, False),
])
def test_run_launched_s_job_holds_only_typed_values(job, ok):
    if ok:
        schema.validate_event(event("run.launched", {**LAUNCHED, "job": job}))
    else:
        with pytest.raises(schema.SchemaError):
            event("run.launched", {**LAUNCHED, "job": job})


@pytest.mark.parametrize("summary,ok", [
    ({"ticks": 1800, "passed": True, "ram_mb_max": 52.5}, True), ({"verdict": "ok"}, True),
    ({"ticks": float("nan")}, False), ({"ticks": 10 ** 13}, False), ({"text": "Some output text"}, False),
    ({"Bad-Key": 1}, False), ({f"k{i}": 1 for i in range(33)}, False),
])
def test_launch_ended_s_job_summary_holds_numbers_booleans_and_labels(summary, ok):
    data = {"launch_id": LAUNCHED["launch_id"], "outcome": "success", "end_reason": "completed",
            "job_summary": summary, "job_summary_state": "ok"}
    if ok:
        schema.validate_event(event("launch.ended", data))
    else:
        with pytest.raises(schema.SchemaError):
            event("launch.ended", data)
    with pytest.raises(schema.SchemaError):
        event("launch.ended", {**data, "job_summary": {}, "job_summary_state": "partial"})


def test_server_py_forwards_a_job_prepare_and_re_checks_job_facts():
    body = {"job_id": "soak", "repo": "h:0123456789abcdef", "params": {"minutes": 5}, "privacy": "full"}
    assert api.launch_request("prepare", body) == body
    for bad in ({**body, "model": "opus"}, {**body, "template_id": "soak"}, {**body, "params": "x"},
                {k: v for k, v in body.items() if k != "params"}, {**body, "params": {f"p{i}": 1 for i in range(9)}}):
        assert api.launch_request("prepare", bad) is None
    good = {"id": "soak", "env": "real", "where": "export", "params": {"minutes": 5}, "summary": {"ticks": 3},
            "summary_state": "ok"}
    assert api.c1a_job_view(good) == good
    assert api.c1a_job_view({**good, "summary": {"text": "Some output text"}})["summary"] is None
    assert api.c1a_job_view({**good, "params": {"p": "C:\\x"}}) is None and api.c1a_job_view("x") is None
    options = [{"id": "soak", "title": "Real-agent soak", "version": "a" * 64, "env": "real", "where": "export",
                "params": [{"name": "minutes", "type": "int", "min": 1, "max": 110, "default": 60},
                           {"name": "api", "type": "app_port"}], "build_folder": False},
               {"id": "full-tests", "title": "Full test run", "version": "b" * 64, "env": "sandbox", "where": "worktree",
                "params": [{"name": "commit", "type": "commit", "choices": ["c" * 40]}], "build_folder": False},
               {"id": "bad", "title": "Bad", "version": "c" * 64, "env": "real", "where": "export",
                "params": [{"name": "x", "type": "text"}]}]
    served = api.b8a_options_reply({"templates": [], "jobs": options})[1]["jobs"]
    assert [j["id"] for j in served] == ["soak", "full-tests"] and served[0]["params"] == options[0]["params"]


# --- the request tool ----------------------------------------------------------------------------------------------------------
def test_the_request_tool_builds_a_job_body_and_refuses_params_without_a_job(capsys, tmp_path):
    from tools import request_launch as tool
    args = type("A", (), {"repo": str(tmp_path), "template": None, "job": "soak", "brief": None, "slot": None,
                          "model": None, "after": None, "session": None, "param": [("minutes", "60")]})()
    assert tool.build_body(args, env={}) == {"job": "soak", "repo": os.path.abspath(str(tmp_path)),
                                             "params": {"minutes": "60"}}
    assert tool.main(["--template", "smoke", "--repo", str(tmp_path), "--param", "minutes=60"], env={}) == 2
    assert "only for a job" in capsys.readouterr().out
    assert tool.main(["--job", "soak", "--repo", str(tmp_path), "--param", "minutes=1", "--param", "minutes=2"],
                     env={}) == 2
    assert "twice" in capsys.readouterr().out
    for bad in ("minutes", "Minutes=1", "minutes=a b", "minutes=" + "1" * 41):
        with pytest.raises(SystemExit):
            tool.main(["--job", "soak", "--repo", str(tmp_path), "--param", bad], env={})
    with pytest.raises(SystemExit):  # a template and a job at once
        tool.main(["--job", "soak", "--template", "smoke", "--repo", str(tmp_path)], env={})
    capsys.readouterr()
