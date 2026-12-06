"""Stage 4 B8b: scores, script runs and the stage-end checks (docs/briefs/s4-b8b-scores.md; its Draft 2 wins).

The real launcher over temp git repos with B7's fakes: no real claude, no real job, no real pnpm/pytest/playwright. The
stage-end checks' toolchain is injected (the real one refuses under tests, proven below), FakeJobs "runs" each command by
writing an output tail into its stdout file. The ingest route runs over a real channel server on a test port (a5's
harness). LOCALAPPDATA, USERPROFILE and HOME point into the test's temp folder (B7's autouse fixture)."""
import ast
import dataclasses
import json
import math
import ntpath
import os
import socket
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from core.agents import agents_settings

from core.agents import api, channel, hook_ingest, launch_jobs, launcher, schema, script_report, stage_checks
from core.agents import projections as pj
from core.agents.store import Store, to_ts
from tests import agents_a5_fixtures as a5
from tests.test_agents_b7 import H, NOW, SALT, _temp_home, approve, by_type, commit_files, git, result, tjson  # noqa: F401
from tests.test_agents_b8a import BRIEF, GoneJobs, committed_templates, implement, review, step

pytestmark = pytest.mark.timeout(120)  # real git launches; each agent git call also checks the repo's config (SG): process starts on this PC sometimes stall

ROOT = Path(__file__).resolve().parent.parent
SECRET = "PL" "ANTED-B8B-SECRET-7c2e"
TOOLS = stage_checks.Toolchain(
    python="C:\\Dash\\.venv\\Scripts\\python.exe", node="C:\\Program Files\\nodejs\\node.exe",
    git="C:\\Program Files\\Git\\cmd\\git.exe", pnpm=("C:\\Users\\someone\\AppData\\Local\\pnpm\\pnpm.exe",),
    pnpm_store="C:\\Users\\someone\\AppData\\Local\\pnpm\\store\\v11", browsers="C:\\Users\\someone\\AppData\\Local\\ms-playwright",
    comspec="C:\\Windows\\System32\\cmd.exe", system_root="C:\\Windows")
PYTEST_OUT = b"....\x1b[32m\n= 1234 passed, 3 skipped, 2 warnings in 300.12s (0:05:00) =\n"
VERIFY_OUT = b" Test Files  80 passed (80)\n      Tests  512 passed (512)\n   Duration  40.2s\n"
E2E_OUT = b"  [chromium] ok\n\n  40 passed (2.1m)\n  1 flaky\n"
OUTPUTS = {"install": b"Done in 3s\n", "pytest": PYTEST_OUT, "verify": VERIFY_OUT, "e2e": E2E_OUT}


# --- harness: the launch repo IS the dashboard (L5) -----------------------------------------------------------------------------
def dh(tmp_path, *, toolchain=lambda: TOOLS, port_free=lambda port: True, **kw) -> H:
    files = {f"pipeline-templates/{d['id']}.json": tjson(d) for d in committed_templates()}
    files.update({"README.md": "x", BRIEF: "brief", ".gitignore": ".venv/\n"})
    h = H(tmp_path, launch_files=files, jobs=kw.pop("jobs", None) or GoneJobs(), start=False, **kw)
    h.launcher.dashboard = h.work  # the launch repo is the dashboard's own checkout (by id and path)
    h.launcher.toolchain = toolchain
    h.launcher.port_free = port_free
    h.launcher.start()
    return h


def passed_review(h, implement_write=implement):
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement_write)
    _, rev = step(h, "second-reviewer", parent=impl.launch_id, write=review("pass", (0, 0, 1)))
    return impl, rev


def checks_body(h, rev, **over):
    body = {"template_id": "stage-end-checks", "repo": h.repo_id, "params": {}, "parent_launch": rev.launch_id}
    body.update(over)
    return body


def start_checks(h, rev, **over):
    status, prepared = h.launcher.prepare(checks_body(h, rev, **over))
    assert status == 200, prepared
    status, body = h.commit(prepared)
    assert status == 200, body
    return prepared, h.record(prepared["launch_id"])


def finish_current(h, output=b"", code=0):
    h.jobs.finish(h.jobs.spawned[-1]["pid"], output, code=code)
    h.launcher.tick()


def run_all(h, record, codes=None):
    codes = codes or {}
    for name in ("install", "pytest", "verify", "e2e"):
        if record.status == "ended":
            break
        finish_current(h, OUTPUTS[name], codes.get(name, 0))


# --- schema (H5 bounds, M5, M6) -------------------------------------------------------------------------------------------------
def score_event(data, **over):
    base = {"source": "client", "dataset_id": "calendar-v1", "metrics": {"accuracy": 0.9}}
    base.update(data)
    kw = dict(agent_kind="script", native_key="run:x:score:0", ts="2026-11-20T12:00:00.000Z",
              observed_ts="2026-11-20T12:00:00.000Z", run_id=schema.make_run_id("script", str(uuid.uuid4())),
              data=base, source_kind="script.client", adapter_version="1.0.0", auth="ingest-token")
    kw.update(over)
    return schema.build_event("eval.score", **kw)


def test_the_schema_knows_scripts_scores_and_checks():
    assert "script" in schema.AGENT_KINDS and "iteration" in schema.LINK and "ingest-token" in schema.AUTH
    assert "script.client" in schema.SOURCE_KINDS and "checks.command" in schema.LAUNCH_TYPES
    for etype in ("eval.score", "harness.proposed", "harness.accepted", "harness.rejected", "checks.command"):
        assert etype in schema.EVENT_TYPES and etype in schema.NATIVE_KEY
    full = score_event({"dataset_version": "2026-11", "split": "holdout", "checks": {"parses": True},
                        "primary": "accuracy", "direction": "higher", "item_key": SALT.hash("i"), "slice": "hard cases",
                        "artifact_path": "out/run1.json", "artifact_hash": "a" * 64})
    assert full["data"]["split"] == "holdout"


@pytest.mark.parametrize("bad", [
    {"primary": "recall"},  # not one of its metrics
    {"metrics": {f"m{i}": 1 for i in range(33)}},  # more than 32
    {"metrics": {"Accuracy": 1}},  # a name outside [a-z0-9_]
    {"metrics": {"a" * 41: 1}},
    {"metrics": {"x": math.inf}}, {"metrics": {"x": math.nan}}, {"metrics": {"x": True}}, {"metrics": {"x": "1"}},
    {"metrics": {"x": 10 ** 13}}, {"metrics": {}},
    {"metrics": {"x": 10 ** 400}}, {"metrics": {"x": -(10 ** 400)}},  # b9b B5: a SchemaError, never OverflowError
    {"checks": {"x": 1}}, {"checks": {f"c{i}": True for i in range(33)}},
    {"split": "validation"}, {"direction": "up"}, {"source": "dashboard2"},
    {"artifact_hash": "A" * 64}, {"artifact_hash": "a" * 63},
    {"item_key": "b" * 64},  # a raw sha256: an M_ID must be reduced (the collector salts it)
    {"slice": "a/b"}, {"artifact_path": "../x"}, {"artifact_path": "C:/x"},
    {"dataset_id": "Stage End"}, {"immutable_hash": "a" * 64},  # an unknown field
])
def test_eval_score_bounds_refuse(bad):
    with pytest.raises(schema.SchemaError):
        score_event(bad)


def test_run_launched_needs_no_permission_mode_for_a_script_and_checks_command_is_bounded():
    data = {"launch_id": str(uuid.uuid4()), "template_id": "stage-end-checks", "template_version": "a" * 64,
            "base_commit": "b" * 40, "repo": SALT.hash("r"), "limits": {"wall_s": 7200, "max_runs": 3},
            "session_id": str(uuid.uuid4()), "may_run_commands": True, "kind": "script", "params": {"slot": 6}}
    schema.build_event("run.launched", agent_kind="script", native_key="launch:x", ts=to_ts(NOW), observed_ts=to_ts(NOW),
                       run_id=str(uuid.uuid4()), data=data, source_kind="launcher", adapter_version="1.0.0",
                       auth="internal")
    good = {"launch_id": str(uuid.uuid4()), "index": 0, "name": "pytest", "check": True,
            "argv": ["{python}", "-m", "pytest"], "exit_code": 0, "counts": {"pytest_passed": 3}}
    schema.build_event("checks.command", agent_kind="script", native_key="launch:x:command:0", ts=to_ts(NOW),
                       observed_ts=to_ts(NOW), run_id=str(uuid.uuid4()), data=good, source_kind="launcher",
                       adapter_version="1.0.0", auth="internal")
    for bad in ({"argv": ["python", "-c", "print(1) # x"]}, {"argv": []}, {"counts": {"x": -1}}, {"index": 16},
                {"name": "Py Test"}, {"output": SECRET}):
        with pytest.raises(schema.SchemaError):
            schema.build_event("checks.command", agent_kind="script", native_key="launch:x:command:0", ts=to_ts(NOW),
                               observed_ts=to_ts(NOW), run_id=str(uuid.uuid4()), data={**good, **bad},
                               source_kind="launcher", adapter_version="1.0.0", auth="internal")


# --- the template (H6) --------------------------------------------------------------------------------------------------------
def checks_doc(**over):
    doc = json.loads((ROOT / "pipeline-templates" / "stage-end-checks.json").read_text(encoding="utf-8"))
    doc.update(over)
    return doc


def parse(doc, expect="stage-end-checks"):
    return launcher.parse_template(json.dumps(doc).encode(), expect)


def test_the_committed_checks_template_is_a_script_of_absolute_tools_with_timeouts():
    t = launcher.parse_template((ROOT / "pipeline-templates" / "stage-end-checks.json").read_bytes(), "stage-end-checks")
    assert isinstance(t, stage_checks.ScriptTemplate) and t.kind == "script" and t.models == () and t.may_run_commands
    assert [c.name for c in t.commands] == ["install", "pytest", "verify", "e2e"]
    assert [c.check for c in t.commands] == [None, "pytest", "verify", "e2e"]
    assert t.commands[0].argv == ("pnpm", "install", "--frozen-lockfile", "--offline", "--store-dir", "{pnpm_store}",
                                  "--package-import-method=copy")  # copies: never a hard link into the user's store
    assert [c.timeout_s for c in t.commands] == [300, 3000, 900, 2400]  # full pytest measured 21-38 min
    assert t.timeout_total + stage_checks.WALL_MARGIN_S <= launcher.WALL_DEFAULT_S  # it fits the default wall limit
    assert all(c.argv[0] in stage_checks.TOOLS for c in t.commands)


def cmd(**over):
    base = {"name": "pytest", "check": "pytest", "argv": ["python", "-m", "pytest"], "cwd": ".", "timeout_s": 60}
    base.update(over)
    return base


@pytest.mark.parametrize("commands", [
    [cmd(argv=["cmd", "/c", "pytest"])], [cmd(argv=["powershell", "-c", "x"])], [cmd(argv=["bash", "x"])],
    [cmd(argv=["C:\\tools\\python.exe", "-m", "pytest"])], [cmd(argv=["python", "-c", "import os"])],
    [cmd(argv=["node", "-e", "1"])], [cmd(argv=["pnpm", "dlx", "x"])], [cmd(argv=["pnpm", "exec", "x"])],
    [cmd(argv=["python", "{brief_path}"])], [cmd(argv=["python", "x{y}"])], [cmd(argv=["python", "a;b"])],
    [cmd(argv=["python", "../x.py"])], [cmd(argv=["git", "-c", "core.hooksPath=x"])],
    [cmd(cwd="..")], [cmd(cwd="frontend/..")], [cmd(timeout_s=5)], [cmd(timeout_s=7201)], [cmd(timeout_s="60")],
    [cmd(check="ruff")], [cmd(env={"A": "1"})], [cmd(name="Py Test")], [cmd(), cmd()],
    [cmd(check=None)],  # no check at all
    [],
])
def test_a_script_template_outside_its_rules_is_refused(commands):
    with pytest.raises(launcher.TemplateError):
        parse(checks_doc(commands=commands))


def test_only_the_checks_template_may_be_a_script_and_its_keys_are_fixed():
    with pytest.raises(launcher.TemplateError):
        parse(checks_doc(id="smoke"), "smoke")
    with pytest.raises(launcher.TemplateError):
        parse(checks_doc(prompt="x"))
    with pytest.raises(launcher.TemplateError):
        parse(checks_doc(kind="agent"))
    agentish = checks_doc()
    del agentish["kind"]
    with pytest.raises(launcher.TemplateError):  # without kind it is an agent template, and lacks every agent key
        parse(agentish)


