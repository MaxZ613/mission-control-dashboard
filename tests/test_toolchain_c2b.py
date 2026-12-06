"""Stage 5.1 C2b (bug 2, docs/briefs/s5-c2b-task-restart.md): a saved job asks for the pnpm store and the Playwright
browsers only when one of its commands runs pnpm or node; the stage-end checks still need both.

find_toolchain runs over B8b's fake file system (nothing on disk is looked at); the launcher tests use C1a's and B8b's
harnesses (temp git repos, fake jobs), with a toolchain that records the needs it was asked for. Nothing real is started."""
import json
import ntpath

import pytest

from core.agents import jobs, stage_checks
from tests.test_agents_b8b import LOCAL, TOOLS, checks_body, dh, env_with, find as find_b8b, good_fs, passed_review, \
    PATH, WT
from tests.test_jobs_c1a_launcher import jh, port_finder

pytestmark = pytest.mark.timeout(120)

STORE_MESSAGE = "The pnpm store is missing: run pnpm install in the dashboard's frontend once."
BROWSERS_MESSAGE = ("The Playwright browsers are missing: run pnpm exec playwright install chromium in the dashboard's "
                    "frontend, from a normal terminal.")


def bare_fs(*, store=False, browsers=False):
    """The programs only: no pnpm store and no Playwright browsers (the user's real environment, outside the sandbox)."""
    fs = good_fs()
    if not store:
        fs.dirs.discard(ntpath.normcase(LOCAL + "\\pnpm\\store"))
        fs.listing.pop(ntpath.normcase(LOCAL + "\\pnpm\\store"), None)
    if not browsers:
        fs.dirs.discard(ntpath.normcase(LOCAL + "\\ms-playwright"))
        fs.listing.pop(ntpath.normcase(LOCAL + "\\ms-playwright"), None)
    return fs


def find(fs, env=None, **needs):
    from pathlib import Path
    return stage_checks.find_toolchain(Path("C:\\Dash"), env or env_with(PATH), Path(WT), isfile=fs.isfile,
                                       isdir=fs.isdir, listdir=fs.listdir, **needs)


# --- find_toolchain ---------------------------------------------------------------------------------------------------------
def test_by_default_both_are_required_as_before():
    with pytest.raises(stage_checks.ToolchainError) as refused:
        find(bare_fs())
    assert (refused.value.error, refused.value.message) == ("no store", STORE_MESSAGE)
    with pytest.raises(stage_checks.ToolchainError) as refused:
        find(bare_fs(store=True))
    assert (refused.value.error, refused.value.message) == ("no browsers", BROWSERS_MESSAGE)
    assert find_b8b(good_fs()).pnpm_store == LOCAL + "\\pnpm\\store"


def test_needs_are_keyword_only():
    from pathlib import Path
    fs = bare_fs()
    with pytest.raises(TypeError):
        stage_checks.find_toolchain(Path("C:\\Dash"), env_with(PATH), Path(WT), fs.isfile, fs.isdir, fs.listdir,
                                    False, False)


def test_a_toolchain_without_store_or_browsers_has_empty_fields_and_is_not_checked():
    seen = []
    fs = bare_fs()
    real_listdir, real_isdir = fs.listdir, fs.isdir
    fs.listdir = lambda p: seen.append(("listdir", p)) or real_listdir(p)
    fs.isdir = lambda p: seen.append(("isdir", p)) or real_isdir(p)
    tools = find(fs, need_store=False, need_browsers=False)
    assert tools.pnpm_store == "" and tools.browsers == "" and tools.python == "C:\\Dash\\.venv\\Scripts\\python.exe"
    assert tools.node and tools.git and tools.pnpm  # the programs are still found (and checked) as before
    assert seen == []  # neither folder is looked at


def test_each_need_is_checked_on_its_own():
    only_store = find(bare_fs(store=True), need_store=True, need_browsers=False)
    assert only_store.pnpm_store == LOCAL + "\\pnpm\\store" and only_store.browsers == ""
    only_browsers = find(bare_fs(browsers=True), need_store=False, need_browsers=True)
    assert only_browsers.pnpm_store == "" and only_browsers.browsers == LOCAL + "\\ms-playwright"
    with pytest.raises(stage_checks.ToolchainError) as refused:
        find(bare_fs(), need_store=False, need_browsers=True)
    assert refused.value.error == "no browsers"
    with pytest.raises(stage_checks.ToolchainError) as refused:
        find(bare_fs(), need_store=True, need_browsers=False)
    assert refused.value.error == "no store"


def test_without_localappdata_only_a_toolchain_that_needs_neither_is_found():
    env = {k: v for k, v in env_with(PATH).items() if k != "LOCALAPPDATA"}
    assert find(bare_fs(), env, need_store=False, need_browsers=False).pnpm_store == ""
    for needs in ({}, {"need_store": False}, {"need_browsers": False}):
        with pytest.raises(stage_checks.ToolchainError) as refused:
            find(good_fs(), env, **needs)
        assert refused.value.error == "no store"


# --- build_env --------------------------------------------------------------------------------------------------------------
NO_BROWSERS = stage_checks.Toolchain(**{**TOOLS.__dict__, "pnpm_store": "", "browsers": ""})


def test_build_env_leaves_the_browsers_path_out_when_none_were_found(tmp_path):
    env = stage_checks.build_env(NO_BROWSERS, tmp_path, 6)
    assert set(env) == stage_checks.ENV_KEYS - {"PLAYWRIGHT_BROWSERS_PATH"}
    assert stage_checks.build_env(TOOLS, tmp_path, 6)["PLAYWRIGHT_BROWSERS_PATH"] == TOOLS.browsers
    assert set(stage_checks.build_env(TOOLS, tmp_path, 6)) == stage_checks.ENV_KEYS


@pytest.mark.parametrize("env_class", ["sandbox", "real"])
def test_a_job_env_has_no_browsers_path_when_none_were_found(tmp_path, env_class):
    real = {"USERPROFILE": "C:\\Users\\someone", "LOCALAPPDATA": LOCAL, "APPDATA": "C:\\Users\\someone\\AppData\\Roaming"}
    env = jobs.build_env(env_class, NO_BROWSERS, tmp_path, real)
    assert set(env) == jobs.ENV_KEYS - {"PLAYWRIGHT_BROWSERS_PATH"} and "PLAYWRIGHT_BROWSERS_PATH" not in env
    assert set(jobs.build_env(env_class, TOOLS, tmp_path, real)) == jobs.ENV_KEYS


# --- which jobs need them ---------------------------------------------------------------------------------------------------
def job_doc(*argvs, env="sandbox"):
    return {"id": "web", "kind": "job", "title": "Web check", "env": env, "params": {},
            "commands": [{"name": f"step{i}", "argv": list(a), "cwd": "frontend", "timeout_s": 600, "check": "exit"}
                         for i, a in enumerate(argvs)]}


def parse(doc):
    from tests.test_jobs_c1a import parse as c1a_parse
    return c1a_parse(doc)


@pytest.mark.parametrize("argvs,needed", [
    ((["python", "-m", "pytest"],), False),
    ((["git", "status"],), False),
    ((["python", "-V"], ["git", "status"]), False),
    ((["pnpm", "run", "verify"],), True),
    ((["node", "x.mjs"],), True),
    ((["python", "-V"], ["node", "x.mjs"]), True),
])
def test_only_a_command_that_runs_pnpm_or_node_needs_the_store_and_browsers(argvs, needed):
    assert jobs.needs_node_tools(parse(job_doc(*argvs))) is needed


def test_the_committed_python_jobs_need_neither():
    from tests.test_jobs_c1a_launcher import job_files
    for name, text in job_files().items():
        doc = json.loads(text)
        if doc.get("special") is None:
            assert doc["id"] in ("soak", "full-tests") and not jobs.needs_node_tools(parse(doc)), name


@pytest.mark.parametrize("arg", ["{pnpm_store}", "--store-dir={pnpm_store}"])
def test_a_job_can_never_name_the_pnpm_store(arg):
    from core.agents import launcher
    with pytest.raises(launcher.TemplateError):
        parse(job_doc(["pnpm", "install", arg]))


# --- the launcher -------------------------------------------------------------------------------------------------------------
def recording(fs):
    calls = []

    def toolchain(**needs):
        calls.append(needs)
        return find(fs, **needs)
    toolchain.calls = calls
    return toolchain


def test_a_python_only_job_prepares_with_no_store_and_no_browsers(tmp_path):
    toolchain = recording(bare_fs())
    h = jh(tmp_path, toolchain=toolchain)
    status, prepared = h.launcher.prepare({"job_id": "soak", "repo": h.repo_id, "params": {"minutes": 5}},
                                          app_port=port_finder())
    assert status == 200, prepared
    assert toolchain.calls == [{"need_store": False, "need_browsers": False}]
    plan = h.launcher._pending[prepared["launch_id"]].script
    assert plan.tools.pnpm_store == "" and plan.tools.browsers == ""


def test_a_job_that_runs_pnpm_still_gets_the_store_message(tmp_path):
    toolchain = recording(bare_fs())
    doc = job_doc(["pnpm", "run", "verify"])
    h = jh(tmp_path, toolchain=toolchain, extra={"pipeline-templates/jobs/web.json": json.dumps(doc, indent=2) + "\n"})
    status, answer = h.launcher.prepare({"job_id": "web", "repo": h.repo_id, "params": {}})
    assert (status, answer["error"], answer["message"]) == (503, "no toolchain", STORE_MESSAGE)
    assert toolchain.calls == [{"need_store": True, "need_browsers": True}]


def test_the_stage_end_checks_still_refuse_without_the_store(tmp_path):
    toolchain = recording(bare_fs(browsers=True))
    h = dh(tmp_path, toolchain=toolchain)
    _, rev = passed_review(h)
    status, answer = h.launcher.prepare(checks_body(h, rev))
    assert (status, answer["error"], answer["message"]) == (503, "no toolchain", STORE_MESSAGE)
    assert toolchain.calls == [{}]  # the checks ask with the defaults: both needed