# --- the toolchain (H1, H3) and the environment (H4) ----------------------------------------------------------------------------
class FS:
    """A fake file system for find_toolchain: a set of files and folders (case-insensitive like Windows)."""

    def __init__(self, files=(), dirs=()):
        self.files = {ntpath.normcase(f) for f in files}
        self.dirs = {ntpath.normcase(d) for d in dirs}
        self.listing = {}

    def isfile(self, path):
        return ntpath.normcase(ntpath.normpath(path)) in self.files

    def isdir(self, path):
        return ntpath.normcase(ntpath.normpath(path)) in self.dirs

    def listdir(self, path):
        return self.listing.get(ntpath.normcase(ntpath.normpath(path)), [])


LOCAL = "C:\\Users\\someone\\AppData\\Local"
WT = LOCAL + "\\MissionControl\\worktrees"


def good_fs(**extra):
    fs = FS(files=["C:\\Dash\\.venv\\Scripts\\python.exe", "C:\\Program Files\\nodejs\\node.exe",
                   "C:\\Program Files\\Git\\cmd\\git.exe", LOCAL + "\\pnpm\\pnpm.exe", "C:\\Windows\\System32\\cmd.exe"],
            dirs=[LOCAL + "\\pnpm\\store", LOCAL + "\\ms-playwright"])
    fs.listing = {ntpath.normcase(LOCAL + "\\pnpm\\store"): ["v10", "v11", "junk"],
                  ntpath.normcase(LOCAL + "\\ms-playwright"): ["chromium-1254", "ffmpeg"]}
    for key, value in extra.items():
        setattr(fs, key, value)
    return fs


def env_with(path):
    return {"PATH": path, "SystemRoot": "C:\\Windows", "LOCALAPPDATA": LOCAL, "USERPROFILE": "C:\\Users\\someone"}


PATH = "C:\\Program Files\\nodejs;C:\\Program Files\\Git\\cmd;" + LOCAL + "\\pnpm"


def find(fs, path=PATH, dashboard="C:\\Dash"):
    return stage_checks.find_toolchain(Path(dashboard), env_with(path), Path(WT), isfile=fs.isfile, isdir=fs.isdir,
                                       listdir=fs.listdir)


def test_the_toolchain_is_absolute_programs_outside_any_worktree():
    tools = find(good_fs())
    assert tools.python == "C:\\Dash\\.venv\\Scripts\\python.exe"  # the main checkout's venv (H3)
    assert tools.node == "C:\\Program Files\\nodejs\\node.exe" and tools.git == "C:\\Program Files\\Git\\cmd\\git.exe"
    assert tools.pnpm == (LOCAL + "\\pnpm\\pnpm.exe",) and tools.pnpm_store == LOCAL + "\\pnpm\\store"  # the root: pnpm picks vN
    assert tools.browsers == LOCAL + "\\ms-playwright" and tools.comspec == "C:\\Windows\\System32\\cmd.exe"


def test_a_planted_tool_in_a_worktree_or_a_relative_path_entry_is_never_used():
    planted = [WT + "\\h_abc\\mc-1234\\node.exe", WT + "\\h_abc\\mc-1234\\git.exe", WT + "\\h_abc\\mc-1234\\pnpm.exe",
               "C:\\Repo\\.claude\\worktrees\\x\\node.exe", "node.exe", ".\\git.exe", "bin\\node.exe"]
    fs = good_fs()
    fs.files |= {ntpath.normcase(p) for p in planted}
    path = ";".join([".", "bin", WT + "\\h_abc\\mc-1234", "C:\\Repo\\.claude\\worktrees\\x", PATH])
    tools = find(fs, path)
    assert tools.node == "C:\\Program Files\\nodejs\\node.exe" and tools.git.startswith("C:\\Program Files")
    assert tools.pnpm == (LOCAL + "\\pnpm\\pnpm.exe",)
    assert all(not f.lower().startswith(WT.lower()) and ".claude" not in f.lower() for f in tools.folders())
    assert "." not in tools.folders() and all(ntpath.isabs(f) for f in tools.folders())


def test_the_python_is_the_main_checkout_s_never_a_worktree_s():
    fs = good_fs()
    with pytest.raises(stage_checks.ToolchainError):  # a dashboard folder inside the worktrees root is refused
        find(fs, dashboard=WT + "\\h_abc\\mc-1234")
    fs.files.discard(ntpath.normcase("C:\\Dash\\.venv\\Scripts\\python.exe"))
    with pytest.raises(stage_checks.ToolchainError) as refused:
        find(fs)
    assert refused.value.error == "no python"


def test_a_pnpm_shim_runs_as_node_and_its_pnpm_cjs_and_a_bare_cmd_is_refused():
    fs = good_fs()
    fs.files.discard(ntpath.normcase(LOCAL + "\\pnpm\\pnpm.exe"))
    fs.files |= {ntpath.normcase(LOCAL + "\\pnpm\\pnpm.cmd"),
                 ntpath.normcase(LOCAL + "\\pnpm\\node_modules\\pnpm\\bin\\pnpm.cjs")}
    tools = find(fs)
    assert tools.pnpm == ("C:\\Program Files\\nodejs\\node.exe", LOCAL + "\\pnpm\\node_modules\\pnpm\\bin\\pnpm.cjs")
    fs.files.discard(ntpath.normcase(LOCAL + "\\pnpm\\node_modules\\pnpm\\bin\\pnpm.cjs"))
    with pytest.raises(stage_checks.ToolchainError):
        find(fs)  # a .cmd is never the top-level program
    shim = good_fs()  # an .exe with a .shim beside it (scoop) is a shim too
    shim.files.add(ntpath.normcase(LOCAL + "\\pnpm\\pnpm.shim"))
    with pytest.raises(stage_checks.ToolchainError):
        find(shim)


@pytest.mark.parametrize("missing,error", [("store", "no store"), ("browsers", "no browsers"), ("cmd", "no comspec"),
                                           ("node", "no node"), ("git", "no git"), ("pnpm", "no pnpm")])
def test_prepare_s_toolchain_refuses_with_a_fixed_error_when_something_is_missing(missing, error):
    fs = good_fs()
    if missing == "store":
        fs.listing[ntpath.normcase(LOCAL + "\\pnpm\\store")] = ["junk"]
    elif missing == "browsers":
        fs.listing[ntpath.normcase(LOCAL + "\\ms-playwright")] = ["ffmpeg"]
    else:
        target = {"cmd": "C:\\Windows\\System32\\cmd.exe", "node": "C:\\Program Files\\nodejs\\node.exe",
                  "git": "C:\\Program Files\\Git\\cmd\\git.exe", "pnpm": LOCAL + "\\pnpm\\pnpm.exe"}[missing]
        fs.files.discard(ntpath.normcase(target))
    with pytest.raises(stage_checks.ToolchainError) as refused:
        find(fs)
    assert refused.value.error == error and LOCAL not in refused.value.message


@pytest.mark.parametrize("path", ["C:\\x\\run.cmd", "C:\\x\\run.bat", "C:\\x\\run.ps1", "C:\\Windows\\System32\\cmd.exe",
                                  "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe", "C:\\x\\pwsh.exe",
                                  "C:\\x\\pnpm", "relative\\node.exe", "\\\\server\\share\\node.exe", WT + "\\a\\node.exe"])
def test_a_script_shell_relative_share_or_worktree_program_is_never_top_level(path):
    assert not stage_checks.top_level_ok(path, WT)


def test_the_child_environment_is_new_and_holds_only_the_allowlist(tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "MC_COLLECTOR_PORT", "OPENAI_API_KEY", "DASHBOARD_SECRET"):
        monkeypatch.setenv(name, SECRET)
    env = stage_checks.build_env(TOOLS, tmp_path / "t", 6)
    assert set(env) == stage_checks.ENV_KEYS
    assert SECRET not in json.dumps(env)
    assert env["VITE_PORT"] == "5179" and env["DEMO_PORT"] == "8106" and env["CI"] == "1"
    assert env["NoDefaultCurrentDirectoryInExePath"] == "1" and env["DASHBOARD_PYTHON"] == TOOLS.python
    assert env["PLAYWRIGHT_BROWSERS_PATH"] == TOOLS.browsers and env["ComSpec"] == TOOLS.comspec
    for key in ("USERPROFILE", "HOME", "TEMP", "TMP", "LOCALAPPDATA", "APPDATA"):
        assert env[key].startswith(str(tmp_path / "t"))  # a temp home: no user config or token file by variable
    assert all(ntpath.isabs(p) and p != "." for p in env["PATH"].split(";"))


# --- counts (bounded parsers over the run's own output) -----------------------------------------------------------------------
def test_counts_are_read_from_the_last_summary_line_of_each_check():
    assert stage_checks.parse_counts("pytest", b"= 1 passed in 1s =\n" + PYTEST_OUT) == {
        "pytest_passed": 1234, "pytest_skipped": 3}
    assert stage_checks.parse_counts("pytest", b"= 3 failed, 10 passed, 1 error in 9.5s =\n") == {
        "pytest_failed": 3, "pytest_passed": 10, "pytest_errors": 1}
    assert stage_checks.parse_counts("verify", VERIFY_OUT) == {"vitest_passed": 512}
    assert stage_checks.parse_counts("verify", b"      Tests  2 failed | 510 passed (512)\n") == {
        "vitest_failed": 2, "vitest_passed": 510}
    assert stage_checks.parse_counts("e2e", E2E_OUT) == {"e2e_passed": 40, "e2e_flaky": 1}
    assert stage_checks.parse_counts("e2e", b"  1 failed\n    [chromium] x\n  39 passed (1m)\n") == {
        "e2e_failed": 1, "e2e_passed": 39}


@pytest.mark.parametrize("check", ["pytest", "verify", "e2e"])
def test_hostile_output_never_breaks_the_parser(check):
    for tail in (b"", b"\xff\xfe\x00garbage", b"x" * 70_000, (b"1 passed " * 5000) + b"in 1s",
                 b"\x1b[999999999999m" * 1000, b"= 99999999999 passed in 1s =\n", "Tests  ünïcode".encode()):
        counts = stage_checks.parse_counts(check, tail)
        assert isinstance(counts, dict) and all(0 <= v <= 10 ** 7 for v in counts.values())
    assert stage_checks.parse_counts(check, b"no summary here\n") == {}


def test_the_parser_reads_only_a_bounded_tail(tmp_path):
    path = tmp_path / "out.log"
    path.write_bytes(b"A" * (stage_checks.TAIL_BYTES * 3) + b"\n= 7 passed in 1s =\n")
    tail = stage_checks.read_tail(path)
    assert len(tail) == stage_checks.TAIL_BYTES and stage_checks.parse_counts("pytest", tail) == {"pytest_passed": 7}
    assert stage_checks.read_tail(tmp_path / "missing") == b""


# --- the slot (L14) ---------------------------------------------------------------------------------------------------------
def test_a_slot_is_one_no_live_launch_holds_with_both_ports_free():
    assert stage_checks.pick_slot(set(), lambda p: True) == 1
    assert stage_checks.pick_slot({1, 2}, lambda p: True) == 3
    assert stage_checks.pick_slot(set(), lambda p: p not in (5174, 8102)) == 3  # 1's Vite and 2's demo port are taken
    assert stage_checks.pick_slot(set(range(1, 10)), lambda p: True) is None
    assert stage_checks.pick_slot(set(), lambda p: True, prefer=6) == 6


def test_the_real_port_probe_sees_a_listener():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        assert not stage_checks.port_free(sock.getsockname()[1])
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert stage_checks.port_free(port)


# --- the launcher: prepare (H1-H4, H6, M8, M9, L5, L14) -------------------------------------------------------------------------
def test_a_passing_review_in_the_dashboard_s_repo_offers_the_checks_and_a_changes_verdict_does_not(tmp_path):
    h = dh(tmp_path)
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, write=implement)
    _, rev = step(h, "second-reviewer", parent=impl.launch_id, write=review("changes"))
    items = {i["launch_id"]: i for i in h.launcher.snapshot()["launches"]}
    assert items[rev.launch_id]["next"]["template_id"] == "fix-round"
    status, body = h.launcher.prepare(checks_body(h, rev))
    assert status == 409 and body["error"] == "not passed"
    h2 = dh(tmp_path / "b")
    _, rev2 = passed_review(h2)
    items = {i["launch_id"]: i for i in h2.launcher.snapshot()["launches"]}
    assert items[rev2.launch_id]["next"] == {"template_id": "stage-end-checks", "parent_launch": rev2.launch_id}


def test_the_summary_lists_every_resolved_argv_the_worktree_and_the_any_command_class(tmp_path, monkeypatch):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    status, prepared = h.launcher.prepare(checks_body(h, rev, privacy="off"))
    assert status == 200 and prepared["may_run_commands"] is True
    summary = prepared["summary"]
    assert "Runs code from the worktree (any-command class)" in summary
    assert "The allowlists cover only the top-level programs above, not what the code under test runs" in summary
    assert (f"  > {TOOLS.pnpm[0]} install --frozen-lockfile --offline --store-dir {TOOLS.pnpm_store} "
            "--package-import-method=copy") in summary
    assert f"  > {TOOLS.python} -m pytest -q" in summary
    assert f"  > {TOOLS.pnpm[0]} verify" in summary and f"  > {TOOLS.pnpm[0]} e2e" in summary
    record = h.launcher._pending[prepared["launch_id"]].record
    assert f"Worktree: {record.worktree}" in summary and f"Base commit: {rev.base_commit}" in summary
    assert "Time: the commands' timeouts 6600 s plus 300 s; wall limit 7200 s" in summary
    assert "Dev-server slot: 1 (Vite 5174, demo 8101)" in summary
    assert api.SUMMARY_RX.fullmatch(summary)
    monkeypatch.setenv("USERPROFILE", "C:\\Users\\someone")  # the fake toolchain sits under this profile
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))  # and the worktrees under this app-data folder
    semi = h.launcher.prepare(checks_body(h, rev, privacy="semi"))[1]["summary"]
    assert "C:\\Users\\someone" not in semi and "%USERPROFILE%\\AppData\\Local\\pnpm\\pnpm.exe install" in semi
    assert str(tmp_path) not in semi  # the worktree under LOCALAPPDATA is named by the variable
    assert "model" not in record.model and record.kind == "script" and record.max_turns == 0


@pytest.mark.parametrize("over,status,error", [
    ({"model": "opus"}, 400, "invalid model"), ({"params": {"slot": 2}}, 400, "invalid params"),
    ({"base": "HEAD"}, 400, "invalid request"), ({"resume_from": str(uuid.uuid4())}, 400, "invalid request"),
    ({"template_version": "0" * 64}, 409, "version mismatch"), ({"parent_launch": None}, 409, "out of order"),
])
def test_a_checks_prepare_outside_its_shape_is_refused(tmp_path, over, status, error):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    body = checks_body(h, rev, **over)
    if body.get("parent_launch") is None:
        del body["parent_launch"]
    got, answer = h.launcher.prepare(body)
    assert (got, answer["error"]) == (status, error)
    assert not h.launcher._pending


def test_no_toolchain_or_a_missing_tool_answers_503_with_a_fixed_message(tmp_path):
    h = dh(tmp_path, toolchain=None)
    _, rev = passed_review(h)
    assert h.launcher.prepare(checks_body(h, rev))[1]["error"] == "no toolchain"

    def missing():
        raise stage_checks.ToolchainError("no browsers", "The Playwright browsers are missing: run pnpm exec "
                                                          "playwright install chromium in the dashboard's frontend, "
                                                          "from a normal terminal.")
    h.launcher.toolchain = missing
    status, body = h.launcher.prepare(checks_body(h, rev))
    assert status == 503 and body["error"] == "no toolchain" and "Playwright browsers are missing" in body["message"]
    assert api.LAUNCH_MESSAGE_RX.fullmatch(body["message"])


def test_prepare_refuses_when_the_timeouts_and_margin_exceed_the_wall_limit(tmp_path):
    h = dh(tmp_path, wall_s=5400)
    _, rev = passed_review(h)
    status, body = h.launcher.prepare(checks_body(h, rev))
    assert status == 409 and body["error"] == "wall too short"
    assert "5400 s" in body["message"] and "(5400 s)" in body["message"] and "Launch & approvals" in body["message"]
    assert api.LAUNCH_MESSAGE_RX.fullmatch(body["message"])


def test_the_checks_count_toward_max_runs_and_take_a_free_slot(tmp_path):
    h = dh(tmp_path, max_runs=1)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    assert record.status == "running" and record.params == {"slot": 1}
    status, body = h.launcher.prepare(checks_body(h, rev))
    assert status == 409 and body["error"] == "limit reached"


def test_a_slot_held_by_a_live_launch_or_a_busy_port_is_skipped_and_the_start_probes_again(tmp_path):
    busy = set()
    h = dh(tmp_path, port_free=lambda port: port not in busy)
    _, impl = step(h, "implementer", params={"brief_path": BRIEF, "slot": 1}, write=implement)
    _, rev = step(h, "second-reviewer", parent=impl.launch_id, write=review("pass", (0, 0, 0)))
    held = step(h, "implementer", params={"brief_path": BRIEF, "slot": 2}, finish=False)[1]  # live: holds slot 2
    assert held.status == "running"
    busy.update({5174})  # slot 1's Vite port is taken
    status, prepared = h.launcher.prepare(checks_body(h, rev))
    assert status == 200 and "Dev-server slot: 3" in prepared["summary"]
    busy.update({8103})  # slot 3's demo port is taken before the start: another free slot is picked
    h.commit(prepared)
    record = h.record(prepared["launch_id"])
    assert record.params == {"slot": 4} and h.jobs.spawned[-1]["env"]["VITE_PORT"] == "5177"
    launched = [e for e in by_type(h.events, "run.launched") if e["data"]["launch_id"] == record.launch_id]
    assert launched[-1]["data"]["params"] == {"slot": 4}


# --- the launcher: the run (H2-H4, M8, M10) ------------------------------------------------------------------------------------
def test_the_checks_run_each_command_with_absolute_tools_in_a_fresh_worktree_at_the_snapshot(tmp_path):
    h = dh(tmp_path)
    impl, rev = passed_review(h)
    _, record = start_checks(h, rev)
    assert record.worktree != impl.worktree and git(Path(record.worktree), "rev-parse", "HEAD") == rev.base_commit
    first = h.jobs.spawned[-1]
    assert first["argv"] == [TOOLS.pnpm[0], "install", "--frozen-lockfile", "--offline", "--store-dir", TOOLS.pnpm_store,
                             "--package-import-method=copy"]
    assert first["cwd"] == str(Path(record.worktree) / "frontend") and first["stdin"].closed
    assert set(first["env"]) == stage_checks.ENV_KEYS and first["flags"] == launch_jobs.CREATE_BREAKAWAY_FROM_JOB
    temp = h.launcher.folder / f"checks-{record.launch_id}"
    assert temp.is_dir() and first["env"]["USERPROFILE"] == str(temp / "home")
    run_all(h, record)
    argvs = [s["argv"] for s in h.jobs.spawned[-4:]]
    assert argvs[1] == [TOOLS.python, "-m", "pytest", "-q"] and argvs[2] == [TOOLS.pnpm[0], "verify"]
    assert h.jobs.spawned[-3]["cwd"] == record.worktree
    assert record.status == "ended" and record.end_reason == "completed" and record.outcome == "success"
    assert record.checks_passed is True and not temp.exists()  # the temp folder (and every output tail) is gone
    assert [c["exit_code"] for c in record.commands] == [0, 0, 0, 0]
    assert record.commands[1]["counts"] == {"pytest_passed": 1234, "pytest_skipped": 3}
    mine = [e for e in h.events if e["run_id"] == record.run_id]
    assert {e["agent"]["kind"] for e in mine} == {"script"} and {e["source"]["kind"] for e in mine} == {"launcher"}
    assert [e["data"]["name"] for e in by_type(mine, "checks.command")] == ["install", "pytest", "verify", "e2e"]
    score = by_type(mine, "eval.score")[0]["data"]
    assert score["source"] == "dashboard" and score["dataset_id"] == "stage-end-checks"
    assert score["parsed_from"] == "run_output" and score["checks"] == {"pytest": True, "verify": True, "e2e": True}
    assert score["metrics"] == {"pytest_passed": 1234, "pytest_skipped": 3, "vitest_passed": 512, "e2e_passed": 40,
                                "e2e_flaky": 1, "checks_passed": 3, "checks_total": 3}
    started = by_type(mine, "run.started")[0]["data"]
    assert started["script_name"] == "stage-end-checks" and by_type(mine, "run.ended")[0]["data"]["outcome"] == "success"
    launched = by_type(mine, "run.launched")[0]["data"]
    assert launched["kind"] == "script" and launched["may_run_commands"] is True and "model" not in launched
    assert "permission_mode" not in launched and launched["step"] == "stage-end-checks"
    item = {i["launch_id"]: i for i in h.launcher.snapshot()["launches"]}[record.launch_id]
    assert item["kind"] == "script" and item["checks_passed"] is True and item["next"] is None
    for text in (json.dumps(h.events), json.dumps(h.launcher.snapshot())):
        assert "1234 passed" not in text and "Done in 3s" not in text  # counts, never output text


def test_a_failed_check_fails_the_checks_and_the_rest_still_run(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    run_all(h, record, {"pytest": 1})
    assert len(h.jobs.spawned) and [c["exit_code"] for c in record.commands] == [0, 1, 0, 0]
    assert record.checks_passed is False and record.outcome == "fail" and record.end_reason == "completed"
    score = by_type(h.events, "eval.score")[-1]["data"]
    assert score["checks"] == {"pytest": False, "verify": True, "e2e": True} and score["metrics"]["checks_passed"] == 2


def test_a_failed_setup_skips_the_rest(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    spawned = len(h.jobs.spawned)
    finish_current(h, b"ERR_PNPM_NO_OFFLINE_TARBALL " + SECRET.encode(), 1)
    assert record.status == "ended" and len(h.jobs.spawned) == spawned
    assert [c["skipped"] for c in record.commands] == [False, True, True, True]
    assert record.checks_passed is False and SECRET not in json.dumps(h.events)


def test_a_command_past_its_timeout_ends_its_tree_and_the_next_command_runs(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    finish_current(h, OUTPUTS["install"])
    h.clock.advance(3001)  # pytest's timeout is 3000 s
    h.launcher.tick()
    assert h.jobs.terminated[-1] == launch_jobs.job_name(record.launch_id)
    h.launcher.tick()  # the terminated process has exited: its result is read, verify starts
    assert record.commands[1]["timed_out"] is True and h.jobs.spawned[-1]["argv"][-1] == "verify"
    run_all(h, record)
    assert record.checks_passed is False


def test_an_output_past_its_cap_ends_the_command(tmp_path, monkeypatch):
    monkeypatch.setattr(stage_checks, "MAX_OUTPUT_BYTES", 10)
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    Path(h.jobs.procs[h.jobs.spawned[-1]["pid"]]["out"]).write_bytes(b"x" * 11)
    h.launcher.tick()
    assert h.jobs.terminated[-1] == launch_jobs.job_name(record.launch_id)


def test_stop_ends_the_whole_job_and_skips_the_rest(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    finish_current(h, OUTPUTS["install"])
    status, _ = h.launcher.stop({"launch_id": record.launch_id})
    assert status == 200 and h.jobs.terminated[-1] == launch_jobs.job_name(record.launch_id)
    h.launcher.tick()
    assert record.status == "ended" and record.end_reason == "stopped" and record.outcome == "cancelled"
    assert [c["skipped"] for c in record.commands] == [False, False, True, True] and record.checks_passed is False
    assert not (h.launcher.folder / f"checks-{record.launch_id}").exists()


def test_the_wall_limit_stops_the_checks(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    for name in ("install", "pytest", "verify"):
        h.clock.advance(1700)
        finish_current(h, OUTPUTS[name])
    h.clock.advance(2200)  # 5100 s plus this: past the 7200 s wall (and inside e2e's own 2400 s timeout)
    h.launcher.tick()
    h.launcher.tick()
    assert record.end_reason == "limit" and record.stop_by == "limit"


def test_a_collector_restart_ends_a_running_checks_run_as_lost(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    temp = h.launcher.folder / f"checks-{record.launch_id}"
    assert temp.is_dir()
    again = launcher.Launcher(h.launcher.folder, settings_path=h.settings_path, dashboard=h.work, git=launcher.GitRunner(),
                              jobs=h.jobs, cli=lambda: None, presence=h.presence, emit=h.events.extend,
                              hash_value=SALT.hash, wall=h.clock.wall, mono=h.clock.mono, start=lambda fn: fn(),
                              toolchain=lambda: TOOLS, port_free=lambda p: True)
    again.start()
    found = again._records[record.launch_id]
    assert found.status == "ended" and found.end_reason == "lost" and not temp.exists()
    # b9b B3: the script's job is anonymous, so the new collector can't reopen it: kill-on-close ended its tree with the
    # collector that held it (test_a_script_job_is_kill_on_close_and_the_collector_closing_terminates_it)
    assert launch_jobs.job_name(record.launch_id) not in h.jobs.terminated
    assert h.jobs.unnamed == [launch_jobs.job_name(record.launch_id)] and h.jobs.kill_on_close_jobs == h.jobs.unnamed


def test_a_restart_still_ends_a_named_checks_job_from_before_b9b(tmp_path):
    """b9b B3: a state written before script jobs became anonymous names a job a restart can reopen: it is ended."""
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    h.jobs.unnamed.remove(launch_jobs.job_name(record.launch_id))  # as the job was made before b9b
    again = launcher.Launcher(h.launcher.folder, settings_path=h.settings_path, dashboard=h.work, git=launcher.GitRunner(),
                              jobs=h.jobs, cli=lambda: None, presence=h.presence, emit=h.events.extend,
                              hash_value=SALT.hash, wall=h.clock.wall, mono=h.clock.mono, start=lambda fn: fn(),
                              toolchain=lambda: TOOLS, port_free=lambda p: True)
    again.start()
    assert again._records[record.launch_id].end_reason == "lost"
    assert h.jobs.terminated[-1] == launch_jobs.job_name(record.launch_id)


def test_a_planted_venv_python_and_gitignore_change_in_the_snapshot_is_never_run(tmp_path):
    """H3: the change under test un-ignores and commits .venv\\Scripts\\python.exe; the checks still run the MAIN
    checkout's venv python (the toolchain resolves it from the dashboard folder, never the worktree), and
    DASHBOARD_PYTHON (what frontend/scripts/lib.mjs uses first) names it too."""
    local = Path(os.environ["LOCALAPPDATA"])
    tools = local / "tools"  # under LOCALAPPDATA, so the semi summary names it by variable (temp paths are long)
    tools.mkdir(parents=True)
    for name in ("node.exe", "git.exe", "pnpm.exe"):
        (tools / name).write_bytes(b"MZ")
    (local / "pnpm" / "store" / "v11").mkdir(parents=True)
    (local / "ms-playwright" / "chromium-1254").mkdir(parents=True)
    (tmp_path / "win" / "System32").mkdir(parents=True)
    (tmp_path / "win" / "System32" / "cmd.exe").write_bytes(b"MZ")
    holder = {}

    def toolchain():
        env = {"PATH": f"{holder.get('planted', '')};{tools}", "SystemRoot": str(tmp_path / "win"),
               "LOCALAPPDATA": str(local)}
        return stage_checks.find_toolchain(h.work, env, h.launcher.worktrees)

    h = dh(tmp_path, toolchain=toolchain)
    main_python = h.work / ".venv" / "Scripts" / "python.exe"
    main_python.parent.mkdir(parents=True)
    main_python.write_bytes(b"MZ main")

    def plant(path: Path, record) -> None:
        implement(path, record)
        (path / ".gitignore").write_text("# nothing ignored\n")
        (path / ".venv" / "Scripts").mkdir(parents=True)
        (path / ".venv" / "Scripts" / "python.exe").write_bytes(b"MZ planted")
        (path / "node.exe").write_bytes(b"MZ planted")
        holder["planted"] = str(path)  # a worktree first on PATH: its node.exe is never found
    _, rev = passed_review(h, plant)
    _, record = start_checks(h, rev, privacy="semi")
    planted = Path(record.worktree) / ".venv" / "Scripts" / "python.exe"
    assert planted.is_file()  # the snapshot carried it into the fresh worktree
    run_all(h, record)
    pytest_spawn = next(s for s in h.jobs.spawned if s["argv"][1:3] == ["-m", "pytest"])
    assert pytest_spawn["argv"][0] == str(main_python) and pytest_spawn["env"]["DASHBOARD_PYTHON"] == str(main_python)
    assert all(not s["argv"][0].lower().startswith(str(h.launcher.worktrees).lower()) for s in h.jobs.spawned[-4:])
    assert all(str(h.launcher.worktrees).lower() not in s["env"]["PATH"].lower() for s in h.jobs.spawned[-4:])


def test_the_launcher_checks_each_resolved_argv_itself():
    """H6's check_argv: whatever the parser let through, the resolved argv starts a toolchain program with no refused
    argument (the shim's pnpm.cjs is the program's first argument, never refused)."""
    wt = "C:\\X\\worktrees"
    stage_checks.check_resolved([TOOLS.python, "-m", "pytest"], TOOLS, wt)
    shim = dataclasses.replace(TOOLS, pnpm=(TOOLS.node, "C:\\pnpm\\pnpm.cjs"))
    stage_checks.check_resolved([TOOLS.node, "C:\\pnpm\\pnpm.cjs", "verify"], shim, wt)
    for argv in ([], ["C:\\Other\\python.exe", "-m", "pytest"], [TOOLS.python, "-c", "x"], [TOOLS.node, "-e", "1"],
                 [TOOLS.pnpm[0], "dlx", "x"]):
        with pytest.raises(stage_checks.ToolchainError):
            stage_checks.check_resolved(argv, TOOLS, wt)
    inside = dataclasses.replace(TOOLS, python=wt + "\\a\\python.exe")
    with pytest.raises(stage_checks.ToolchainError):
        stage_checks.check_resolved([inside.python, "-m", "pytest"], inside, wt)


def test_a_command_too_long_to_show_whole_is_refused_never_cut(tmp_path):
    long = dataclasses.replace(TOOLS, pnpm=("C:\\" + "p" * 200 + "\\pnpm.exe",))
    h = dh(tmp_path, toolchain=lambda: long)
    _, rev = passed_review(h)
    status, body = h.launcher.prepare(checks_body(h, rev, privacy="off"))
    assert (status, body["error"]) == (409, "template refused") and not h.launcher._pending


def test_a_tampered_plan_is_refused_again_at_the_spawn(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    status, prepared = h.launcher.prepare(checks_body(h, rev))
    pending = h.launcher._pending[prepared["launch_id"]]
    first = pending.script.commands[0]
    planted = (first[0], first[1], (str(h.launcher.worktrees / "x" / "node.exe"),) + first[2][1:], *first[3:])
    pending.script = dataclasses.replace(pending.script, commands=(planted,) + pending.script.commands[1:])
    spawned = len(h.jobs.spawned)
    h.commit(prepared)
    record = h.record(prepared["launch_id"])
    h.launcher.tick()
    assert len(h.jobs.spawned) == spawned  # never started
    assert record.commands[0]["exit_code"] is None and record.status == "ended" and record.checks_passed is False


def test_a_stored_request_without_a_model_is_dropped_unless_it_is_the_checks():
    item = {"request_id": str(uuid.uuid4()), "template_id": "implementer", "repo_id": SALT.hash("r"), "model": "",
            "created_ts": to_ts(datetime.fromtimestamp(1795000000, timezone.utc)), "base_commit": "a" * 40,
            "template_version": "b" * 64, "brief": None, "slot": None, "parent_launch": None, "claimed_session": None,
            "created_wall": 1795000000}
    fields = {f.name for f in dataclasses.fields(launcher.LaunchAsk)}
    item = {k: v for k, v in item.items() if k in fields}
    for name in fields - set(item):
        item[name] = None
    item["created_ts"] = launcher.now_ts(item["created_wall"])
    assert launcher.ask_from(item) is None
    assert launcher.ask_from({**item, "template_id": "stage-end-checks"}) is not None


def test_the_real_toolchain_and_runner_are_unreachable_from_tests(tmp_path):
    with pytest.raises(launcher.RealLaunchRefused):
        launcher.real_toolchain()
    with pytest.raises(launcher.RealLaunchRefused):
        launcher.build_for_collector(tmp_path, salt=SALT, emit=lambda e: None)
    h = H(tmp_path)  # B7's harness: no toolchain injected, so a checks prepare can never resolve a real program
    assert h.launcher.toolchain is None
    # and every checks test above ran on FakeJobs (it never starts a process): the injected runner
    assert isinstance(dh(tmp_path / "x").jobs, GoneJobs)


def test_a_launch_request_for_the_checks_shows_the_full_any_command_summary_at_approval(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    settings = launcher.load_settings(h.settings_path)
    launcher.save_settings(h.settings_path, approve(dataclasses.replace(settings, requests=True)))
    status, asked = h.launcher.request_launch({"template": "stage-end-checks", "repo": h.repo_id,
                                               "parent_launch": rev.launch_id})
    assert status == 200, asked
    status, refused = h.launcher.request_launch({"template": "stage-end-checks", "repo": h.repo_id, "model": "opus",
                                                 "parent_launch": rev.launch_id})
    assert status == 400 and refused == {"error": "not an option"}
    status, prepared = h.launcher.prepare({"request_id": asked["request_id"], "privacy": "off"})
    assert status == 200, prepared
    summary = prepared["summary"]
    assert summary.startswith("Requested by an agent") and "Runs code from the worktree (any-command class)" in summary
    assert f"  > {TOOLS.python} -m pytest -q" in summary and "The allowlists cover only the top-level programs" in summary
    reloaded = launcher.ask_from(dataclasses.asdict(h.launcher._requests[asked["request_id"]]))
    assert reloaded is not None and reloaded.model == ""  # a script request survives a restart without a model


# --- L15: the job layer when nested -----------------------------------------------------------------------------------------
NESTED = ("import subprocess, sys\n"
          "from core.agents import launch_jobs as lj\n"
          "b = lj.real_jobs().breakaway()\n"
          "plain = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
          "try:\n"
          "    away = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
          "                            creationflags=lj.CREATE_BREAKAWAY_FROM_JOB).pid\n"
          "except OSError:\n"
          "    away = 0\n"
          "print(b.state.replace(' ', '_'), plain.pid, away, flush=True)\n"
          "import time; time.sleep(30)\n")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")
def test_inside_a_launch_job_nothing_the_code_under_test_starts_leaves_the_job(tmp_path):
    """L15: a command of the checks runs inside the launch's job (nested in the collector's own job, if any). What the code
    under test starts, plainly or asking for CREATE_BREAKAWAY_FROM_JOB, stays in the launch's job, and Stop
    (TerminateJobObject) ends it all. breakaway() called from inside a nested job reports the OUTER job's setting (seen:
    "silent" when the outer job allows silent breakaway), so its state is not pinned here; the containment is.
    (b9b B3: this covers plain and breakaway requests only; reopening the job by name is closed by the next test.)"""
    jobs = launch_jobs.real_jobs()
    job = jobs.create(launch_jobs.job_name(str(uuid.uuid4())))
    pids = []
    try:
        out_path = tmp_path / "out.txt"
        env = {**launch_jobs.clean_env(), "PYTHONPATH": str(ROOT)}
        with open(out_path, "xb") as out:
            spawned = jobs.spawn([sys.executable, "-c", NESTED], cwd=str(tmp_path), env=env, stdout=out, job=job,
                                 flags=jobs.breakaway().flag)
        spawned.process.stdin.close()
        words = []
        for _ in range(200):
            words = out_path.read_text().split()
            if len(words) == 3:
                break
            time.sleep(0.05)
        assert len(words) == 3, words
        pids = [int(words[1]), int(words[2])]
        for pid in pids:  # a refused breakaway (0) is fine too: then nothing escaped
            if pid:
                created = jobs.created(pid)
                assert created is not None and jobs.in_job(pid, created, job)
        assert jobs.terminate(job)
        spawned.process.wait(10)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(pid and jobs.created(pid) is not None for pid in pids):
            time.sleep(0.05)
        assert all(not pid or jobs.created(pid) is None for pid in pids)
    finally:
        jobs.terminate(job)
        jobs.close(job)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")
def test_a_script_job_is_anonymous_so_the_code_under_test_can_not_reopen_it():
    """b9b B3 (stage-end security review): a same-user process that reopens the launch's job by name gets every access
    right, so it could allow breakaway and start a child outside it. The test above proves only that a plain or
    breakaway request stays in. A script's job is never adopted, so it has no name: OpenJobObjectW finds nothing.
    (WMI, schtasks and the like still escape: the checks run's commands are in the any-command class, §4.)"""
    jobs = launch_jobs.real_jobs()
    name = launch_jobs.job_name(str(uuid.uuid4()))
    anonymous = jobs.create(name, named=False)
    try:
        assert jobs.open(name) is None
        again = jobs.create(name, named=False)  # no name: two never clash
        jobs.close(again)
    finally:
        jobs.close(anonymous)
    named = jobs.create(name)  # an agent run's job keeps its name (re-adoption after a restart)
    try:
        reopened = jobs.open(name)
        assert reopened is not None
        jobs.close(reopened)
    finally:
        jobs.close(named)


# --- the ingest route (H5, M6) ---------------------------------------------------------------------------------------------------
def reports(**kw):
    return script_report.ScriptReports(SALT, now_ts=lambda: to_ts(NOW), **kw)


def new_run(r, name="loop", **extra):
    status, answer, _ = r.handle({"op": "report_run", "name": name, **extra})
    assert status == 200, answer
    return answer


def score_body(run, **over):
    body = {"op": "report_score", "run": run["run"], "run_key": run["run_key"], "dataset_id": "calendar-v1",
            "metrics": {"accuracy": 0.9}}
    body.update(over)
    return body


def test_report_run_is_made_by_the_collector_and_scores_need_the_run_key():
    r = reports()
    run = new_run(r, harness={"harness_version": "a" * 64, "files": 2, "added": 10, "removed": 1})
    assert uuid.UUID(run["run"]).version == 4 and script_report.RUN_KEY_RX.fullmatch(run["run_key"])
    assert r.handle(score_body(run, split="holdout", item_key="c" * 64))[0] == 200
    assert r.handle({"op": "report_end", "run": run["run"], "run_key": run["run_key"], "outcome": "success"})[0] == 200
    events = r.drain()
    assert [e["type"] for e in events] == ["run.started", "run.status", "harness.proposed", "eval.score", "run.ended"]
    assert {(e["agent"]["kind"], e["source"]["kind"], e["source"]["auth"]) for e in events} == {
        ("script", "script.client", "ingest-token")}
    score = events[3]["data"]
    assert score["source"] == "client" and score["item_key"] == SALT.hash("score-item:" + "c" * 64)
    assert run["run_key"] not in json.dumps(events)  # only its HMAC is kept, in memory


@pytest.mark.parametrize("forged", [
    {"source": "dashboard"}, {"source": "client"}, {"immutable_hash": "a" * 64}, {"dataset_id": "stage-end-checks"},
    {"run_id": "x"}, {"type": "harness.accepted"}, {"item_key": "not-hex"}, {"metrics": {"x": math.inf}},
    {"metrics": {"x": 1}, "primary": "y"}, {"artifact": {"path": "../etc"}}, {"artifact": {"path": "a", "x": 1}},
    {"launch_id": str(uuid.uuid4())}, {"parsed_from": "run_output"},
])
def test_a_forged_score_is_refused_with_a_fixed_error(forged):
    r = reports()
    run = new_run(r)
    r.drain()
    status, answer, _ = r.handle(score_body(run, **forged))
    assert status == 400 and answer == {"error": "bad request"} and r.drain() == []


@pytest.mark.parametrize("op", ["harness.accepted", "harness.rejected", "report_harness_accepted", "launch.ended",
                                "run.launched", "review.verdict", "fix.reported", "launch.requested", "checks.command",
                                "eval.score", None, 1])
def test_harness_verdicts_launch_and_review_events_can_not_be_reported(op):
    r = reports()
    run = new_run(r)
    r.drain()
    status, answer, _ = r.handle({"op": op, "run": run["run"], "run_key": run["run_key"], "verdict": "pass"})
    assert (status, answer) == (400, {"error": "bad request"}) and r.drain() == []


def test_a_score_for_a_run_the_client_did_not_create_is_refused():
    r = reports()
    mine, theirs = new_run(r), new_run(r, "other")
    launched = str(uuid.uuid4())  # e.g. a launcher run's id: never in the table
    for body in (score_body(mine, run_key=theirs["run_key"]), score_body(theirs, run_key=mine["run_key"]),
                 score_body({"run": launched, "run_key": mine["run_key"]}), score_body(mine, run_key="0" * 64),
                 score_body(mine, run_key=mine["run_key"].upper())):
        assert r.handle(body)[:2] == (403, {"error": "refused"})


def test_a_parent_must_be_an_ingest_script_run_this_client_created():
    r = reports()
    loop = new_run(r)
    status, answer, _ = r.handle({"op": "report_run", "name": "it", "parent": loop["run"], "parent_key": "0" * 64})
    assert (status, answer) == (403, {"error": "refused"})
    status, answer, _ = r.handle({"op": "report_run", "name": "it", "parent": str(uuid.uuid4()),
                                  "parent_key": loop["run_key"]})
    assert (status, answer) == (403, {"error": "refused"})
    assert r.handle({"op": "report_run", "name": "it", "parent": loop["run"]})[0] == 400  # no key at all
    child = new_run(r, "it", parent=loop["run"], parent_key=loop["run_key"])
    started = [e for e in r.drain() if e["type"] == "run.started"][-1]
    assert started["link"] == "iteration" and started["parent_run_id"] == schema.make_run_id("script", loop["run"])
    assert started["run_id"] == schema.make_run_id("script", child["run"])


def test_a_score_on_an_ended_run_and_a_second_end_are_refused():
    r = reports()
    run = new_run(r)
    end = {"op": "report_end", "run": run["run"], "run_key": run["run_key"], "outcome": "fail"}
    assert r.handle(end)[0] == 200
    assert r.handle(end)[:2] == (409, {"error": "run ended"})
    assert r.handle(score_body(run))[:2] == (409, {"error": "run ended"})
    assert r.handle({"op": "report_run", "name": "it", "parent": run["run"], "parent_key": run["run_key"]})[:2] == (
        409, {"error": "run ended"})


def test_a_loop_is_capped_at_its_iterations_and_a_run_at_its_scores(monkeypatch):
    monkeypatch.setattr(schema, "MAX_ITERATIONS", 2)
    monkeypatch.setattr(script_report, "MAX_SCORES_PER_RUN", 2)
    r = reports()
    loop = new_run(r)
    for _ in range(2):
        new_run(r, "it", parent=loop["run"], parent_key=loop["run_key"])
    status, answer, _ = r.handle({"op": "report_run", "name": "it", "parent": loop["run"], "parent_key": loop["run_key"]})
    assert (status, answer) == (429, {"error": "iteration cap"}) and r.counts["iteration_cap"] == 1
    assert [r.handle(score_body(loop))[0] for _ in range(3)] == [200, 200, 429] and r.counts["score_cap"] == 1


def test_the_iteration_cap_is_1000():
    assert schema.MAX_ITERATIONS == 1000 and script_report.MAX_SCORES_PER_RUN == 1000


def test_open_script_runs_are_capped_per_loop_and_in_all():
    """b9b B1: any ingest-token holder can make script runs, so open loops and open iterations per loop are capped;
    ending one makes room. A refusal is fixed text and writes nothing."""
    r = reports()
    loops = [new_run(r, f"loop{i}") for i in range(script_report.MAX_OPEN_LOOPS)]
    r.drain()
    assert r.handle({"op": "report_run", "name": "one more"})[:2] == (429, {"error": "open cap"})
    loop = loops[0]
    its = [new_run(r, "it", parent=loop["run"], parent_key=loop["run_key"])
           for _ in range(script_report.MAX_OPEN_ITERATIONS)]
    r.drain()
    child = {"op": "report_run", "name": "it", "parent": loop["run"], "parent_key": loop["run_key"]}
    assert r.handle(child)[:2] == (429, {"error": "open cap"}) and r.drain() == []
    other = loops[1]  # another loop's iterations are counted on their own
    new_run(r, "it", parent=other["run"], parent_key=other["run_key"])
    assert r.handle({"op": "report_end", "run": its[0]["run"], "run_key": its[0]["run_key"], "outcome": "success"})[0] == 200
    assert r.handle(child)[0] == 200  # an ended iteration made room
    assert r.handle({"op": "report_end", "run": loops[2]["run"], "run_key": loops[2]["run_key"], "outcome": "fail"})[0] == 200
    assert r.handle({"op": "report_run", "name": "one more"})[0] == 200  # an ended loop made room
    assert r.counts["open_cap"] == 2


def test_new_script_runs_are_rate_limited(monkeypatch):
    """b9b B1: at most NEW_RUN_BURST at once, then NEW_RUN_PER_S; the bucket is taken last, so a report refused for
    another reason costs no token."""
    monkeypatch.setattr(script_report, "MAX_OPEN_LOOPS", 10 ** 6)
    clock = [0.0]
    r = reports(mono=lambda: clock[0])
    for i in range(script_report.NEW_RUN_BURST):
        run = new_run(r, f"l{i}")
    assert r.handle({"op": "report_run", "name": "x"})[:2] == (429, {"error": "rate limited"})
    assert r.counts["rate_limited"] == 1 and r.handle(score_body(run))[0] == 200  # scores have their own bucket
    clock[0] += 1 / script_report.NEW_RUN_PER_S - 0.01
    assert r.handle({"op": "report_run", "name": "x"})[0] == 429
    clock[0] += 0.02
    assert r.handle({"op": "report_run", "name": "x"})[0] == 200
    assert r.handle({"op": "report_run", "name": "x"})[0] == 429
    clock[0] += 3600  # refilled, but never past the burst
    assert r.handle({"op": "report_run", "name": "Bad Name!"})[0] == 400  # refused before the bucket: no token spent
    assert [r.handle({"op": "report_run", "name": "x"})[0] for _ in range(script_report.NEW_RUN_BURST + 1)] == \
        [200] * script_report.NEW_RUN_BURST + [429]
    assert (script_report.NEW_RUN_BURST, script_report.NEW_RUN_PER_S, script_report.MAX_OPEN_ITERATIONS) == (20, 0.2, 4)


def test_scores_are_rate_limited_so_a_flood_can_not_fill_the_store_in_an_hour():
    """b9b review R2: report_score had only the per-run cap and the shared 40 req/s ingest bucket (~166 KB/s of maximal
    scores: the store cap in ~50 min). Now SCORE_BURST at once, then SCORE_PER_S, shared by every run (a new run gets
    no fresh tokens); the bucket is taken last, so a refused score costs none."""
    clock = [0.0]
    r = reports(mono=lambda: clock[0])
    one, two = new_run(r, "a"), new_run(r, "b")
    assert [r.handle(score_body(one))[0] for _ in range(script_report.SCORE_BURST)] == [200] * script_report.SCORE_BURST
    assert r.handle(score_body(two))[:2] == (429, {"error": "rate limited"})  # one bucket for all runs
    assert r.counts["rate_limited"] == 1 and r.counts["scores"] == script_report.SCORE_BURST
    assert r.handle({**score_body(two), "dataset_id": "stage-end-checks"})[0] == 400  # refused first: no token
    clock[0] += 1 / script_report.SCORE_PER_S - 0.01
    assert r.handle(score_body(two))[0] == 429
    clock[0] += 0.02
    assert r.handle(score_body(two))[0] == 200 and r.handle(score_body(two))[0] == 429
    clock[0] += 3600  # refilled, never past the burst
    r.drain()  # (the writer took the queue)
    assert [r.handle(score_body(two))[0] for _ in range(script_report.SCORE_BURST + 1)] == \
        [200] * script_report.SCORE_BURST + [429]
    assert (script_report.SCORE_BURST, script_report.SCORE_PER_S) == (200, 2.0)


def test_a_flood_of_script_runs_never_pushes_agent_runs_out_of_the_tree(tmp_path, monkeypatch):
    """b9b B1: within a tier of the tree's cut, script-only families come after the user's runs."""
    monkeypatch.setattr(api, "MAX_TREE_NODES", 30)
    monkeypatch.setattr(script_report, "MAX_OPEN_LOOPS", 10 ** 6)
    monkeypatch.setattr(script_report, "NEW_RUN_BURST", 10 ** 6)
    from tools import demo_agents
    r = reports()
    for i in range(60):
        new_run(r, f"flood{i}")
    events = r.drain()

    def tree_of(name, extra):
        path = tmp_path / f"{name}.sqlite3"
        with Store(path, SALT) as s:
            s.append(demo_agents.all_demo_events(NOW) + extra)
        view = api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc,
                              load_agents_settings=demo_agents.demo_settings)
        return api.live(view, "off", now=NOW)["tree"]

    alone, tree = tree_of("alone", []), tree_of("flooded", events)
    kinds = [n["kind"] for n in tree["nodes"]]
    assert tree["cut"]["left_out"] > 0 and any(k != "script" for k in kinds)
    first_script = kinds.index("script") if "script" in kinds else len(kinds)
    assert all(k != "script" for k in kinds[:first_script]) and first_script >= 10, kinds
    # b9b S5: the tier comes before the place, so a flood of OPEN script runs (place: the board) never pushes out the
    # user's runs in a later place (pipelines, Older): every agent run the demo shows alone is still in the cut tree
    assert alone["cut"]["left_out"] == 0 and len(alone["nodes"]) <= api.MAX_TREE_NODES
    kept = {n["run_id"] for n in tree["nodes"]}
    assert {n["run_id"] for n in alone["nodes"] if n["kind"] != "script"} <= kept


def test_a_full_queue_refuses_without_changing_state():
    r = reports(queue_cap=4)
    run = new_run(r)  # two events
    status, answer, _ = r.handle(score_body(run))
    assert (status, answer) == (503, {"error": "busy"}) and r.counts["scores"] == 0


def test_errors_never_echo_the_body():
    r = reports()
    for body in ({"op": "report_run", "name": SECRET + "!"}, {"op": SECRET}, [SECRET], {"op": "report_score",
                                                                                       "run": SECRET}):
        status, answer, _ = r.handle(body)
        assert status >= 400 and SECRET not in json.dumps(answer)


@pytest.fixture
def ch(tmp_path):
    made = a5.Harness(tmp_path)
    yield made
    made.close()


def post_report(port, obj, key=a5.INGEST_KEY):
    status, _h, answer, _a = a5.signed(port, key, "POST", script_report.ROUTE, obj)
    return status, json.loads(answer) if answer else None


def test_the_report_route_over_the_channel_stores_events_and_shares_the_ingest_principal(ch):
    status, run = post_report(ch.port, {"op": "report_run", "name": "calendar loop"})
    assert status == 200 and set(run) == {"ok", "run", "run_key"}
    assert post_report(ch.port, {"op": "report_run", "name": "x"}, key=a5.APP_KEY)[0] == 401
    assert post_report(ch.port, score_body(run, metrics={"accuracy": 0.5}))[0] == 200
    ch.pump()
    stored = [e for e in ch.events() if e["agent"]["kind"] == "script"]
    assert sorted(e["type"] for e in stored) == ["eval.score", "run.started", "run.status"]
    route = ch.server.routes_by_path[script_report.ROUTE]["POST"]
    assert route.principal is ch.server.routes_by_path[hook_ingest.ROUTE]["POST"].principal and route.pool == "report"
    big = json.dumps({"op": "report_run", "name": "x" * 9000}).encode()
    status, _h, _a = a5.send(ch.port, "POST", script_report.ROUTE, big,
                             [("X-MC-Auth", channel.sign_request(a5.INGEST_KEY, "POST", script_report.ROUTE, big)),
                              ("Content-Type", "application/json")])
    assert status == 413
    ch.collector.stop.set()
    assert post_report(ch.port, {"op": "report_run", "name": "x"}) == (503, {"error": "shutting down"})
    ch.collector.stop.clear()


def test_the_report_route_takes_from_the_shared_rate_bucket(tmp_path):
    bucket = hook_ingest.TokenBucket(burst=1, rate=0.0001)
    made = a5.Harness(tmp_path, bucket=bucket)
    try:
        assert post_report(made.port, {"op": "report_run", "name": "x"})[0] == 200
        assert post_report(made.port, {"op": "report_run", "name": "x"}) == (429, {"error": "rate limited"})
        assert a5.post_ingest(made.port, a5.payload("Stop"))[0] == 429  # the hooks share the one bucket
    finally:
        made.close()


def test_one_score_at_its_longest_fits_the_route_s_max_body():
    body = score_body({"run": str(uuid.uuid4()), "run_key": "a" * 64},
                      metrics={f"{'m' * 37}{i:03d}": -123456789.123456 for i in range(32)},
                      checks={f"{'c' * 37}{i:03d}": True for i in range(32)}, dataset_id="d" * 64,
                      dataset_version="v" * 40, split="holdout", primary=f"{'m' * 37}000", direction="higher",
                      item_key="e" * 64, slice="s" * 40, artifact={"path": "a" * 100, "hash": "f" * 64})
    assert len(json.dumps(body).encode()) < script_report.MAX_BODY


# --- the API (L4, L13, M9, M10) ---------------------------------------------------------------------------------------------
def store_view(tmp_path, events, *, titles=True):
    path = tmp_path / "agents" / "store.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(path, SALT)
    try:
        store.append(events)
    finally:
        store.close()
    view = api.AgentsView(path, clock=lambda: NOW + timedelta(minutes=1))
    view.load_agents_settings = lambda: dataclasses.replace(agents_settings.DEFAULTS, titles=titles)
    return view


def loop_events(r=None):
    r = r or script_report.ScriptReports(SALT, now_ts=lambda: to_ts(NOW))
    loop = new_run(r, "calendar loop")
    one = new_run(r, "iteration 1", parent=loop["run"], parent_key=loop["run_key"])
    for split in ("dev", "holdout", "holdout"):
        r.handle(score_body(one, split=split, dataset_version="v1", slice="hard cases",
                            artifact={"path": "out/a.json", "hash": "a" * 64}, item_key="b" * 64))
    r.handle(score_body(one, dataset_version="v2", split="holdout"))
    return r.drain(), loop, one


def test_the_run_detail_serves_scores_holdout_counts_and_the_script_name_masked_by_privacy(tmp_path):
    events, loop, one = loop_events()
    view = store_view(tmp_path, events)
    run_id = schema.make_run_id("script", one["run"])
    off = api.run_detail(view, run_id, "off")
    assert off["run"]["title"] == "iteration 1" and off["run"]["kind"] == "script"
    assert off["run"]["link"] == "iteration" and off["run"]["parent_run_id"] == schema.make_run_id("script", loop["run"])
    assert off["scores_total"] == 4 and off["scores"][0]["source"] == "client"
    assert off["scores"][0]["dataset_id"] == "calendar-v1" and off["scores"][0]["slice"] == "hard cases"
    assert off["scores"][0]["artifact_path"] == "out/a.json" and "item_key" not in off["scores"][0]
    assert off["holdout_counts"] == [{"dataset_id": "calendar-v1", "dataset_version": "v1", "holdout": 2},
                                     {"dataset_id": "calendar-v1", "dataset_version": "v2", "holdout": 1}]
    for level in ("semi", "full"):
        masked = api.run_detail(view, run_id, level)
        assert masked["run"]["title"] is None
        assert all(s["dataset_id"] is None and s["slice"] is None for s in masked["scores"])
        assert all(h["dataset_id"] is None for h in masked["holdout_counts"])
        text = json.dumps(masked)
        assert "calendar-v1" not in text and "hard cases" not in text and "iteration 1" not in text
    assert api.run_detail(view, run_id, "full")["scores"][0]["artifact_path"] is None
    assert SALT.hash("score-item:" + "b" * 64) not in json.dumps(off)


def test_the_datasets_answer_counts_scores_and_holdout_per_dataset_version(tmp_path):
    events, _loop, _one = loop_events()
    view = store_view(tmp_path, events)
    answer = api.datasets(view, "off")
    rows = {(d["dataset_id"], d["dataset_version"]): d for d in answer["datasets"]}
    assert rows[("calendar-v1", "v1")]["scores"] == 3 and rows[("calendar-v1", "v1")]["holdout"] == 2
    assert rows[("calendar-v1", "v2")]["holdout"] == 1 and rows[("calendar-v1", "v1")]["sources"] == ["client"]
    masked = api.datasets(view, "semi")
    assert masked["masked"] is True and all(d["dataset_id"] is None for d in masked["datasets"])


def test_a_script_run_without_report_end_goes_stale_and_ends_up_in_older():
    r = script_report.ScriptReports(SALT, now_ts=lambda: to_ts(NOW))
    loop = new_run(r)
    r.handle(score_body(loop))
    tracker = pj.StatusTracker().feed(r.drain())
    run_id = schema.make_run_id("script", loop["run"])
    soon = tracker.snapshot(NOW + timedelta(minutes=30))[run_id]
    assert soon.status == "working" and not soon.stale
    late = tracker.snapshot(NOW + timedelta(hours=3))[run_id]
    assert late.stale and late.status == "unknown"


def test_a_score_keeps_a_script_run_live():
    r = script_report.ScriptReports(SALT, now_ts=lambda: to_ts(NOW))
    loop = new_run(r)
    events = r.drain()
    later = script_report.ScriptReports(SALT, now_ts=lambda: to_ts(NOW + timedelta(hours=2)))
    later._runs, later._secret = r._runs, r._secret
    later.handle(score_body(loop))
    tracker = pj.StatusTracker().feed(events + later.drain())
    row = tracker.snapshot(NOW + timedelta(hours=3))[schema.make_run_id("script", loop["run"])]
    assert not row.stale and row.status == "working"


def test_the_checks_step_reaches_the_tree_launches_and_detail(tmp_path):
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    run_all(h, record, {"verify": 1})
    view = store_view(tmp_path, h.events)
    view.load_launch_settings = lambda: launcher.load_settings(h.settings_path)
    live = api.live(view, "off", now=NOW + timedelta(minutes=1))
    steps = [s for p in live["tree"]["pipelines"] for s in p["steps"]]
    checks = [s for s in steps if s["step"] == "stage-end-checks"]
    assert len(checks) == 1 and checks[0]["checks_passed"] is False
    assert all(s["checks_passed"] is None for s in steps if s["step"] != "stage-end-checks")
    answer = api.launches(view, "off", api.CollectorAnswer("ok", h.launcher.snapshot(), 200), now=NOW)
    item = next(i for i in answer["launches"] if i["launch_id"] == record.launch_id)
    assert item["kind"] == "script" and item["checks_passed"] is False and item["model"] is None
    assert [c["name"] for c in item["commands"]] == ["install", "pytest", "verify", "e2e"]
    detail = api.run_detail(view, record.run_id, "off")
    assert detail["run"]["title"] == "stage-end-checks" and detail["launch"]["kind"] == "script"
    assert detail["launch"]["checks_passed"] is False and detail["launch"]["may_run_commands"] is True
    assert detail["launch"]["commands"][2]["exit_code"] == 1
    assert detail["scores"][0]["source"] == "dashboard" and detail["scores"][0]["parsed_from"] == "run_output"


def test_the_options_reply_keeps_a_script_template_without_models_only():
    base = {"id": "stage-end-checks", "title": "Stage-end checks", "version": "a" * 64, "models": [], "params": [],
            "step": "stage-end-checks", "may_run_commands": True, "kind": "script"}
    agent = {**base, "id": "implementer", "kind": "agent"}
    scripted_model = {**base, "models": ["opus"]}
    status, body = api.b8a_options_reply({"templates": [base, agent, scripted_model]})
    assert [t["id"] for t in body["templates"]] == ["stage-end-checks"]
    assert body["templates"][0]["kind"] == "script" and body["templates"][0]["models"] == []


def test_server_forwards_a_checks_prepare_without_a_model_and_only_that_one():
    checks = {"template_id": "stage-end-checks", "repo": "h:0123456789abcdef", "params": {}, "parent_launch": "x"}
    assert api.launch_request("prepare", checks) == checks
    assert api.launch_request("prepare", {**checks, "template_id": "implementer"}) is None


def test_the_l1_messages_name_launch_and_approvals_and_pass_the_reply_shape(tmp_path):
    h = H(tmp_path)
    status, body = h.prepare(repo="h:0000000000000000")
    assert status == 400 and body["message"] == "That launch repository is not listed in Settings -> Launch & approvals."
    code, reply = api.launch_reply(api.CollectorAnswer("error", body, status), "prepare")
    assert reply["detail"]["message"] == body["message"]
    text = (ROOT / "core" / "agents" / "launcher.py").read_text(encoding="utf-8")
    assert "Settings -> Launch." not in text and "Settings -> Launch\"" not in text


# --- tools/mc_report.py (L6) -------------------------------------------------------------------------------------------------
def test_mc_report_is_stdlib_only():
    tree = ast.parse((ROOT / "tools" / "mc_report.py").read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            names.add(node.module.split(".")[0])
    assert names and names <= set(sys.stdlib_module_names) | {"__future__"}


def test_mc_report_reads_the_token_from_a_path_or_the_env_and_signs_like_the_channel(tmp_path):
    from tools import mc_report
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / "ingest-token").write_text(a5.INGEST_KEY.hex() + "\n", encoding="ascii")
    sent = []

    def send(raw, auth):
        sent.append((raw, auth))
        body = json.loads(raw)
        if body["op"] == "report_run":
            return 200, json.dumps({"ok": True, "run": str(uuid.uuid4()), "run_key": "a" * 64}).encode()
        return 200, b'{"ok": true}'

    rep = mc_report.Reporter.from_env(str(secret_dir / "ingest-token"))
    assert rep.key == a5.INGEST_KEY
    by_env = mc_report.Reporter.from_env(env={"MC_INGEST_TOKEN_FILE": str(secret_dir / "ingest-token")})
    assert by_env.key == a5.INGEST_KEY
    by_local = mc_report.Reporter.from_env(env={"LOCALAPPDATA": str(tmp_path / "nothing")}) if False else None
    assert by_local is None
    with pytest.raises(mc_report.ReportError):
        mc_report.Reporter.from_env(env={"LOCALAPPDATA": str(tmp_path / "nothing")})
    rep = mc_report.Reporter(a5.INGEST_KEY, send=send)
    loop = rep.run("loop")
    loop.score("calendar-v1", {"accuracy": 0.5}, split="dev", item_key=mc_report.item_key("case 1"))
    loop.end("success")
    for raw, auth in sent:
        ts, nonce = auth.split(".")[1:3]
        assert auth == channel.sign_request(a5.INGEST_KEY, "POST", script_report.ROUTE, raw, now_ms=int(ts), nonce=nonce)
    with pytest.raises(ValueError):
        loop.score("calendar-v1", {"x": math.nan})  # never sends a non-finite number
    refused = mc_report.Reporter(a5.INGEST_KEY, send=lambda raw, auth: (403, b'{"error": "refused"}'))
    with pytest.raises(mc_report.ReportError) as err:
        refused.run("x")
    assert str(err.value) == "refused"


def test_mc_report_against_the_real_route(ch):
    from tools import mc_report
    rep = mc_report.Reporter(a5.INGEST_KEY, ch.port)
    loop = rep.run("calendar loop")
    it = rep.run("iteration 1", parent=loop)
    it.score("calendar-v1", {"accuracy": 0.75}, split="holdout")
    it.end("success")
    with pytest.raises(mc_report.ReportError) as err:
        it.score("calendar-v1", {"accuracy": 0.75})
    assert str(err.value) == "run ended"
    ch.pump()
    assert len([e for e in ch.events() if e["type"] == "eval.score"]) == 1


# --- review round 1 (the fresh reviewer's findings 1, 2, 3, 5 and 10) ----------------------------------------------------------
@pytest.mark.parametrize("arg", ["--eval=process.exit", "--require=./x.js", "--import=./x.mjs", "-cimport", "-e1",
                                 "-pconsole", "-r./x", "-Cfrontend", "--exec-path=/x", "--upload-pack=x",
                                 "--receive-pack=x", "--config-env", "--config-env=a=b", "--config=x", "--print=1"])
def test_a_refused_switch_is_refused_in_its_attached_and_equals_forms_too(arg):
    assert not stage_checks.check_arg(arg)
    with pytest.raises(launcher.TemplateError):
        parse(checks_doc(commands=[cmd(argv=["node", arg])]))
    with pytest.raises(stage_checks.ToolchainError):
        stage_checks.check_resolved([TOOLS.node, arg], TOOLS, "C:\\X\\worktrees")


@pytest.mark.parametrize("arg", ["-q", "-m", "--frozen-lockfile", "--offline", "--store-dir", "--maxfail=1", "-x",
                                 "--reporter=line", "--colors"])
def test_ordinary_switches_still_pass(arg):
    assert stage_checks.check_arg(arg)
    stage_checks.check_resolved([TOOLS.python, arg], TOOLS, "C:\\X\\worktrees")


def test_the_child_has_a_fixed_username_so_getuser_works_and_names_nobody(tmp_path, monkeypatch):
    monkeypatch.setenv("USERNAME", "the-real-user")
    env = stage_checks.build_env(TOOLS, tmp_path / "t", 6)
    assert env["USERNAME"] == stage_checks.CHILD_USERNAME == "mc-checks"
    for name in ("LOGNAME", "USER", "LNAME", "USERNAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("USERNAME", env["USERNAME"])
    import getpass
    assert getpass.getuser() == "mc-checks"


def test_an_iteration_can_not_itself_be_a_loop():
    r = reports()
    loop = new_run(r)
    child = new_run(r, "it", parent=loop["run"], parent_key=loop["run_key"])
    r.drain()
    status, answer, _ = r.handle({"op": "report_run", "name": "deeper", "parent": child["run"],
                                  "parent_key": child["run_key"]})
    assert (status, answer) == (400, {"error": "bad request"}) and r.drain() == []


@pytest.mark.parametrize("extra", [
    {"run_id": str(uuid.uuid4())}, {"source": "dashboard"}, {"link": "spawn"},
    {"harness": {"harness_version": "a" * 64, "accepted": True}},
    {"harness": {"harness_version": "a" * 64, "verdict": "accepted"}},
    {"harness": {"harness_version": "not-hex"}}, {"harness": {"files": 2}}, {"harness": "a" * 64},
])
def test_a_forged_report_run_is_refused_with_a_fixed_error(extra):
    r = reports()
    status, answer, _ = r.handle({"op": "report_run", "name": "loop", **extra})
    assert (status, answer) == (400, {"error": "bad request"}) and r.drain() == [] and r.counts["runs"] == 0


def test_a_dashboard_score_counts_only_from_the_launcher_s_own_envelope():
    from core.agents import api
    state = api._State()
    data = {"source": "dashboard", "dataset_id": "stage-end-checks", "metrics": {"checks_passed": 3}, "split": "holdout"}
    for source in (None, {"kind": "script.client", "auth": "ingest-token"}, {"kind": "launcher", "auth": "ingest-token"},
                   {"kind": "hook", "auth": "internal"}):
        api.b8b_feed_score(state, "r1", data, to_ts(NOW), source)
    assert state.scores == {} and state.datasets == {} and state.skipped == 4
    api.b8b_feed_score(state, "r1", data, to_ts(NOW), {"kind": "launcher", "auth": "internal"})
    assert len(state.scores["r1"]) == 1
    client = {**data, "source": "client", "dataset_id": "calendar-v1"}
    api.b8b_feed_score(state, "r2", client, to_ts(NOW), {"kind": "script.client", "auth": "ingest-token"})
    assert len(state.scores["r2"]) == 1


@pytest.mark.parametrize("dashboard", ["C:\\Repo\\.claude\\worktrees\\agent-1", WT + "\\l1"])
def test_a_collector_running_from_a_worktree_checkout_never_uses_that_worktree_s_venv_python(dashboard):
    """H3: the python is the dashboard's own .venv, refused when that checkout is itself a worktree (a launch worktree or
    a repo's .claude\\worktrees), even though the file is there."""
    fs = good_fs()
    fs.files.add(ntpath.normcase(dashboard + "\\.venv\\Scripts\\python.exe"))
    with pytest.raises(stage_checks.ToolchainError) as refused:
        find(fs, dashboard=dashboard)
    assert refused.value.error == "no python"


def test_a_script_run_whose_command_is_still_alive_in_its_job_is_never_adopted_after_a_restart(tmp_path, monkeypatch):
    """An agent run alive in its job is adopted; a script's driver lived in the collector, so even a live command is
    ended with its job and the run is lost."""
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    assert record.pid is not None
    h.launcher._save_state()  # any later save keeps the current command's pid, as an agent run's is kept
    monkeypatch.setattr(h.jobs, "in_job", lambda pid, created, job: True)  # the current command still running
    again = launcher.Launcher(h.launcher.folder, settings_path=h.settings_path, dashboard=h.work, git=launcher.GitRunner(),
                              jobs=h.jobs, cli=lambda: None, presence=h.presence, emit=h.events.extend,
                              hash_value=SALT.hash, wall=h.clock.wall, mono=h.clock.mono, start=lambda fn: fn(),
                              toolchain=lambda: TOOLS, port_free=lambda p: True)
    again.start()
    found = again._records[record.launch_id]
    assert found.status == "ended" and found.end_reason == "lost"
    assert again.counts["adopted"] == 0 and record.launch_id not in again._live
    # b9b B3: the job is anonymous (kill-on-close ended it with the old collector), so nothing is reopened; a named job
    # from before b9b is ended: test_a_restart_still_ends_a_named_checks_job_from_before_b9b
    assert launch_jobs.job_name(record.launch_id) not in h.jobs.terminated


@pytest.mark.parametrize("extra", [{"verdict": "pass"}, {"metrics": {"x": 1}}, {"source": "dashboard"}, {"ts": "x"}])
def test_an_end_with_any_extra_key_is_refused_and_the_run_stays_open(extra):
    r = reports()
    run = new_run(r)
    r.drain()
    end = {"op": "report_end", "run": run["run"], "run_key": run["run_key"], "outcome": "success"}
    assert r.handle({**end, **extra})[:2] == (400, {"error": "bad request"}) and r.drain() == []
    assert r.handle(score_body(run))[0] == 200  # not ended by the refused body


# --- fix round (second review) -------------------------------------------------------------------------------------------------
def test_a_dataset_scored_with_and_without_a_version_serves_its_holdout_counts(tmp_path):
    """M1: (dataset, None) and (dataset, "v1") sort together (None < str would raise and 500 the run detail)."""
    r = script_report.ScriptReports(SALT, now_ts=lambda: to_ts(NOW))
    run = new_run(r)
    assert r.handle(score_body(run, split="holdout"))[0] == 200  # no version
    assert r.handle(score_body(run, split="holdout", dataset_version="v1"))[0] == 200
    view = store_view(tmp_path, r.drain())
    detail = api.run_detail(view, schema.make_run_id("script", run["run"]), "off")
    assert detail["holdout_counts"] == [{"dataset_id": "calendar-v1", "dataset_version": None, "holdout": 1},
                                        {"dataset_id": "calendar-v1", "dataset_version": "v1", "holdout": 1}]


@pytest.mark.parametrize("level", ["semi", "full"])
def test_a_dataset_version_and_a_client_s_metric_and_check_names_are_masked_from_semi(tmp_path, level):
    """b9b S8 (planner code review; replaces L2's "shown at semi"): a client's own names (a dataset version, a metric
    or check name) may name things, like the dataset id they sit beside, so they go from semi up. The metric names
    become ordinals in their sorted order (the primary mapped the same way); the values stay."""
    r = script_report.ScriptReports(SALT, now_ts=lambda: to_ts(NOW))
    run = new_run(r)
    assert r.handle(score_body(run, dataset_version="acme-2026", metrics={"zeta_secret": 0.5, "alpha_secret": 0.9},
                               primary="zeta_secret", checks={"customer_check": True}))[0] == 200
    assert r.handle(score_body(run, split="holdout", dataset_version="acme-2026"))[0] == 200
    view = store_view(tmp_path, r.drain())
    run_id = schema.make_run_id("script", run["run"])
    off, masked = api.run_detail(view, run_id, "off"), api.run_detail(view, run_id, level)
    assert off["scores"][0]["dataset_version"] == "acme-2026" and "zeta_secret" in json.dumps(off)
    text = json.dumps(masked) + json.dumps(api.datasets(view, level))
    for name in ("acme-2026", "zeta_secret", "alpha_secret", "customer_check", "calendar-v1"):
        assert name not in text, name
    score = masked["scores"][0]
    assert score["metrics"] == {"metric_1": 0.9, "metric_2": 0.5} and score["primary"] == "metric_2"
    assert score["checks"] == {"check_1": True}
    assert all(h["dataset_version"] is None for h in masked["holdout_counts"])
    assert all(d["dataset_version"] is None for d in api.datasets(view, level)["datasets"])


def test_a_script_name_is_served_only_with_the_titles_opt_in(tmp_path):
    events, _loop, one = loop_events()
    run_id = schema.make_run_id("script", one["run"])
    assert api.run_detail(store_view(tmp_path, events, titles=True), run_id, "off")["run"]["title"] == "iteration 1"
    off = api.run_detail(store_view(tmp_path / "b", events, titles=False), run_id, "off")
    assert off["run"]["title"] is None and "iteration 1" not in json.dumps(off)


E2E_MANY_FAILED = ("Running 60 tests using 1 worker\n\n" + "".join(
    f"  {i}) [chromium] \u203a e2e\\a.spec.ts:{i}:1 \u203a fails {i}\n    Error: boom\n\n" for i in range(1, 11))
    + "  10 failed\n" + "".join(f"    [chromium] \u203a e2e\\a.spec.ts:{i}:1 \u203a fails {i}\n" for i in range(1, 11))
    + "  2 flaky\n    [chromium] \u203a e2e\\b.spec.ts:1:1 \u203a x\n    [chromium] \u203a e2e\\b.spec.ts:2:1 \u203a y\n"
    + "  48 passed (3.0m)\n").encode()


def test_the_e2e_summary_keeps_failed_when_ten_failed_tests_are_listed_under_it():
    """L1: each failed test is listed (indented) under its count line; the block is read back far enough."""
    assert stage_checks.parse_counts("e2e", E2E_MANY_FAILED) == {"e2e_failed": 10, "e2e_flaky": 2, "e2e_passed": 48}
    many = b"  300 failed\n" + b"".join(b"    [chromium] x %d\n" % i for i in range(250)) + b"  1 passed (1m)\n"
    assert stage_checks.parse_counts("e2e", many) == {"e2e_failed": 300, "e2e_passed": 1}
    beyond = b"  9 failed\n" + b"    [chromium] x\n" * 400 + b"  1 passed (1m)\n"
    assert stage_checks.parse_counts("e2e", beyond) == {"e2e_passed": 1}  # bounded: never more than the window
    unindented = b"  9 failed\nsome other output\n  1 passed (1m)\n"
    assert stage_checks.parse_counts("e2e", unindented) == {"e2e_passed": 1}  # a non-indented line ends the block


@pytest.mark.parametrize("check, text", [
    ("pytest", "= \u0661\u0662 passed in 1.0s =\n"), ("pytest", "= \uff11\uff12 passed in 1.0s =\n"),
    ("verify", "      Tests  \u0663 passed (\u0663)\n"), ("e2e", "  \u0664\u0665 passed (1m)\n"),
])
def test_counts_read_only_ascii_digits(check, text):
    """L5: int() reads Arabic-Indic and full-width digits; the count patterns take 0-9 only."""
    assert stage_checks.parse_counts(check, text.encode("utf-8")) == {}


def test_a_flood_of_new_runs_never_evicts_an_active_loop_while_ended_runs_remain(monkeypatch):
    """L3: the run keys are least-recently-used, ended runs going first."""
    monkeypatch.setattr(script_report, "MAX_RUNS_KEPT", 5)
    r = reports()
    loop = new_run(r, "active loop")
    ended = [new_run(r, f"done {i}") for i in range(3)]
    for run in ended:
        assert r.handle({"op": "report_end", "run": run["run"], "run_key": run["run_key"], "outcome": "success"})[0] == 200
    for i in range(3):  # 1 + 3 + 3 = 7 > 5: two ended runs go, never the loop
        new_run(r, f"new {i}")
    assert r.counts["evicted"] == 2
    assert r.handle(score_body(loop))[0] == 200 and r.handle({"op": "report_run", "name": "it", "parent": loop["run"],
                                                                "parent_key": loop["run_key"]})[0] == 200
    assert r.handle(score_body(ended[0]))[:2] == (403, {"error": "refused"})  # an ended run went first


def test_a_used_run_moves_to_the_back_of_the_eviction_order(monkeypatch):
    monkeypatch.setattr(script_report, "MAX_RUNS_KEPT", 3)
    r = reports()
    old, mid = new_run(r, "old"), new_run(r, "mid")
    new_run(r, "third")
    assert r.handle(score_body(old))[0] == 200  # used: now the most recent
    new_run(r, "fourth")  # over the cap with no ended run: the least recently used ("mid") goes
    assert r.handle(score_body(old))[0] == 200
    assert r.handle(score_body(mid))[:2] == (403, {"error": "refused"})


def test_a_script_job_is_kill_on_close_and_the_collector_closing_terminates_it(tmp_path):
    """M3: a script run can never be adopted, so a collector stop ends its tree (an agent run's job is only closed,
    U5), and its job ends its tree when the last handle closes (a collector crash)."""
    h = dh(tmp_path)
    impl, rev = passed_review(h)
    _, record = start_checks(h, rev)
    name = launch_jobs.job_name(record.launch_id)
    assert getattr(h.jobs, "kill_on_close_jobs", []) == [name]  # only the script's job, never an agent's
    assert getattr(h.jobs, "unnamed", []) == [name]  # b9b B3: and only the script's job is anonymous
    before = list(h.jobs.terminated)
    h.launcher.close()
    assert h.jobs.terminated[len(before):] == [name]  # the script's job, not the ended agent steps'


def test_closing_the_collector_never_terminates_a_live_agent_run(tmp_path):
    """U5 still holds for Claude runs: close() only closes their job handles."""
    h = dh(tmp_path)
    step(h, "implementer", params={"brief_path": BRIEF, "slot": 4}, finish=False)  # still running
    assert h.launcher._live and not getattr(h.jobs, "kill_on_close_jobs", [])
    before = list(h.jobs.terminated)
    h.launcher.close()
    assert h.jobs.terminated == before


def test_a_command_s_leftover_processes_end_before_the_next_command_starts(tmp_path):
    """Nit: what a command started (a server pytest left running) is ended with the job before the next command."""
    h = dh(tmp_path)
    _, rev = passed_review(h)
    _, record = start_checks(h, rev)
    name = launch_jobs.job_name(record.launch_id)
    for expected in ("pytest", "verify", "e2e"):
        before = len(h.jobs.terminated)
        finish_current(h, b"", 0)
        assert h.jobs.terminated[before:] == [name]  # the job ended once, then the next command spawned in it
        assert expected in h.jobs.spawned[-1]["argv"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")
def test_a_real_script_job_takes_the_next_command_after_terminate_and_ends_its_tree_on_close():
    """The real job layer, on this machine: TerminateJobObject leaves the job usable for the next command, and with
    kill-on-close the last handle's close ends what runs in it."""
    import subprocess
    jobs = launch_jobs.WindowsJobs()
    job = jobs.create(f"mc-test-{uuid.uuid4()}")
    procs = []
    try:
        jobs.kill_on_close(job)
        sleeper = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
        first = jobs.spawn(sleeper, cwd=".", env=None, stdout=subprocess.DEVNULL, job=job, flags=0)
        procs.append(first.process)
        jobs.terminate(job)
        first.process.wait(timeout=10)
        second = jobs.spawn(sleeper, cwd=".", env=None, stdout=subprocess.DEVNULL, job=job, flags=0)
        procs.append(second.process)
        assert second.process.poll() is None and jobs.in_job(second.pid, second.created, job)
        jobs.close(job)
        job = None
        assert second.process.wait(timeout=10) is not None  # ended by the close
    finally:
        if job is not None:
            jobs.terminate(job)
            jobs.close(job)
        for p in procs:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=10)
            p.stdin.close()


# --- b9b planner code review: S1 (alerts and attention), P1 (stale open runs), S2 (no stuck for scripts) -------------------
def test_an_open_run_quiet_past_the_stale_threshold_no_longer_holds_a_place_under_the_cap(monkeypatch):
    """P1: a client that crashed without report_end would hold its places for good; a run counts toward the open caps
    only while it was reported within OPEN_QUIET_S (the board's own stale threshold), and any report keeps it open."""
    monkeypatch.setattr(script_report, "NEW_RUN_BURST", 10 ** 6)
    assert script_report.OPEN_QUIET_S == pj.STALE_IDLE_S
    clock = [0.0]
    r = reports(mono=lambda: clock[0])
    loops = [new_run(r, f"loop{i}") for i in range(script_report.MAX_OPEN_LOOPS)]
    assert r.handle({"op": "report_run", "name": "x"})[:2] == (429, {"error": "open cap"})
    clock[0] += script_report.OPEN_QUIET_S - 1
    assert r.handle(score_body(loops[0]))[0] == 200  # a score keeps loop 0 open
    clock[0] += 2  # every other loop is now quiet past the threshold
    assert r.handle({"op": "report_run", "name": "x"})[0] == 200
    for i in range(script_report.MAX_OPEN_LOOPS - 2):
        new_run(r, f"more{i}")
    assert r.handle({"op": "report_run", "name": "x"})[:2] == (429, {"error": "open cap"})  # loop 0 + x + 6 more
    # the iterations of one loop the same way
    loop = loops[0]
    child = {"op": "report_run", "name": "it", "parent": loop["run"], "parent_key": loop["run_key"]}
    for _ in range(script_report.MAX_OPEN_ITERATIONS):
        assert r.handle(child)[0] == 200
    assert r.handle(child)[:2] == (429, {"error": "open cap"})
    clock[0] += script_report.OPEN_QUIET_S + 1
    assert r.handle(score_body(loop))[0] == 200 and r.handle(child)[0] == 200  # the quiet iterations no longer count


def _attention_view(tmp_path, events):
    from tools import demo_agents
    path = tmp_path / "attention.sqlite3"
    with Store(path, SALT) as store:
        store.append(demo_agents.all_demo_events(NOW) + events)
    return api.AgentsView(path, clock=lambda: NOW, local_tz=timezone.utc, load_agents_settings=demo_agents.demo_settings)


def _failing_client_runs(n, *, at, parent=False):
    r = script_report.ScriptReports(SALT, now_ts=lambda: to_ts(at))
    events = []
    loop = new_run(r, "loop") if parent else None
    for i in range(n):
        extra = {"parent": loop["run"], "parent_key": loop["run_key"]} if loop else {}
        run = new_run(r, f"it{i}", **extra)
        assert r.handle({"op": "report_end", "run": run["run"], "run_key": run["run_key"], "outcome": "fail"})[0] == 200
        events += r.drain()
    if loop:
        assert r.handle({"op": "report_end", "run": loop["run"], "run_key": loop["run_key"], "outcome": "fail"})[0] == 200
        events += r.drain()
    return events


@pytest.mark.parametrize("parent", [False, True])
def test_a_client_s_failing_script_runs_raise_no_alert_and_need_no_one(tmp_path, monkeypatch, parent):
    """S1: any ingest-token holder can make script runs; 600 failing ones used to fill the 500 alerts (cut to the oldest)
    and push the user's approval out. A client script run (a loop and its iterations) never alerts nor counts."""
    monkeypatch.setattr(script_report, "NEW_RUN_BURST", 10 ** 6)
    monkeypatch.setattr(script_report, "MAX_OPEN_LOOPS", 10 ** 6)
    monkeypatch.setattr(script_report, "MAX_OPEN_ITERATIONS", 10 ** 6)
    view = _attention_view(tmp_path, _failing_client_runs(600, at=NOW - timedelta(hours=2), parent=parent))
    answer = api.attention(view, "off", now=NOW)
    assert sorted(a["kind"] for a in answer["alerts"]) == ["approval", "failed", "input"]  # the demo's own three
    assert sorted(i["reason"] for i in answer["items"]) == ["failed", "waiting_approval", "waiting_input"]
    assert all(i["kind"] != "script" for i in answer["items"]) and answer["count"] == 3


def test_the_attention_items_and_alerts_keep_the_waiting_ones_and_the_newest_failures(tmp_path, monkeypatch):
    """S1: both are bounded (MAX_ATTENTION_ITEMS); every waiting run first, then the NEWEST failures, still oldest
    first (a flood of old failures never hides the one that just came, nor an approval)."""
    from tools import demo_agents as d
    monkeypatch.setattr(api, "MAX_ATTENTION_ITEMS", 4)
    events = []
    for n in range(10):
        run = d.run_id("claude-code", 9000 + n)
        ts = to_ts(NOW - timedelta(minutes=30 - n))  # all ten end after the demo's approval (11:56) and failure (11:35)
        events += [d.started(run, ts), d.ended(run, to_ts(NOW - timedelta(seconds=200 - 10 * n)), "fail")]
    view = _attention_view(tmp_path, events)
    answer = api.attention(view, "off", now=NOW)
    reasons = [i["reason"] for i in answer["items"]]
    assert len(reasons) == 4 and reasons.count("failed") == 2
    assert {"waiting_input", "waiting_approval"} <= set(reasons)
    failed_ids = {i["run_id"] for i in answer["items"] if i["reason"] == "failed"}
    newest = {d.run_id("claude-code", 9008), d.run_id("claude-code", 9009)}
    assert failed_ids == newest  # the demo's own older failure and the 8 older ones are cut
    assert [i["since"] for i in answer["items"]] == sorted(i["since"] for i in answer["items"])
    served = [a for a in answer["alerts"] if a["kind"] in ("failed", "approval", "input")]
    assert len(served) == 4 and {a["run_id"] for a in served if a["kind"] == "failed"} == newest
    assert answer["count"] == 4


@pytest.mark.parametrize("minutes", [20, 90, 300])
def test_a_long_script_run_is_never_called_stuck(tmp_path, minutes):
    """S2: the stuck rules read an agent's turn (a prompt, tools, API retries); a script run has none of that, so a
    long checks command or a slow loop step looked stuck. Script runs are left out of the stuck rules."""
    r = script_report.ScriptReports(SALT, now_ts=lambda: to_ts(NOW - timedelta(minutes=minutes)))
    new_run(r, "checks-like")
    # and a stage-end checks run made by the launcher (source "launcher": not a client's, so S1 keeps it in attention),
    # working quietly through a long command
    from tools import demo_agents
    run, at = demo_agents.run_id(schema.AGENT_KIND_SCRIPT, 0x7A), to_ts(NOW - timedelta(minutes=minutes))
    kw = {"source": "launcher", "auth": "internal"}
    checks = [demo_agents._script_event("run.started", run, at, "c:started", {"script_name": "stage-end-checks"}, **kw),
              demo_agents._script_event("run.status", run, at, "c:working", {"status": "working"}, **kw)]
    view = store_view(tmp_path, r.drain() + checks)
    answer = api.attention(view, "off", now=NOW)
    assert answer["stuck"] == [] and [a for a in answer["alerts"] if a["kind"] == "stuck"] == []
    if minutes <= 90:  # it is listed, just not stuck (at 300 min the live tree no longer lists it)
        assert run in {row["run_id"] for row in api.live(view, "off", now=NOW)["tree"]["nodes"]}
