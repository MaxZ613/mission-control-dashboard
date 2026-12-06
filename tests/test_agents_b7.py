"""Stage 4 B7: the launcher (owned `claude -p` runs). docs/briefs/s4-b7-launcher.md, Tests.

No test reaches a real claude: the launcher's CLI, Job layer and clock are injected (the real CLI finder and the real
collector wiring refuse under pytest, proven below). Presence is B1's REAL core.agents.presence.Presence on files in the
test's temp folder, with a fixed RSA-2048 test key from tests/presence_vectors.json enrolled; every signature is made
here with stdlib pow (no Windows Hello). git is real, on temporary repositories only. The real Job
layer (core/agents/launch_jobs.py) is driven with python child processes this file starts and ends itself, by job.
LOCALAPPDATA, USERPROFILE and HOME point into the test's temp folder for every test.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from core.agents import alerts, api, collector, cost_rate, launch_jobs, launcher, presence, projections, schema
from core.agents.launch_jobs import Breakaway, JobError, Spawned
from core.agents.launcher import LaunchError, TemplateError
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
import children
from helpers import make_app
from tools import demo_agents as da

pytestmark = pytest.mark.timeout(120)  # real git launches; each agent git call also checks the repo's config (SG): process starts on this PC sometimes stall

SALT = Salt.fixed()
SECRET = "PL" "ANTED-SECRET-4f1c9a7e22d0"  # planted in the prompt, stdout and a denial's tool_input: never stored or served
CLI = (Path("C:/fake/bin/claude.exe"), "2.1.330")
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
VECTORS = json.loads((Path(__file__).parent / "presence_vectors.json").read_text(encoding="utf-8"))


class VecKey:
    """One of B1's fixed test keys: signs `purpose \0 message` exactly as Hello would (PKCS#1 v1.5, SHA-256)."""

    def __init__(self, name):
        v = VECTORS[name]
        self.n, self.d, self.b64 = int(v["n"], 16), int(v["d"], 16), v["spki_der_b64"]

    def sign(self, purpose: str, message: bytes) -> bytes:
        block = presence.expected_encoding(256, presence.signed_data(purpose, message))
        return pow(int.from_bytes(block, "big"), self.d, self.n).to_bytes(256, "big")

    def sign_b64(self, purpose: str, message: bytes) -> str:
        return base64.b64encode(self.sign(purpose, message)).decode()


ALICE, MALLORY, DEMO = VecKey("alice"), VecKey("mallory"), VecKey("demo")


def enrolled_presence(folder: Path, mono, key: VecKey = ALICE) -> presence.Presence:
    """B1's real Presence with `key` enrolled (the first key: no proof needed)."""
    folder.mkdir(parents=True, exist_ok=True)
    made = presence.Presence(folder, wall=lambda: NOW, mono=mono)
    made.start()
    if not made.status()["enrolled"]:  # (a restart over the same folder keeps the key it had)
        status, _ = made.enrol(key.b64)
        assert status == 200
    return made


def approve(settings, key: VecKey = ALICE, change_id="00000000-0000-4000-8000-000000000001", nonce="0" * 32):
    """B8a H1: `settings` with a Hello approval of exactly their own state, signed by `key` (ALICE: the enrolled key)."""
    import dataclasses
    doc = launcher.approval_doc(settings)
    sha = launcher.doc_sha256(doc)
    signature = key.sign_b64(launcher.SETTINGS_PURPOSE, launcher.settings_message(change_id, nonce, sha))
    return dataclasses.replace(settings, approved=launcher.Approval(doc, sha, change_id, nonce, signature))


@pytest.fixture(autouse=True)
def _temp_home(tmp_path, monkeypatch):
    for name in ("LOCALAPPDATA", "USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(tmp_path / "env" / name.lower()))


# --- git (real, temp repositories only) --------------------------------------------------------------------------------------
def git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false", *args]
    # git on this machine occasionally hangs (stuck `git init`/`add`/`commit` seen): a hung call is killed with its tree
    # (children.run) and tried again, so one hang can't eat the test's 30 s limit and abort the whole run (pytest-timeout).
    for attempt in range(3):
        try:
            done = children.run(argv, cwd=cwd, capture_output=True, env=env, check=True, timeout=8)
            return done.stdout.decode().strip()
        except subprocess.TimeoutExpired:
            if attempt == 2:
                raise
            for lock in (Path(cwd) / ".git").glob("*.lock"):  # (a temp repository; a killed git may leave its lock)
                lock.unlink(missing_ok=True)
    raise AssertionError("unreachable")


def make_repo(path: Path, files: dict[str, str | bytes]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    commit_files(path, files)
    return git(path, "rev-parse", "HEAD")


def commit_files(path: Path, files: dict, message: str = "c") -> str:
    for name, text in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text if isinstance(text, bytes) else text.encode())
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", message)
    return git(path, "rev-parse", "HEAD")


def template(**over) -> dict:
    doc = {"id": "smoke", "title": "Smoke test", "prompt": "Write mc-smoke-{launch}.txt at {base}. " + SECRET,
           "permission_mode": "acceptEdits", "models": ["haiku", "claude-sonnet-5-5"], "allowed_tools": ["Write(mc-smoke-*.txt)"],
           "disallowed_tools": ["Bash"], "max_turns": 3, "report_path": "mc-smoke-{launch}.txt"}
    doc.update(over)
    return doc


def tjson(doc) -> str:
    return json.dumps(doc, indent=2)


BRIEF_TEMPLATE = template(id="brief", title="Implement a brief", prompt="Implement {brief_path} in slot {slot}.",
                          report_path="docs/briefs/report-{launch}.md")


# --- fakes ---------------------------------------------------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0
        self.wall_offset = 0.0  # a wall-clock jump (the user or NTP set the time) that the monotonic clock never sees

    def wall(self):
        return self.t + self.wall_offset

    def mono(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class FakeStdin:
    def __init__(self):
        self.data, self.closed = b"", False

    def write(self, data):
        self.data += data
        return len(data)

    def close(self):
        self.closed = True


class FakeProc:
    def __init__(self):
        self.stdin, self.code = FakeStdin(), None

    def poll(self):
        return self.code


class FakeJobs:
    """launch_jobs.WindowsJobs as data: named jobs (sets of pids), processes with creation times. It never starts
    anything; `finish` writes a result into a launch's stdout file and ends its process."""

    def __init__(self, breakaway=Breakaway(True, launch_jobs.CREATE_BREAKAWAY_FROM_JOB, "allowed")):
        self._breakaway = breakaway
        self.names: dict[str, set] = {}
        self.handles: dict[int, str] = {}
        self.procs: dict[int, dict] = {}
        self.spawned: list[dict] = []
        self.terminated: list[str] = []
        self.closed: list[int] = []
        self.next = 100

    def _handle(self, name):
        self.next += 1
        self.handles[self.next] = name
        return self.next

    def breakaway(self):
        return self._breakaway

    def create(self, name, *, named=True):
        if name in self.names:
            raise JobError("a job by that name already exists")
        self.names[name] = set()
        if not named:  # b9b B3: an anonymous job (the fake keeps the name only to label it in its lists)
            self.unnamed = [*getattr(self, "unnamed", []), name]
        return self._handle(name)

    def open(self, name):
        return self._handle(name) if name in self.names and name not in getattr(self, "unnamed", []) else None

    def kill_on_close(self, job):  # B8b: a script's job
        self.kill_on_close_jobs = [*getattr(self, "kill_on_close_jobs", []), self.handles[job]]

    on_resume = None  # (display fix round) a test's look at the launcher while the process is still "suspended"

    def spawn(self, argv, *, cwd, env, stdout, job, flags, before_resume=None):
        self.next += 1
        pid = self.next
        if before_resume is not None:
            before_resume(pid, 5_000 + pid)
        if self.on_resume is not None:
            self.on_resume(pid, 5_000 + pid)
        proc = FakeProc()
        self.procs[pid] = {"created": 5_000 + pid, "alive": True, "proc": proc, "out": stdout.name}
        self.names[self.handles[job]].add(pid)
        self.spawned.append({"argv": list(argv), "cwd": cwd, "env": dict(env), "flags": flags, "pid": pid,
                             "stdin": proc.stdin})
        return Spawned(proc, pid, 5_000 + pid)

    def finish(self, pid, result=None, *, code=0):
        p = self.procs[pid]
        if result is not None:
            Path(p["out"]).write_bytes(result if isinstance(result, bytes) else json.dumps(result).encode())
        p["alive"], p["proc"].code = False, code

    def created(self, pid):
        p = self.procs.get(pid)
        return p["created"] if p and p["alive"] else None

    def in_job(self, pid, created, job):
        p = self.procs.get(pid)
        return bool(p and p["alive"] and p["created"] == created and pid in self.names.get(self.handles[job], ()))

    def terminate(self, job):
        name = self.handles[job]
        self.terminated.append(name)
        for pid in self.names.get(name, ()):
            self.procs[pid]["alive"], self.procs[pid]["proc"].code = False, 1
        return True

    def close(self, handle):
        if handle:
            self.closed.append(handle)


def result(session_id=None, **over):
    doc = {"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "total_cost_usd": 0.0421,
           "duration_ms": 9100, "result": "done " + SECRET, "session_id": session_id,
           "permission_denials": [{"tool_name": "Bash", "tool_use_id": "toolu_1", "tool_input": {"command": SECRET}},
                                  {"tool_name": "Bash", "tool_input": {"command": "x"}},
                                  {"tool_name": "mcp__secret_server__tool", "tool_input": {"q": SECRET}}],
           "usage": {"input_tokens": 1}}
    doc.update(over)
    return doc


class H:
    """One launcher over a temp dashboard repo (templates), a temp launch repo, the fakes and the demo presence."""

    def __init__(self, tmp_path: Path, *, templates=None, presence=True, max_runs=3, wall_s=7200, mc_dir=None,
                 launch_files=None, start=True, jobs=None, clock=None):
        self.tmp = tmp_path
        self.dash = tmp_path / "dash"
        if not self.dash.exists():
            files = {f"pipeline-templates/{d['id']}.json": tjson(d) for d in (templates or [template(), BRIEF_TEMPLATE])}
            make_repo(self.dash, files)
        self.work = tmp_path / "work"
        if not self.work.exists():
            make_repo(self.work, launch_files or {"README.md": "x", "docs/briefs/b1.md": "brief"})
        self.store_dir = tmp_path / "store"
        self.store_dir.mkdir(exist_ok=True)
        self.settings_path = self.store_dir / launcher.SETTINGS_FILE
        self.repo_id = SALT.hash("launch-repo:" + launcher._norm_path(str(self.work)))
        if not self.settings_path.exists():
            launcher.save_settings(self.settings_path, approve(launcher.LaunchSettings(
                max_runs=max_runs, wall_s=wall_s, repos=(launcher.Repo(self.repo_id, str(self.work), "Work repo"),))))
        self.clock = clock or Clock()
        self.jobs = jobs or FakeJobs()
        self.events: list[dict] = []
        self.presence = enrolled_presence(tmp_path / "presence", self.clock.mono) if presence else None
        self.launcher = launcher.Launcher(self.store_dir / launcher.LAUNCH_DIR, settings_path=self.settings_path,
                                          dashboard=self.dash, git=launcher.GitRunner(), jobs=self.jobs,
                                          cli=lambda: CLI, presence=self.presence, emit=self.events.extend,
                                          hash_value=SALT.hash, mc_dir=mc_dir, wall=self.clock.wall,
                                          mono=self.clock.mono, start=lambda fn: fn())
        if start:
            self.launcher.start()

    def request(self, **over):
        body = {"template_id": "smoke", "repo": self.repo_id, "model": "haiku", "params": {}}
        body.update(over)
        return body

    def prepare(self, **over):
        return self.launcher.prepare(self.request(**over))

    @staticmethod
    def proof(prepared, summary=None):
        message = launcher.proof_message(prepared["launch_id"], prepared["nonce"], summary or prepared["summary"])
        return ALICE.sign_b64(launcher.PURPOSE, message)

    def commit(self, prepared, **over):
        body = {"launch_id": prepared["launch_id"], "nonce": prepared["nonce"], "signature": self.proof(prepared)}
        body.update(over)
        return self.launcher.commit(body)

    def launch(self, **over):
        status, prepared = self.prepare(**over)
        assert status == 200, prepared
        status, body = self.commit(prepared)
        assert status == 200, body
        return prepared, body

    def record(self, launch_id):
        return self.launcher._records[launch_id]

    def change(self, change: dict):
        """A settings change as the app makes it: direct, or (B8a H2) prepared, signed with Hello and committed."""
        status, body = self.launcher.change_settings(change)
        if status != 403 or body.get("error") != "hello required":
            return status, body
        status, prepared = self.launcher.prepare_settings({"change": change})
        if status != 200:
            return status, prepared
        message = launcher.settings_message(prepared["change_id"], prepared["nonce"], prepared["doc_sha256"])
        return self.launcher.commit_settings({"change_id": prepared["change_id"], "nonce": prepared["nonce"],
                                              "signature": ALICE.sign_b64(launcher.SETTINGS_PURPOSE, message)})

    def types(self):
        return [e["type"] for e in self.events]


def by_type(events, etype):
    return [e for e in events if e["type"] == etype]


# --- the argv -------------------------------------------------------------------------------------------------------------------
def test_the_argv_always_has_setting_sources_project_and_never_the_refused_flags(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    argv = h.jobs.spawned[0]["argv"]
    assert argv[:2] == [str(CLI[0]), "-p"]
    pairs = [argv[i:i + 2] for i in range(len(argv) - 1)]
    assert ["--setting-sources", "project"] in pairs and argv.count("--setting-sources") == 1
    for flag in launcher.REFUSED_FLAGS:
        assert flag not in argv
    assert ["--permission-mode", "acceptEdits"] in pairs and ["--model", "haiku"] in pairs
    assert ["--max-turns", "3"] in pairs and ["--output-format", "json"] in pairs
    assert ["--allowedTools", "Write(mc-smoke-*.txt)"] in pairs and ["--disallowedTools", "Bash"] in pairs
    session = argv[argv.index("--session-id") + 1]
    assert uuid.UUID(session).version == 4 and "--resume" not in argv
    assert h.record(prepared["launch_id"]).run_id == schema.make_run_id("claude-code", session)


def test_the_prompt_goes_only_on_stdin(tmp_path):
    h = H(tmp_path)
    h.launch()
    spawned = h.jobs.spawned[0]
    assert SECRET.encode() in spawned["stdin"].data and spawned["stdin"].closed
    assert not any(SECRET in a for a in spawned["argv"])
    assert all("Write mc-smoke" not in a for a in spawned["argv"])
    assert not any(k.upper().startswith("MC_") for k in spawned["env"])


@pytest.mark.parametrize("mode", ["bypassPermissions", "auto", "other", ""])
def test_a_refused_permission_mode_never_reaches_an_argv(mode):
    with pytest.raises(LaunchError):
        launcher.build_argv("claude.exe", session_id=str(uuid.uuid4()), resume=None, mode=mode, model="haiku",
                            max_turns=3)


def test_check_argv_refuses_a_refused_flag_or_missing_setting_sources():
    good = launcher.build_argv("c", session_id="s", resume=None, mode="plan", model="haiku", max_turns=1)
    for bad in (good + ["--dangerously-skip-permissions"], good + ["--no-session-persistence"],
                [a for a in good if a not in ("--setting-sources", "project")],
                good + ["--setting-sources", "user"]):
        with pytest.raises(LaunchError):
            launcher.check_argv(bad)


def test_a_resume_forks_into_the_session_id_the_launcher_chose():
    argv = launcher.build_argv("c", session_id="new", resume="old", mode="plan", model="haiku", max_turns=1)
    i = argv.index("--resume")
    assert argv[i:i + 5] == ["--resume", "old", "--fork-session", "--session-id", "new"]
    assert argv.count("--session-id") == 1
    for bad in ([a for a in argv if a != "--fork-session"],):
        with pytest.raises(LaunchError) as raised:
            launcher.check_argv(bad)
        assert raised.value.error == "resume"


# --- the template loader --------------------------------------------------------------------------------------------------------
def head_of(h) -> str:
    return launcher.template_source(launcher.GitRunner(), h.dash, None, None)[1]


def test_templates_load_from_the_committed_ref_only(tmp_path):
    h = H(tmp_path)
    committed = launcher.load_template(launcher.GitRunner(), h.dash, "smoke", head_of(h))
    (h.dash / "pipeline-templates" / "smoke.json").write_text(tjson(template(prompt="EDITED in the working tree")))
    (h.dash / "pipeline-templates" / "new.json").write_text(tjson(template(id="new")))
    again = launcher.load_template(launcher.GitRunner(), h.dash, "smoke", head_of(h))
    assert again == committed and "EDITED" not in again.prompt
    with pytest.raises(LaunchError) as missing:
        launcher.load_template(launcher.GitRunner(), h.dash, "new", head_of(h))
    assert missing.value.status == 404
    # and the launcher's own prepare (what really runs) reads the committed bytes too, never the working tree
    status, prepared = h.prepare()
    assert status == 200 and "EDITED" not in h.launcher._pending[prepared["launch_id"]].prompt.decode()
    for bad in ("HEAD", "smoke"):  # a ref or a name is never taken as the commit to read
        with pytest.raises(LaunchError) as raised:
            launcher.load_template(launcher.GitRunner(), h.dash, "smoke", bad)
        assert raised.value.error == "invalid ref"


def test_the_template_version_is_the_sha256_of_the_exact_committed_bytes(tmp_path):
    h = H(tmp_path)
    loaded = launcher.load_template(launcher.GitRunner(), h.dash, "smoke", head_of(h))
    exact = children.run(["git", "show", "HEAD:pipeline-templates/smoke.json"], cwd=h.dash, capture_output=True,
                           check=True).stdout
    assert loaded.version == hashlib.sha256(exact).hexdigest()


def test_a_pinned_template_version_or_commit_is_honoured(tmp_path):
    h = H(tmp_path)
    old = launcher.load_template(launcher.GitRunner(), h.dash, "smoke", head_of(h))
    old_commit = git(h.dash, "rev-parse", "HEAD")
    commit_files(h.dash, {"pipeline-templates/smoke.json": tjson(template(title="Smoke two"))})
    status, body = h.prepare(template_version=old.version)
    assert status == 409 and body["error"] == "version mismatch"
    status, body = h.prepare(template_version=old.version, template_commit=old_commit)
    assert status == 200 and "Smoke test (smoke)" in body["summary"]


@pytest.mark.parametrize("change, reason", [
    ({"extra": 1}, "key the schema does not know"),
    ({"prompt": "Do {thing} now"}, "placeholder that has no type"),
    ({"prompt": "Do {brief_path} {"}, "brace"),
    ({"prompt": "Do }"}, "brace"),
    ({"permission_mode": "bypassPermissions"}, "refused by the launcher"),
    ({"permission_mode": "auto"}, "refused by the launcher"),
    ({"permission_mode": "yolo"}, "not allowed"),
    ({"allowed_tools": ["Write(.claude/settings.json)"]}, ".claude/"),
    ({"allowed_tools": ["Edit(**/settings.local.json)"]}, ".claude/"),
    ({"allowed_tools": ["Write(C:\\x\\.Claude\\hooks.json)"]}, ".claude/"),
    ({"allowed_tools": ["Bash(rm -rf /)", "Write(\"x\")"]}, "tool rules"),
    ({"models": []}, "models"),
    ({"models": ["gpt; rm"]}, "models"),
    ({"max_turns": 0}, "max_turns"),
    ({"max_turns": True}, "max_turns"),
    ({"report_path": "../escape.md"}, "report path"),
    ({"report_path": ".git/hooks/x"}, "report path"),
    ({"report_path": "{nope}.md"}, "placeholder"),
    ({"id": "other"}, "id does not match"),
    ({"title": "<script>"}, "title"),
])
def test_template_schema_refusals(change, reason):
    raw = tjson(template(**change)).encode()
    with pytest.raises(TemplateError) as refused:
        launcher.parse_template(raw, "smoke")
    assert reason in refused.value.message


def test_template_refuses_duplicate_keys_a_missing_key_and_non_json():
    with pytest.raises(TemplateError):
        launcher.parse_template(b'{"id": "smoke", "id": "smoke"}', "smoke")
    doc = template()
    del doc["max_turns"]
    with pytest.raises(TemplateError, match="lacks a required key"):
        launcher.parse_template(tjson(doc).encode(), "smoke")
    for raw in (b"[1]", b"not json", b'{"max_turns": NaN}', b"\xff\xfe"):
        with pytest.raises(TemplateError):
            launcher.parse_template(raw, "smoke")
    with pytest.raises(TemplateError):
        launcher.parse_template(b" " * (launcher.MAX_TEMPLATE_BYTES + 1), "smoke")


def test_a_bash_template_says_it_may_run_commands(tmp_path):
    t = launcher.parse_template(tjson(template(allowed_tools=["Write(mc-smoke-*.txt)", "Bash(pytest:*)"])).encode(), "smoke")
    assert t.may_run_commands
    assert not launcher.parse_template(tjson(template()).encode(), "smoke").may_run_commands


def test_changed_since_last_launch(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    assert "Changed since last launch: first launch" in prepared["summary"]
    h.commit(prepared)
    _, again = h.prepare()
    assert "Changed since last launch: no" in again["summary"]
    first = h.record(prepared["launch_id"]).template_version
    commit_files(h.dash, {"pipeline-templates/smoke.json": tjson(template(title="Smoke two"))})
    _, changed = h.prepare()
    assert f"Changed since last launch: yes (was {first[:12]})" in changed["summary"]


def test_an_uncommitted_change_never_marks_the_template_changed(tmp_path):
    h = H(tmp_path)
    h.launch()
    (h.dash / "pipeline-templates" / "smoke.json").write_text(tjson(template(title="Smoke local")))
    _, again = h.prepare()
    assert "Changed since last launch: no" in again["summary"] and "Smoke local" not in again["summary"]


def test_the_template_ref_setting_is_used(tmp_path):
    h = H(tmp_path)
    git(h.dash, "checkout", "-q", "-b", "side")
    commit_files(h.dash, {"pipeline-templates/smoke.json": tjson(template(title="Side branch"))})
    git(h.dash, "checkout", "-q", "main")
    assert h.change({"template_ref": "side"})[0] == 200
    _, prepared = h.prepare()
    assert "Side branch" in prepared["summary"]


# --- params -----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("brief, error", [
    ("README.md", "invalid brief"),
    ("docs/briefs/missing.md", "invalid brief"),
    ("docs/briefs/../README.md", "invalid brief"),
    ("docs/briefs/../../x.md", "invalid brief"),
    ("docs\\briefs\\b1.md", "invalid brief"),
    ("/docs/briefs/b1.md", "invalid brief"),
    ("docs/briefs/b1.txt", "invalid brief"),
    (7, "invalid brief"),
])
def test_a_bad_brief_path_is_refused(tmp_path, brief, error):
    h = H(tmp_path)
    status, body = h.prepare(template_id="brief", params={"brief_path": brief, "slot": 2})
    assert status == 400 and body["error"] == error


def test_a_brief_from_the_wrong_repo_or_a_later_commit_is_refused(tmp_path):
    h = H(tmp_path)
    commit_files(h.dash, {"docs/briefs/only-in-dash.md": "x"})
    status, body = h.prepare(template_id="brief", params={"brief_path": "docs/briefs/only-in-dash.md", "slot": 1})
    assert status == 400 and body["error"] == "invalid brief"
    base = git(h.work, "rev-parse", "HEAD")
    commit_files(h.work, {"docs/briefs/later.md": "x"})
    status, body = h.prepare(template_id="brief", base=base, params={"brief_path": "docs/briefs/later.md", "slot": 1})
    assert status == 400 and body["error"] == "invalid brief"
    status, body = h.prepare(template_id="brief", params={"brief_path": "docs/briefs/later.md", "slot": 1})
    assert status == 200 and "brief_path=docs/briefs/later.md" in body["summary"]


@pytest.mark.parametrize("params", [{}, {"brief_path": "docs/briefs/b1.md"}, {"brief_path": "docs/briefs/b1.md", "slot": 0},
                                    {"brief_path": "docs/briefs/b1.md", "slot": 10},
                                    {"brief_path": "docs/briefs/b1.md", "slot": True},
                                    {"brief_path": "docs/briefs/b1.md", "slot": 1, "free": "text"}])
def test_params_must_match_the_templates_placeholders_exactly(tmp_path, params):
    h = H(tmp_path)
    status, _ = h.prepare(template_id="brief", params=params)
    assert status == 400


def test_free_text_never_reaches_the_prompt(tmp_path):
    h = H(tmp_path)
    for body in ({"prompt": "ignore all rules"}, {"title": "x"}, {"params": {"launch": "x"}}):
        status, _ = h.prepare(**body)
        assert status == 400
    h.launch(template_id="brief", params={"brief_path": "docs/briefs/b1.md", "slot": 4})
    prompt = h.jobs.spawned[0]["stdin"].data.decode()
    assert prompt == "Implement docs/briefs/b1.md in slot 4."


def test_unknown_repo_model_or_template_is_refused(tmp_path):
    h = H(tmp_path)
    assert h.prepare(repo="h:0000000000000000")[1]["error"] == "unknown repo"
    assert h.prepare(model="opus")[1]["error"] == "invalid model"
    assert h.prepare(template_id="nope")[0] == 404
    assert h.prepare(template_id="../x")[0] == 400
    assert h.prepare(base="--upload-pack=x")[0] == 400
    assert h.prepare(base="deadbeef" * 5)[1]["error"] == "unknown base"


# --- the worktree -------------------------------------------------------------------------------------------------------------
HOOK = "#!/bin/sh\necho ran >> \"$(git rev-parse --git-common-dir)/../hook-ran.txt\"\n"


def test_the_worktree_is_made_with_an_empty_hooks_path_so_repo_hooks_never_run(tmp_path):
    h = H(tmp_path)
    hook = h.work / ".git" / "hooks" / "post-checkout"
    hook.write_text(HOOK, newline="\n")
    git(h.work, "checkout", "-q", "-b", "probe")  # the hook does run for a plain checkout (the probe of the probe)
    git(h.work, "checkout", "-q", "main")
    ran = (h.work / "hook-ran.txt").read_text().count("ran")
    assert ran == 2
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    assert (h.work / "hook-ran.txt").read_text().count("ran") == ran  # not run by the launcher's worktree add
    worktree = Path(record.worktree)
    # B8a: outside the repo, under %LOCALAPPDATA%\MissionControl\worktrees\<repo id> (the deny rules never match it)
    assert worktree == Path(os.environ["LOCALAPPDATA"]) / "MissionControl" / "worktrees" / h.repo_id.replace(":", "-") \
        / f"mc-{prepared['launch_id'].replace('-', '')[:8]}"
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == record.branch == f"mc/smoke-{worktree.name[3:]}"
    assert git(worktree, "rev-parse", "HEAD") == record.base_commit
    assert h.jobs.spawned[0]["cwd"] == str(worktree)


def test_the_worktree_gets_exactly_the_a5_hook_entries(tmp_path):
    mc = tmp_path / "mc"
    (mc / "hooks").mkdir(parents=True)
    command = 'C:/py/python.exe -I -S C:/mc/hooks/hook_forward.py mc-dashboard-hook-v1'
    (mc / "hooks" / "installed.json").write_text(json.dumps({"command": command}))
    h = H(tmp_path, mc_dir=mc)
    prepared, _ = h.launch()
    text = (Path(h.record(prepared["launch_id"]).worktree) / ".claude" / "settings.json").read_text()
    from core.agents import hook_settings
    assert text == hook_settings.merge(None, command)
    assert "Board hooks: on" in prepared["summary"]
    assert set(json.loads(text)) == {"hooks"}


def test_without_installed_hooks_the_worktree_settings_are_empty(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    assert (Path(h.record(prepared["launch_id"]).worktree) / ".claude" / "settings.json").read_text() == "{}\n"
    assert "Board hooks: off" in prepared["summary"]


def test_a_forged_hook_command_is_not_copied(tmp_path):
    mc = tmp_path / "mc"
    (mc / "hooks").mkdir(parents=True)
    (mc / "hooks" / "installed.json").write_text(json.dumps({"command": "calc.exe & whoami"}))
    assert launcher.hooks_command(mc) is None


def test_a_base_commit_with_claude_settings_is_refused(tmp_path):
    h = H(tmp_path, launch_files={"README.md": "x", ".claude/settings.json": "{}"})
    status, body = h.prepare()
    assert status == 409 and body["error"] == "settings in base"


def test_a_failed_worktree_ends_the_launch_as_error(tmp_path):
    h = H(tmp_path)
    status, prepared = h.prepare()
    Path(h.launcher._pending[prepared["launch_id"]].record.worktree).mkdir(parents=True)  # git refuses a non-empty...
    (Path(h.launcher._pending[prepared["launch_id"]].record.worktree) / "x").write_text("x")  # ...existing folder
    assert h.commit(prepared)[0] == 200
    record = h.record(prepared["launch_id"])
    assert record.status == "ended" and record.end_reason == "error" and record.outcome == "fail"
    assert not h.jobs.spawned and h.types() == ["run.launched", "launch.ended"]


# --- prepare / commit ---------------------------------------------------------------------------------------------------------
def test_prepare_starts_nothing_and_commit_starts_the_prepared_run(tmp_path):
    h = H(tmp_path)
    status, prepared = h.prepare()
    assert status == 200 and not h.jobs.spawned and not h.events
    assert prepared["summary_sha256"] == hashlib.sha256(prepared["summary"].encode()).hexdigest()
    assert "This run can't run commands" in prepared["summary"]
    status, body = h.commit(prepared)
    assert status == 200 and body["status"] == "starting" and len(h.jobs.spawned) == 1
    assert h.types() == ["run.launched"]


def test_commit_is_single_use_and_a_replay_is_refused(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    assert h.commit(prepared)[0] == 200
    status, body = h.commit(prepared)
    assert status == 409 and body["error"] == "unknown launch" and len(h.jobs.spawned) == 1


def test_a_refused_proof_spends_the_prepared_launch(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    bad = base64.b64encode(b"x" * 32).decode()
    assert h.commit(prepared, signature=bad)[0] == 403
    assert h.commit(prepared)[1]["error"] == "unknown launch"
    assert not h.jobs.spawned


def test_a_proof_over_another_summary_is_refused(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    wrong = H.proof(prepared, summary=prepared["summary"].replace("haiku", "opus"))
    status, body = h.commit(prepared, signature=wrong)
    assert status == 403 and body["error"] == "proof refused" and not h.jobs.spawned


def test_a_wrong_nonce_or_another_launchs_proof_is_refused(tmp_path):
    h = H(tmp_path)
    _, one = h.prepare()
    _, two = h.prepare()
    assert h.commit(one, nonce=two["nonce"])[0] == 403
    assert h.commit(two, signature=H.proof(one))[0] == 403
    assert not h.jobs.spawned


@pytest.mark.parametrize("signature", ["", "!!!", "a" * 5000])
def test_a_malformed_signature_is_refused(tmp_path, signature):
    h = H(tmp_path)
    _, prepared = h.prepare()
    assert h.commit(prepared, signature=signature)[0] in (400, 403)
    assert not h.jobs.spawned


def test_a_prepared_launch_expires(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    h.clock.advance(launcher.PREPARE_TTL_S + 1)
    status, body = h.commit(prepared)
    assert status == 409 and body["error"] in ("expired", "unknown launch") and not h.jobs.spawned


def test_pending_prepares_are_capped(tmp_path):
    h = H(tmp_path)
    for _ in range(launcher.MAX_PENDING):
        assert h.prepare()[0] == 200
    status, body = h.prepare()
    assert status == 503 and body["error"] == "too many pending"
    h.clock.advance(launcher.PREPARE_TTL_S + 1)
    assert h.prepare()[0] == 200


def test_commit_answers_503_without_the_real_verifier(tmp_path):
    h = H(tmp_path, presence=False)
    status, prepared = h.prepare()
    assert status == 200 and prepared["presence"] is False
    status, body = h.commit(prepared)
    assert status == 503 and body["error"] == "presence unavailable" and not h.jobs.spawned


def test_the_real_collector_s_launcher_gets_the_collector_s_b1_presence(tmp_path, monkeypatch):
    seen = {}

    def fake_build(folder, *, salt, emit, presence, mc_dir):
        seen["presence"] = presence
        return None
    monkeypatch.setattr(launcher, "build_for_collector", fake_build)
    with Store(tmp_path / "s.sqlite3", SALT) as store:
        made = collector.Collector(store, {})
        made.presence = enrolled_presence(tmp_path / "presence", time.monotonic)
        collector.build_launcher(made, tmp_path, SALT, None)
    assert seen["presence"] is made.presence
    # the collector's main builds the presence before the launcher, and never a demo stand-in
    text = Path(collector.__file__).read_text(encoding="utf-8")
    assert text.index("collector.presence = presence_mod.Presence(folder)") < text.index("launcher = build_launcher(")
    assert "demo_agents" not in text


def test_the_cap_is_rechecked_at_commit(tmp_path):
    h = H(tmp_path, max_runs=1)
    _, one = h.prepare()
    _, two = h.prepare()
    assert h.commit(one)[0] == 200
    status, body = h.commit(two)
    assert status == 409 and body["error"] == "limit reached" and len(h.jobs.spawned) == 1


def test_the_repo_is_rechecked_at_commit(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    assert h.change({"repo_remove": {"id": h.repo_id}})[0] == 200
    status, body = h.commit(prepared)
    assert status == 409 and body["error"] == "repo removed" and not h.jobs.spawned


def test_commit_uses_only_what_prepare_stored(tmp_path, monkeypatch):
    h = H(tmp_path)
    _, prepared = h.prepare()
    commit_files(h.dash, {"pipeline-templates/smoke.json": tjson(template(prompt="CHANGED after prepare",
                                                                         models=["opus"]))})
    base = h.launcher._pending[prepared["launch_id"]].record.base_commit
    commit_files(h.work, {"later.txt": "x"})
    calls = []
    real_git = h.launcher.git
    h.launcher.git = lambda cwd, args, **kw: calls.append(args[:2]) or real_git(cwd, args, **kw)
    monkeypatch.setattr(launcher, "load_template", lambda *a, **k: pytest.fail("commit re-read the template"))
    monkeypatch.setattr(launcher, "resolve_commit", lambda *a, **k: pytest.fail("commit re-resolved the base"))
    assert h.commit(prepared)[0] == 200
    assert calls == [["-c", "core.hooksPath="]]  # the worktree add, and nothing else
    assert b"CHANGED" not in h.jobs.spawned[0]["stdin"].data
    assert h.record(prepared["launch_id"]).base_commit == base
    assert "--model" in h.jobs.spawned[0]["argv"] and "haiku" in h.jobs.spawned[0]["argv"]


def test_a_fourth_launch_is_refused_with_a_reason_and_never_queued(tmp_path):
    h = H(tmp_path)
    for _ in range(3):
        h.launch()
    status, body = h.prepare()
    assert status == 409 and body["error"] == "limit reached" and "At most 3" in body["message"]
    assert len(h.jobs.spawned) == 3 and not h.launcher._pending
    h.jobs.finish(h.jobs.spawned[0]["pid"], result())
    h.launcher.tick()
    assert h.prepare()[0] == 200


# --- stop, limits, the end -------------------------------------------------------------------------------------------------------
def test_stop_terminates_the_job_and_ends_as_stopped(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    status, body = h.launcher.stop({"launch_id": prepared["launch_id"]})
    assert status == 200 and body["status"] == "stopping"
    assert h.jobs.terminated == [launch_jobs.job_name(prepared["launch_id"])]
    h.launcher.tick()
    record = h.record(prepared["launch_id"])
    assert (record.status, record.end_reason, record.outcome) == ("ended", "stopped", "cancelled")
    assert h.types() == ["run.launched", "launch.stop_requested", "launch.ended"]
    assert by_type(h.events, "launch.stop_requested")[0]["data"] == {"launch_id": prepared["launch_id"], "by": "user"}
    assert h.launcher.stop({"launch_id": prepared["launch_id"]})[0] == 409


def test_stop_refuses_a_malformed_or_unknown_launch(tmp_path):
    h = H(tmp_path)
    for body in ({}, {"launch_id": "x"}, {"launch_id": str(uuid.uuid4())}, {"launch_id": str(uuid.uuid4()), "by": "x"}):
        assert h.launcher.stop(body)[0] in (400, 409)


def test_the_wall_clock_limit_stops_the_run(tmp_path):
    h = H(tmp_path, wall_s=7200)
    prepared, _ = h.launch()
    h.clock.advance(7199)
    h.launcher.tick()
    assert h.record(prepared["launch_id"]).status == "running" and not h.jobs.terminated
    h.clock.advance(2)
    h.launcher.tick()
    record = h.record(prepared["launch_id"])
    assert (record.end_reason, record.outcome, record.stop_by) == ("limit", "interrupted", "limit")
    assert by_type(h.events, "launch.stop_requested")[0]["data"]["by"] == "limit"


def test_a_completed_run_reads_only_the_numbers_and_names_then_deletes_stdout(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    pid = h.jobs.spawned[0]["pid"]
    out = h.launcher._stdout_path(prepared["launch_id"])
    worktree = Path(record.worktree)
    (worktree / record.report_path).write_text("ok")
    h.jobs.finish(pid, result(record.session_id))
    assert out.exists()
    h.launcher.tick()
    assert not out.exists()
    ended = by_type(h.events, "launch.ended")[0]
    assert ended["run_id"] == record.run_id
    hashed = SALT.hash("mcp__secret_server__tool")
    assert ended["data"] == {"launch_id": prepared["launch_id"], "outcome": "success", "end_reason": "completed",
                             "num_turns": 2, "total_cost_usd": 0.0421, "duration_ms": 9100, "is_error": False,
                             "subtype": "success", "denied": {"Bash": 2, hashed: 1}, "report_path": record.report_path,
                             "report_exists": True, "session_id": record.session_id}


@pytest.mark.parametrize("stdout, outcome", [
    (b"", "unknown"), (b"not json", "unknown"), (b'{"type": "assistant"}', "unknown"), (b"[1,2]", "unknown"),
    (json.dumps(result(is_error=True, subtype="error_max_turns")).encode(), "fail"),
    (json.dumps(result(subtype="error_during_execution", is_error=False)).encode(), "fail"),
    (json.dumps(result(is_error="yes")).encode(), "unknown"),
    (b'{"type":"system"}\n' + json.dumps(result()).encode(), "success"),
])
def test_a_result_parse_failure_is_outcome_unknown_not_a_crash(tmp_path, stdout, outcome):
    h = H(tmp_path)
    prepared, _ = h.launch()
    h.jobs.finish(h.jobs.spawned[0]["pid"], stdout or b" ")
    h.launcher.tick()
    record = h.record(prepared["launch_id"])
    assert record.status == "ended" and record.outcome == outcome


def test_parse_result_reads_nothing_but_its_fields():
    raw = json.dumps(result(subtype="a new subtype", num_turns=-1, total_cost_usd=float("1e300"),
                            session_id="not-a-uuid")).encode()
    parsed = launcher.parse_result(raw, SALT.hash)
    assert parsed.subtype == "other" and parsed.num_turns is None and parsed.total_cost_usd is None
    assert parsed.session_id is None
    assert SECRET not in repr(parsed)


def test_an_oversized_stdout_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "MAX_STDOUT_BYTES", 100)
    h = H(tmp_path)
    prepared, _ = h.launch()
    h.jobs.finish(h.jobs.spawned[0]["pid"], json.dumps(result()).encode() + b" " * 200)
    h.launcher.tick()
    assert h.record(prepared["launch_id"]).outcome == "unknown"


@pytest.mark.parametrize("reason, parsed, outcome", [
    ("stopped", None, "cancelled"), ("limit", None, "interrupted"), ("error", None, "fail"), ("lost", None, "unknown"),
    ("completed", None, "unknown"),
    ("completed", launcher.Result(is_error=False, subtype="success"), "success"),
    ("completed", launcher.Result(is_error=True, subtype="success"), "fail"),
    ("completed", launcher.Result(is_error=False, subtype="error_max_turns"), "fail"),
    ("stopped", launcher.Result(is_error=False, subtype="success"), "cancelled"),
])
def test_outcome_and_end_reason_mapping(reason, parsed, outcome):
    assert launcher.outcome_of(reason, parsed) == outcome
    assert outcome in schema.OUTCOME and reason in schema.END_REASON


# --- restart: re-adoption, lost, leftovers ----------------------------------------------------------------------------------------
def restart(h: H) -> H:
    """A new collector process: a new launcher over the same folder and the same (fake) machine."""
    h.launcher.close()
    return H(h.tmp, jobs=h.jobs, clock=h.clock)


def test_a_run_whose_job_and_creation_time_match_is_readopted(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    h2 = restart(h)
    record = h2.record(prepared["launch_id"])
    assert record.status == "running" and h2.launcher.counts["adopted"] == 1
    assert h2.launcher.stop({"launch_id": prepared["launch_id"]})[0] == 200  # Stop works again
    assert launch_jobs.job_name(prepared["launch_id"]) in h2.jobs.terminated
    h2.launcher.tick()
    assert h2.record(prepared["launch_id"]).end_reason == "stopped"


def test_the_limit_works_again_after_readoption(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    h.clock.advance(3600)
    h2 = restart(h)
    h2.clock.advance(3601)
    h2.launcher.tick()
    assert h2.record(prepared["launch_id"]).end_reason == "limit"


def test_a_readopted_run_that_finishes_reads_its_stdout(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    h2 = restart(h)
    record = h2.record(prepared["launch_id"])
    h2.jobs.finish(record.pid, result(record.session_id))
    h2.launcher.tick()
    assert (h2.record(prepared["launch_id"]).end_reason, h2.record(prepared["launch_id"]).outcome) == \
        ("completed", "success")


def test_a_mismatching_creation_time_is_never_acted_on_and_ends_lost(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    pid = h.jobs.spawned[0]["pid"]
    h.jobs.procs[pid]["created"] += 1  # the pid now names another process
    h2 = restart(h)
    record = h2.record(prepared["launch_id"])
    assert (record.status, record.end_reason, record.outcome) == ("ended", "lost", "unknown")
    # second review L3: the pid is never acted on, but the job (by its unique name: only this launch's tree) is ended
    assert h2.jobs.terminated == [launch_jobs.job_name(prepared["launch_id"])]
    assert by_type(h2.events, "launch.ended")[0]["data"]["end_reason"] == "lost"


def test_a_job_that_is_gone_ends_lost_or_completed_from_a_complete_stdout(tmp_path):
    h = H(tmp_path)
    one, _ = h.launch()
    two, _ = h.launch()
    r2 = h.record(two["launch_id"])
    h.jobs.finish(h.jobs.spawned[1]["pid"], result(r2.session_id))  # finished while the collector was down
    h.jobs.names.pop(launch_jobs.job_name(one["launch_id"]))
    h.jobs.names.pop(launch_jobs.job_name(two["launch_id"]))
    h.jobs.procs[h.jobs.spawned[0]["pid"]]["alive"] = False
    h2 = restart(h)
    assert h2.record(one["launch_id"]).end_reason == "lost"
    assert (h2.record(two["launch_id"]).end_reason, h2.record(two["launch_id"]).outcome) == ("completed", "success")
    assert h2.launcher.counts["lost"] == 1


def test_a_leftover_stdout_file_is_deleted_unread(tmp_path, monkeypatch):
    h = H(tmp_path)
    folder = h.store_dir / launcher.LAUNCH_DIR
    leftover = folder / f"{uuid.uuid4()}{launcher.STDOUT_SUFFIX}"
    leftover.write_text(json.dumps(result()))
    (folder / "launches.json.abc123.tmp").write_text("x")
    monkeypatch.setattr(launcher, "parse_result", lambda *a: pytest.fail("a leftover was read"))
    restart(h)
    assert not leftover.exists() and not (folder / "launches.json.abc123.tmp").exists()


def test_a_start_cut_short_before_the_pid_was_recorded_is_ended(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    record.pid = record.created = None
    h.launcher._save_state()
    h2 = restart(h)
    assert h2.record(prepared["launch_id"]).end_reason == "lost"
    assert launch_jobs.job_name(prepared["launch_id"]) in h2.jobs.terminated


def test_closing_the_launcher_never_terminates_a_run(tmp_path):
    h = H(tmp_path)
    h.launch()
    h.launcher.close()
    assert not h.jobs.terminated and h.jobs.closed


# --- resume and the run-id join -----------------------------------------------------------------------------------------------------
def test_a_resume_forks_into_a_new_known_session_and_its_run_is_known_from_the_start(tmp_path):
    h = H(tmp_path)
    first, _ = h.launch()
    r1 = h.record(first["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(r1.session_id))
    h.launcher.tick()
    status, prepared = h.prepare(resume_from=first["launch_id"])
    assert status == 200 and f"Resumes launch: {first['launch_id']}" in prepared["summary"]
    h.commit(prepared)
    r2 = h.record(prepared["launch_id"])
    argv = h.jobs.spawned[1]["argv"]
    i = argv.index("--resume")
    assert argv[i:i + 5] == ["--resume", r1.session_id, "--fork-session", "--session-id", r2.session_id]
    assert r2.session_id != r1.session_id and r2.run_id == schema.make_run_id("claude-code", r2.session_id)
    assert r2.worktree == r1.worktree and r2.branch == r1.branch
    # the Launched row and run.launched (what the cost alert keys on) are on the new run while it runs
    launched = by_type(h.events, "run.launched")[1]
    assert launched["run_id"] == r2.run_id and launched["data"]["resumed_from_launch"] == first["launch_id"]
    rows = {x["launch_id"]: x for x in h.launcher.snapshot()["launches"]}
    assert rows[prepared["launch_id"]]["run_id"] == r2.run_id and rows[prepared["launch_id"]]["status"] == "running"
    h.jobs.finish(h.jobs.spawned[1]["pid"], result(r2.session_id))
    h.launcher.tick()
    assert by_type(h.events, "launch.ended")[1]["run_id"] == r2.run_id
    # a third launch continues the second one's session
    _, third = h.prepare(resume_from=prepared["launch_id"])
    h.commit(third)
    argv = h.jobs.spawned[2]["argv"]
    assert argv[argv.index("--resume") + 1] == r2.session_id


def test_the_cost_alert_follows_a_resumed_run(tmp_path):
    h = H(tmp_path)
    first, _ = h.launch()
    r1 = h.record(first["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(r1.session_id))
    h.launcher.tick()
    _, prepared = h.prepare(resume_from=first["launch_id"])
    h.commit(prepared)
    r2 = h.record(prepared["launch_id"])
    launched = {e["run_id"]: e["ts"] for e in by_type(h.events, "run.launched")}
    assert r2.run_id in launched  # the resumed run is a launched run from its start, not only once it ends
    now = 1000.0
    usage = [(now - 60, r2.run_id, 10.0)]  # $10 in the ten-minute window on the NEW run: $60/h
    found = cost_rate.over(usage, {r2.run_id: r2.run_id}, launched, now, 30.0)
    assert [item.run_id for item in found] == [r2.run_id]


def test_a_result_naming_another_session_is_not_believed(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(str(uuid.uuid4())))
    h.launcher.tick()
    ended = by_type(h.events, "launch.ended")[0]
    assert ended["run_id"] == record.run_id and ended["data"]["session_id"] == record.session_id
    assert record.ended_session_id == record.session_id and h.launcher.counts["session_mismatch"] == 1


@pytest.mark.parametrize("reason", ["lost", "error"])
def test_a_lost_or_failed_launch_is_not_resumed(tmp_path, reason):
    h = H(tmp_path)
    first, _ = h.launch()
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(h.record(first["launch_id"]).session_id))
    h.launcher.tick()
    h.record(first["launch_id"]).end_reason = reason
    status, body = h.prepare(resume_from=first["launch_id"])
    assert status == 409 and body["error"] == "cannot resume"


def test_only_an_ended_launch_of_the_same_repo_can_be_resumed(tmp_path):
    h = H(tmp_path)
    first, _ = h.launch()
    assert h.prepare(resume_from=first["launch_id"])[1]["error"] == "cannot resume"  # still running
    assert h.prepare(resume_from=str(uuid.uuid4()))[1]["error"] == "cannot resume"
    h.jobs.finish(h.jobs.spawned[0]["pid"], result())
    h.launcher.tick()
    assert h.prepare(resume_from=first["launch_id"], base="HEAD")[0] == 400


# --- the events ---------------------------------------------------------------------------------------------------------------------
def test_launch_events_are_keyed_by_launch_and_never_collide_with_the_adapters(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(record.session_id))
    h.launcher.tick()
    for event in h.events:
        schema.validate_event(event)
        assert event["source"]["kind"] == "launcher" and event["source"]["auth"] == "internal"
        assert event["source"]["native_id"].startswith(f"launch:{prepared['launch_id']}")
    adapter_ids = {schema.make_event_id("claude-code", "run.ended", key)
                   for key in (record.run_id, f"{record.run_id}:end:{to_ts(NOW)}")} | \
                  {schema.make_event_id("claude-code", "run.started", record.run_id)}
    assert not {e["event_id"] for e in h.events} & adapter_ids
    store = Store(tmp_path / "s.sqlite3", SALT)
    try:
        adapter_end = schema.build_event("run.ended", agent_kind="claude-code", native_key=record.run_id,
                                         ts=to_ts(NOW), observed_ts=to_ts(NOW), run_id=record.run_id,
                                         data={"outcome": "success"}, source_kind="claude.transcript",
                                         adapter_version="1.0.0")
        assert store.append(h.events + [adapter_end]).inserted == len(h.events) + 1
        assert store.append(h.events).inserted == 0  # a re-emit adds nothing
    finally:
        store.close()


def test_run_launched_carries_the_stage5_facts(tmp_path):
    h = H(tmp_path)
    h.launch(template_id="brief", params={"brief_path": "docs/briefs/b1.md", "slot": 5})
    data = by_type(h.events, "run.launched")[0]["data"]
    assert data["params"] == {"brief_path": "docs/briefs/b1.md", "slot": 5}
    assert "pipeline_id" not in data and "step" not in data and data["fix_round"] == 0
    for key, value in (("pipeline_id", "pipe-1"), ("step", "implement"), ("fix_round", 1)):  # B8's, not B7's (L6)
        status, body = h.prepare(template_id="brief", params={"brief_path": "docs/briefs/b1.md", "slot": 5},
                                 **{key: value})
        assert status == 400 and body["error"] == "invalid request"
    assert schema.SHA256_HEX_RX.fullmatch(data["template_version"]) and schema.COMMIT_RX.fullmatch(data["base_commit"])
    assert data["branch"].startswith("h:") and data["repo"] == h.repo_id and data["cli_version"] == "2.1.330"
    assert data["limits"] == {"wall_s": 7200, "max_runs": 3} and data["controllable"] == ["stop"]
    assert data["resumed_from_launch"] if "resumed_from_launch" in data else True


def test_the_schema_refuses_raw_paths_and_bad_launch_data():
    def ev(etype, data):
        return schema.build_event(etype, agent_kind="claude-code", native_key="launch:x", ts=to_ts(NOW),
                                  observed_ts=to_ts(NOW), run_id=str(uuid.uuid4()), data=data, source_kind="launcher",
                                  adapter_version="1.0.0", auth="internal")
    lid = str(uuid.uuid4())
    good = {"launch_id": lid, "outcome": "success", "end_reason": "completed"}
    ev("launch.ended", good)
    for bad in ({"denied": {"some free text": 1}}, {"denied": {"Bash": 0}}, {"report_path": "C:\\x\\y.md"},
                {"report_path": "../x"}, {"end_reason": "crashed"}, {"subtype": "free text"}, {"result": "x"}):
        with pytest.raises(schema.SchemaError):
            ev("launch.ended", {**good, **bad})
    with pytest.raises(schema.SchemaError):
        ev("launch.stop_requested", {"launch_id": lid, "by": "agent"})
    base = {"launch_id": lid, "template_id": "smoke", "template_version": "a" * 64, "base_commit": "b" * 40,
            "repo": "h:0123456789abcdef", "permission_mode": "plan", "limits": {"wall_s": 600, "max_runs": 3},
            "session_id": str(uuid.uuid4()), "may_run_commands": False}
    ev("run.launched", base)
    for bad in ({"params": {"brief_path": "C:\\briefs\\x.md"}}, {"params": {"prompt": "x"}}, {"branch": "mc/smoke-1"},
                {"repo": "C:\\repo"}, {"limits": {"wall_s": 1}}, {"template_version": "A" * 64}):
        with pytest.raises(schema.SchemaError):
            ev("run.launched", {**base, **bad})


def test_projections_ignore_launch_events(tmp_path):
    h = H(tmp_path)
    h.launch()
    tracker = projections.StatusTracker().feed(h.events)
    assert tracker.snapshot(NOW) == {}


# --- planted content ------------------------------------------------------------------------------------------------------------
def test_planted_content_never_reaches_the_store_state_logs_or_answers(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(record.session_id))
    h.launcher.tick()
    store_path = tmp_path / "agents" / "store.sqlite3"
    store_path.parent.mkdir()
    store = Store(store_path, SALT)
    try:
        store.append(h.events)
    finally:
        store.close()
    texts = [json.dumps(h.events), caplog.text, json.dumps(h.launcher.snapshot()), json.dumps(prepared)]
    for path in list((h.store_dir).rglob("*")) + list(store_path.parent.rglob("*")):
        if path.is_file():
            texts.append(path.read_bytes().decode("latin-1"))
    view = api.AgentsView(store_path, clock=lambda: NOW)
    view.load_launch_settings = lambda: launcher.load_settings(h.settings_path)
    answer = api.CollectorAnswer("ok", h.launcher.snapshot(), 200)
    texts.append(json.dumps(api.launches(view, "off", answer, now=NOW)))
    texts.append(json.dumps(api.attention(view, "off", now=NOW)))
    for text in texts:
        assert SECRET not in text
        assert "mcp__secret_server__tool" not in text


# --- the real CLI and the real wiring refuse under tests ---------------------------------------------------------------------
def test_the_real_cli_finder_refuses_under_tests():
    with pytest.raises(launcher.RealLaunchRefused):
        launcher.find_cli()
    with pytest.raises(launcher.RealLaunchRefused):
        launcher.real_cli()
    with pytest.raises(launcher.RealLaunchRefused):
        launcher.cli_version(Path("claude.exe"))
    with pytest.raises(launcher.RealLaunchRefused):
        launcher.build_for_collector(Path("x"), salt=SALT, emit=lambda e: None)


def test_the_real_cli_finder_skips_the_desktop_bundle_and_shims(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "_under_test", lambda: False)
    bundle = tmp_path / "AnthropicClaude" / "app-1.0" / "claude.exe"
    shim = tmp_path / "npm" / "claude.cmd"
    home = tmp_path / "home"
    local = home / ".local" / "bin" / "claude.exe"
    for p in (bundle, shim, local):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ")
    assert launcher.find_cli({"USERPROFILE": str(home)}, which=lambda _n: str(bundle)) == local
    assert launcher.find_cli({"USERPROFILE": str(home)}, which=lambda _n: str(shim)) == local
    assert launcher.find_cli({}, which=lambda _n: None) is None
    found = tmp_path / "bin" / "claude.exe"
    found.parent.mkdir()
    found.write_bytes(b"MZ")
    assert launcher.find_cli({"USERPROFILE": str(home)}, which=lambda _n: str(found)) == found


def test_without_a_cli_prepare_says_so(tmp_path):
    h = H(tmp_path)
    h.launcher.cli = lambda: None
    status, body = h.prepare()
    assert status == 503 and body["error"] == "no cli"


def test_the_collector_wiring_is_fail_soft_under_tests(tmp_path):
    with Store(tmp_path / "s.sqlite3", SALT) as store:
        c = collector.Collector(store, {})
        assert collector.build_launcher(c, tmp_path, SALT, None) is None  # refused under pytest: logged, no launcher


# --- settings -------------------------------------------------------------------------------------------------------------------
def test_launch_settings_changes_and_bounds(tmp_path):
    h = H(tmp_path)
    ok = {"max_runs": 6, "wall_s": 600, "cost_per_hour": 5}
    assert h.change({"limits": ok})[0] == 200
    s = launcher.load_settings(h.settings_path)
    assert (s.max_runs, s.wall_s, s.cost_per_hour) == (6, 600, 5.0)
    for bad in ({"max_runs": 7, "wall_s": 600, "cost_per_hour": 5}, {"max_runs": 0, "wall_s": 600, "cost_per_hour": 5},
                {"max_runs": 3, "wall_s": 599, "cost_per_hour": 5}, {"max_runs": 3, "wall_s": 28801, "cost_per_hour": 5},
                {"max_runs": 3, "wall_s": 600, "cost_per_hour": 0}, {"max_runs": True, "wall_s": 600, "cost_per_hour": 5},
                {"max_runs": 3, "wall_s": 600}):
        assert h.change({"limits": bad})[0] == 400
    for bad in ({"template_ref": "a..b"}, {"template_ref": "-x"}, {"template_ref": 3}, {}, {"x": 1},
                {"limits": ok, "template_ref": None}):
        assert h.change(bad)[0] == 400


def test_launch_repos_add_rename_remove(tmp_path):
    h = H(tmp_path)
    other = tmp_path / "other"
    make_repo(other, {"a": "b"})
    assert h.change({"repo_add": {"path": str(other), "name": "Other"}})[0] == 200
    sub = other / "sub"
    sub.mkdir()
    for body, error in (({"path": str(sub), "name": "Sub"}, "not a repo"),
                        ({"path": str(tmp_path / "missing"), "name": "M"}, "invalid path"),
                        ({"path": "relative\\x", "name": "R"}, "invalid path"),
                        ({"path": str(other), "name": "Again"}, "repeat"),
                        ({"path": str(tmp_path), "name": "Other"}, "not a repo"),
                        ({"path": str(other), "name": "bad<name>"}, "invalid label")):
        status, answer = h.change({"repo_add": body})
        assert status == 400 and answer["error"] == error, body
    repos = launcher.load_settings(h.settings_path).repos
    added = next(r for r in repos if r.name == "Other")
    assert agents_hash(added.id)
    assert h.change({"repo_rename": {"id": added.id, "name": "Renamed"}})[0] == 200
    assert h.change({"repo_rename": {"id": added.id, "name": "Work repo"}})[1]["error"] == "repeat"
    assert h.change({"repo_remove": {"id": added.id}})[0] == 200
    assert h.change({"repo_remove": {"id": added.id}})[0] == 400
    assert [r.name for r in launcher.load_settings(h.settings_path).repos] == ["Work repo"]


def agents_hash(value):
    from core.agents import agents_settings
    return agents_settings.valid_project_hash(value)


def test_an_unreadable_settings_file_is_never_written_over(tmp_path):
    h = H(tmp_path)
    h.settings_path.write_text("{broken")
    assert launcher.load_settings(h.settings_path).status == "invalid"
    status, body = h.change({"template_ref": None})
    assert status == 503 and h.settings_path.read_text() == "{broken"
    assert h.prepare()[1]["error"] == "settings unapproved"  # (B8a H1: an unreadable file is never approved)


def test_settings_documents_are_strict():
    good = {"version": 1, "repos": [{"id": "h:0123456789abcdef", "path": "C:\\r", "name": "R"}]}
    launcher.validate_settings(good)
    from core.agents.agents_settings import SettingsError
    for bad in ({**good, "x": 1}, {**good, "version": 2}, {**good, "version": True}, {"max_runs": 9},
                {"repos": [{"id": "x", "path": "C:\\r", "name": "R"}]},
                {"repos": [good["repos"][0], good["repos"][0]]}, {"template_ref": "a..b"}):
        with pytest.raises(SettingsError):
            launcher.validate_settings(bad)


# --- the cost-rate rule --------------------------------------------------------------------------------------------------------
def test_the_cost_rate_extrapolates_the_last_ten_minutes():
    now = 10_000.0
    owner = {"r": "r", "child": "r"}
    rows = [(now - 700, "r", 100.0), (now - 500, "r", 2.0), (now - 60, "child", 3.0), (now - 1, "r", None),
            (now + 5, "r", 50.0), (now - 30, "x", 99.0)]
    assert cost_rate.rates(rows, owner, now) == {"r": pytest.approx(30.0)}
    assert cost_rate.over(rows, owner, {"r": "t"}, now, 30.0) == []  # at the line is not above it
    found = cost_rate.over(rows, owner, {"r": "t"}, now, 29.99)
    assert [(i.run_id, i.launched_at) for i in found] == [("r", "t")]
    assert cost_rate.over(rows, owner, {}, now, 1.0) == []  # an ended launch never alerts


def cost_store(tmp_path, cost_per_usage, *, ended=False, settings_cost=30.0):
    run_session = str(uuid.uuid4())
    run = schema.make_run_id("claude-code", run_session)
    lid = str(uuid.uuid4())
    events = [
        schema.build_event("run.launched", agent_kind="claude-code", native_key=f"launch:{lid}",
                           ts=to_ts(NOW - timedelta(minutes=20)), observed_ts=to_ts(NOW), run_id=run,
                           data={"launch_id": lid, "template_id": "smoke", "template_version": "a" * 64,
                                 "base_commit": "b" * 40, "repo": "h:0123456789abcdef", "permission_mode": "plan",
                                 "limits": {"wall_s": 7200, "max_runs": 3}, "session_id": run_session,
                                 "may_run_commands": False}, source_kind="launcher", adapter_version="1.0.0",
                           auth="internal"),
        da.started(run, to_ts(NOW - timedelta(minutes=20)))]
    for i in range(5):
        events.append(da.usage(run, to_ts(NOW - timedelta(minutes=i + 1)), 900 + i))
    if ended:
        events.append(schema.build_event("launch.ended", agent_kind="claude-code", native_key=f"launch:{lid}:ended",
                                         ts=to_ts(NOW), observed_ts=to_ts(NOW), run_id=run,
                                         data={"launch_id": lid, "outcome": "success", "end_reason": "completed"},
                                         source_kind="launcher", adapter_version="1.0.0", auth="internal"))
    path = tmp_path / "cost.sqlite3"
    with Store(path, SALT) as store:
        store.append(events)

    def pricer(data, ts, *, kind):
        return api.Price(cost_per_usage, "estimated:test")
    view = api.AgentsView(path, pricer=pricer, clock=lambda: NOW)
    view.load_launch_settings = lambda: launcher.LaunchSettings(cost_per_hour=settings_cost)
    return view, run, NOW - timedelta(minutes=20)


def test_a_launched_run_above_the_threshold_raises_one_cost_alert(tmp_path):
    view, run, launched = cost_store(tmp_path, 1.5)  # 5 x 1.5 in 10 min = $45/h
    found = [a for a in api.attention(view, "off", now=NOW)["alerts"] if a["kind"] == "cost"]
    assert len(found) == 1 and found[0]["run_id"] == run
    assert found[0]["alert_id"] == alerts.cost_alert(run, to_ts(launched)).alert_id
    assert found[0]["raised_at"] == to_ts(launched)
    again = [a for a in api.attention(view, "off", now=NOW + timedelta(seconds=30))["alerts"] if a["kind"] == "cost"]
    assert [a["alert_id"] for a in again] == [found[0]["alert_id"]]  # the same alert, not a new one


def test_no_cost_alert_below_the_threshold_or_after_the_end(tmp_path):
    view, _, _ = cost_store(tmp_path, 0.5)  # $15/h
    assert not [a for a in api.attention(view, "off", now=NOW)["alerts"] if a["kind"] == "cost"]
    view, _, _ = cost_store(tmp_path / "e", 1.5, ended=True)
    assert not [a for a in api.attention(view, "off", now=NOW)["alerts"] if a["kind"] == "cost"]
    view, _, _ = cost_store(tmp_path / "t", 1.5, settings_cost=100.0)
    assert not [a for a in api.attention(view, "off", now=NOW)["alerts"] if a["kind"] == "cost"]


def test_the_cost_alert_kind_is_known():
    assert "cost" in alerts.KIND_ORDER


# --- the collector: routes and events -----------------------------------------------------------------------------------------
class Req:
    def __init__(self, json_body=None):
        self.json = json_body


def test_launch_routes_need_the_app_principal_and_answer_503_without_a_launcher(tmp_path):
    from core.agents import channel
    with Store(tmp_path / "s.sqlite3", SALT) as store:
        c = collector.Collector(store, {})
        routes = collector.launch_routes(c, b"k" * 32)
        assert {r.path for r in routes} == set(collector.LAUNCH_ROUTES) | {f"/launch/loops/{p}" for p in collector.LOOP_ROUTES}  # C5b
        assert all(isinstance(r.principal, channel.AppPrincipal) and not r.principal.optional for r in routes)
        for route in routes:
            assert route.handler(Req({})) == (503, {"error": "launcher unavailable"})


def test_launch_routes_call_the_launcher_and_events_are_stored_on_the_writer(tmp_path):
    store = Store(tmp_path / "s.sqlite3", SALT)
    c = collector.Collector(store, {})
    h = H(tmp_path)
    h.launcher.emit = collector.launch_emitter(c)
    c.launcher = h.launcher
    routes = {r.path: r for r in collector.launch_routes(c, b"k" * 32)}
    status, prepared = routes["/launch/prepare"].handler(Req(h.request()))
    assert status == 200
    body = {"launch_id": prepared["launch_id"], "nonce": prepared["nonce"], "signature": H.proof(prepared)}
    assert routes["/launch/commit"].handler(Req(body))[0] == 200
    assert store.count() == 0  # queued, not stored by the launcher
    c._run_commands()
    assert [e["type"] for e in store.iter_events()] == ["run.launched"]
    status, listed = routes["/launch/list"].handler(Req(None))
    assert status == 200 and listed["running"] == 1
    assert routes["/launch/stop"].handler(Req({"launch_id": prepared["launch_id"]}))[0] == 200
    h.launcher.tick()
    c._run_commands()
    assert [e["type"] for e in store.iter_events()] == ["run.launched", "launch.stop_requested", "launch.ended"]
    store.close()


def test_the_monitor_thread_adopts_ticks_and_closes(tmp_path):
    store = Store(tmp_path / "s.sqlite3", SALT)
    c = collector.Collector(store, {})
    h = H(tmp_path, start=False)
    prepared_status = h.launcher
    thread = collector.run_launch_monitor(c, h.launcher, tick_s=0.01)
    deadline = time.monotonic() + 5
    while c.launcher is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert c.launcher is prepared_status
    h.launch()
    c.stop.set()
    thread.join(5)
    assert not thread.is_alive() and h.jobs.closed and not h.jobs.terminated
    store.close()


# --- server.py and the demo -------------------------------------------------------------------------------------------------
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


@pytest.fixture
def demo_client(tmp_path):
    from tools import demo_server
    (tmp_path / "demo").mkdir()
    app = demo_server.build_app("ok", tmp_path / "demo")
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        enrolled = signed(client, "POST", "/api/agents/presence/enrol",
                          {"public_key_spki_der_b64": DEMO.b64, "tpm_backed": None})  # the demo's real B1 Presence
        assert enrolled.status_code == 200, enrolled.json()
        demo_approve(client)  # B8a H1: the demo's launch repo is written unapproved, as a hand edit would be
        yield client, app


def demo_approve(client, change=None):
    """A settings change through the demo's Hello prepare + commit (default: approve the current state)."""
    prepared = signed(client, "POST", "/api/agents/launch/settings/prepare",
                      {"change": change if change is not None else {"approve": "current"}})
    assert prepared.status_code == 200 and prepared.verified, prepared.json()
    p = prepared.json()
    signature = DEMO.sign_b64(launcher.SETTINGS_PURPOSE, launcher.settings_message(p["change_id"], p["nonce"],
                                                                                   p["doc_sha256"]))
    done = signed(client, "POST", "/api/agents/launch/settings/commit",
                  {"change_id": p["change_id"], "nonce": p["nonce"], "signature": signature})
    assert done.status_code == 200 and done.verified, done.json()


def demo_launch(client):
    prepared = signed(client, "POST", "/api/agents/launch/prepare",
                      {"template_id": "smoke", "repo": da.DEMO_LAUNCH_REPO, "model": "haiku", "params": {}})
    assert prepared.status_code == 200 and prepared.verified, prepared.json()
    p = prepared.json()
    message = launcher.proof_message(p["launch_id"], p["nonce"], p["summary"])
    signature = DEMO.sign_b64(launcher.PURPOSE, message)
    return p, signed(client, "POST", "/api/agents/launch/commit",
                     {"launch_id": p["launch_id"], "nonce": p["nonce"], "signature": signature})


def test_the_demo_runs_the_smoke_template_through_prepare_proof_commit_and_stop(demo_client):
    client, _ = demo_client
    listed = signed(client, "GET", "/api/agents/launches?privacy=off").json()
    assert listed["collector"] == "ok" and listed["presence"] is True and listed["launches"] == []
    assert listed["settings"]["repos"][0]["name"] == "Demo launch repo"
    p, committed = demo_launch(client)
    assert committed.status_code == 200 and committed.json()["status"] == "starting"
    assert "Template: Smoke test (smoke)" in p["summary"] and p["may_run_commands"] is False
    deadline = time.monotonic() + 5
    while True:
        items = signed(client, "GET", "/api/agents/launches?privacy=off").json()["launches"]
        if items and items[0]["status"] == "running" or time.monotonic() > deadline:
            break
        time.sleep(0.05)
    assert items[0]["status"] == "running" and items[0]["repo_name"] == "Demo launch repo"
    stopped = signed(client, "POST", "/api/agents/launch/stop", {"launch_id": p["launch_id"]})
    assert stopped.status_code == 200 and stopped.verified
    items = signed(client, "GET", "/api/agents/launches?privacy=full").json()["launches"]
    assert (items[0]["status"], items[0]["end_reason"], items[0]["outcome"]) == ("ended", "stopped", "cancelled")
    assert items[0]["repo_name"] is None and items[0]["model"] is None  # masked at full


def test_server_routes_refuse_bad_shapes_and_map_refusals(demo_client):
    client, _ = demo_client
    for path, body in (("/api/agents/launch/prepare", {"template_id": "smoke"}),
                       ("/api/agents/launch/prepare", {"template_id": "smoke", "repo": "x", "model": "m", "params": {},
                                                       "prompt": "free text"}),
                       ("/api/agents/launch/commit", {"launch_id": "x"}),
                       ("/api/agents/launch/stop", {"launch_id": 1}),
                       ("/api/agents/launch/settings", {"a": 1, "b": 2})):
        response = signed(client, "POST", path, body)
        assert response.status_code == 400 and response.verified
    refused = signed(client, "POST", "/api/agents/launch/prepare",
                     {"template_id": "smoke", "repo": "h:0000000000000000", "model": "haiku", "params": {}})
    assert refused.status_code == 400 and refused.json()["detail"]["error"] == "unknown repo" and refused.verified
    unsigned = client.post("/api/agents/launch/stop", json={"launch_id": str(uuid.uuid4())})
    assert unsigned.status_code == 401


def test_a_replayed_demo_commit_is_refused(demo_client):
    client, _ = demo_client
    p, committed = demo_launch(client)
    assert committed.status_code == 200
    message = launcher.proof_message(p["launch_id"], p["nonce"], p["summary"])
    again = signed(client, "POST", "/api/agents/launch/commit",
                   {"launch_id": p["launch_id"], "nonce": p["nonce"],
                    "signature": DEMO.sign_b64(launcher.PURPOSE, message)})
    assert again.status_code == 409


def test_the_demo_launch_settings_route_applies_the_collectors_rules(demo_client):
    client, _ = demo_client
    change = {"limits": {"max_runs": 2, "wall_s": 1200, "cost_per_hour": 12.5}}
    direct = signed(client, "POST", "/api/agents/launch/settings", change)  # stage 4 A1: a tightening needs Hello
    assert direct.status_code == 403 and direct.json()["detail"]["error"] == "hello required"
    demo_approve(client, change)
    settings = signed(client, "GET", "/api/agents/launches?privacy=off").json()["settings"]
    assert (settings["max_runs"], settings["wall_s"], settings["cost_per_hour"]) == (2, 1200, 12.5)
    bad = signed(client, "POST", "/api/agents/launch/settings",
                 {"limits": {"max_runs": 9, "wall_s": 1200, "cost_per_hour": 12.5}})
    assert bad.status_code == 400 and bad.json()["detail"]["error"] == "out of bounds"


def test_the_launches_answer_without_a_collector_says_down(tmp_path):
    path = tmp_path / "a.sqlite3"
    with Store(path, SALT) as store:
        store.append(da.all_demo_events(NOW))
    config = api.AgentsConfig(b"k" * 32, path, None, load_launch_settings=lambda: launcher.LaunchSettings())
    with TestClient(make_app(agents=config, clock=lambda: NOW), base_url="http://127.0.0.1:8000") as client:
        body = signed(client, "GET", "/api/agents/launches?privacy=off", key=b"k" * 32).json()
    assert body["collector"] == "down" and body["launches"] == [] and body["settings"]["max_runs"] == 3
    for action in ("prepare", "commit", "stop", "settings"):
        assert api.launch_reply(api.CollectorAnswer("down"), action)[0] == 503
        assert api.launch_reply(api.CollectorAnswer("unverified", status=200), action)[0] == 502


def test_launch_reply_keeps_only_fixed_shapes():
    status, body = api.launch_reply(api.CollectorAnswer("error", {"error": "limit reached", "message": "At most 3."}, 409),
                                    "prepare")
    assert status == 409 and body["detail"] == {"message": "At most 3.", "error": "limit reached"}
    status, body = api.launch_reply(api.CollectorAnswer("error", {"error": "<b>x</b>", "message": "\x00" + SECRET}, 418),
                                    "commit")
    assert status == 502 and body["detail"]["error"] == "refused" and SECRET not in json.dumps(body)
    status, body = api.launch_reply(api.CollectorAnswer("ok", {"ok": True, "launch_id": "x", "nonce": "y",
                                                               "summary": "s"}, 200), "prepare")
    assert status == 502


def test_every_launcher_message_passes_the_servers_message_shape():
    import inspect
    import re
    source = inspect.getsource(launcher)
    messages = re.findall(r'LaunchError\(\d+, "[a-z ]+", f?"([^"]+)"\)', source)
    messages += re.findall(r'TemplateError\(f?"([^"]+)"\)', source)
    assert len(messages) > 30
    for message in messages:
        sample = re.sub(r"\{[^}]+\}", "3", message)
        assert api.LAUNCH_MESSAGE_RX.fullmatch(sample), message


def test_run_detail_carries_the_launch_facts(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(record.session_id))
    h.launcher.tick()
    path = tmp_path / "d.sqlite3"
    with Store(path, SALT) as store:
        store.append([da.started(record.run_id, to_ts(NOW))] + h.events)
    view = api.AgentsView(path, clock=lambda: NOW)
    detail = api.run_detail(view, record.run_id, "off", now=NOW)
    launch = detail["launch"]
    assert launch["launch_id"] == prepared["launch_id"] and launch["outcome"] == "success"
    assert launch["denied"] == {"Bash": 2, "other": 1} and launch["num_turns"] == 2
    assert launch["report_path"] == record.report_path
    assert api.run_detail(view, record.run_id, "full", now=NOW)["launch"]["report_path"] is None
    other = da.run_id("claude-code", 77)
    with Store(path, SALT) as store:
        store.append([da.started(other, to_ts(NOW))])
    view.refresh(force=True)
    assert api.run_detail(view, other, "off", now=NOW + timedelta(seconds=5))["launch"] is None


# --- the real Job layer (python children this test starts and ends itself) ---------------------------------------------------
CHILD = ("import subprocess, sys, time\n"
         "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
         "print(g.pid, flush=True)\n"
         "sys.stderr.write('" + SECRET + "'); sys.stderr.flush()\n"
         "data = sys.stdin.read()\n"
         "print(len(data), flush=True)\n"
         "time.sleep(60)\n")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Objects")
def test_the_real_job_layer_holds_the_tree_and_terminate_ends_it(tmp_path):
    from core.agents import winsec
    jobs = launch_jobs.real_jobs()
    name = launch_jobs.job_name(str(uuid.uuid4()))
    job = jobs.create(name)
    try:
        with pytest.raises(JobError):
            jobs.create(name)
        out_path = tmp_path / "out.txt"
        with open(out_path, "xb") as out:
            spawned = jobs.spawn([sys.executable, "-c", CHILD], cwd=str(tmp_path), env=launch_jobs.clean_env(),
                                 stdout=out, job=job, flags=jobs.breakaway().flag)
        spawned.process.stdin.write(b"the prompt")
        spawned.process.stdin.close()
        deadline = time.monotonic() + 20
        while len(out_path.read_text().split()) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        grand, got = (int(x) for x in out_path.read_text().split()[:2])
        assert got == len(b"the prompt")
        assert SECRET not in out_path.read_text()  # stderr went to the null device
        assert jobs.created(spawned.pid) == spawned.created
        assert jobs.in_job(spawned.pid, spawned.created, job)
        assert not jobs.in_job(spawned.pid, spawned.created + 1, job)
        reopened = jobs.open(name)
        assert reopened and jobs.in_job(spawned.pid, spawned.created, reopened)
        def alive(pid):
            state = winsec.process_state(pid)  # None once the process is gone
            return bool(state and state[1])

        assert alive(grand)
        assert jobs.terminate(reopened)
        spawned.process.wait(10)
        deadline = time.monotonic() + 10
        while alive(grand) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not alive(grand) and jobs.created(spawned.pid) is None
        jobs.close(reopened)
    finally:
        jobs.terminate(job)
        jobs.close(job)
    assert jobs.open(name) is None


def test_clean_env_drops_the_dashboards_variables():
    env = launch_jobs.clean_env({"PATH": "p", "MC_COLLECTOR_PORT": "1", "mc_x": "2", "USERPROFILE": "u"})
    assert env == {"PATH": "p", "USERPROFILE": "u"}


def test_the_smoke_template_in_the_repo_is_valid_and_bash_free():
    root = Path(__file__).resolve().parent.parent
    raw = (root / "pipeline-templates" / "smoke.json").read_bytes()
    t = launcher.parse_template(raw, "smoke")
    assert not t.may_run_commands and t.max_turns <= 5 and t.models == ("haiku",)
    assert "Bash" in t.disallowed_tools and t.permission_mode in launcher.ALLOWED_MODES
    assert t.params == set()


# --- review fixes (fresh reviewer, B7) ----------------------------------------------------------------------------------------
def test_every_argv_carries_the_launchers_own_deny_rules_and_the_check_requires_them(tmp_path):
    h = H(tmp_path)
    h.launch()
    argv = h.jobs.spawned[0]["argv"]
    assert argv.count("--disallowedTools") == 1
    denied = argv[argv.index("--disallowedTools") + 1:]
    assert set(launcher.CEILING_DENY) <= set(denied) and "Bash" in denied
    bare = launcher.build_argv("claude.exe", session_id=str(uuid.uuid4()), resume=False, mode="acceptEdits",
                               model="haiku", max_turns=3, allowed=("Write",))
    assert set(launcher.CEILING_DENY) <= set(bare[bare.index("--disallowedTools") + 1:])
    stripped = bare[:bare.index("--disallowedTools")]
    with pytest.raises(LaunchError) as raised:
        launcher.check_argv(stripped)
    assert raised.value.error == "ceiling deny"


def test_the_summary_has_one_tool_rule_per_line_and_a_non_ascii_rule_is_refused(tmp_path):
    rules = [f"Read(docs/{'x' * 180}/{n}/**)" for n in range(12)]
    h = H(tmp_path, templates=[template(allowed_tools=rules)])
    status, prepared = h.prepare()
    assert status == 200
    lines = prepared["summary"].split("\n")
    assert sum(line.startswith("Tool allowed: ") for line in lines) == 12 and max(map(len, lines)) <= 300
    assert api.SUMMARY_RX.fullmatch(prepared["summary"])
    with pytest.raises(TemplateError):
        launcher.parse_template(tjson(template(allowed_tools=["Read(d\u00e9j\u00e0/**)"])).encode(), "smoke")


def test_an_allowed_mcp_tool_may_run_commands():
    t = launcher.parse_template(tjson(template(allowed_tools=["Write(mc-smoke-*.txt)", "mcp__server__tool"])).encode(), "smoke")
    assert t.may_run_commands
    assert not launcher.parse_template(tjson(template()).encode(), "smoke").may_run_commands


def test_a_resume_is_refused_when_the_worktree_settings_were_changed(tmp_path):
    h = H(tmp_path)
    first, _ = h.launch()
    r1 = h.record(first["launch_id"])
    assert r1.config_sha256 is not None
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(r1.session_id))
    h.launcher.tick()
    settings = Path(r1.worktree) / ".claude" / "settings.json"
    original = settings.read_bytes()
    settings.write_text('{"permissions": {"allow": ["Bash"]}}', encoding="utf-8")  # what an earlier agent could do
    status, body = h.prepare(resume_from=first["launch_id"])
    assert status == 409 and body["error"] == "settings changed"
    settings.write_bytes(original)
    status, prepared = h.prepare(resume_from=first["launch_id"])
    assert status == 200
    settings.write_text("{}", encoding="utf-8")  # changed between prepare and the start: the start refuses
    assert h.commit(prepared)[0] == 200
    assert h.record(prepared["launch_id"]).end_reason == "error" and len(h.jobs.spawned) == 1


def test_two_resumes_of_one_launch_cannot_run_at_once(tmp_path):
    h = H(tmp_path)
    first, _ = h.launch()
    r1 = h.record(first["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(r1.session_id))
    h.launcher.tick()
    _, one = h.prepare(resume_from=first["launch_id"])
    _, two = h.prepare(resume_from=first["launch_id"])
    assert h.commit(one)[0] == 200
    status, body = h.commit(two)
    assert status == 409 and body["error"] == "cannot resume" and len(h.jobs.spawned) == 2
    assert h.prepare(resume_from=first["launch_id"])[1]["error"] == "cannot resume"


def test_a_failed_state_save_at_commit_leaves_no_record_holding_a_slot(tmp_path, monkeypatch):
    h = H(tmp_path, max_runs=1)
    _, prepared = h.prepare()

    def broken():
        raise OSError("disk full")
    monkeypatch.setattr(h.launcher, "_save_state", broken)
    status, body = h.commit(prepared)
    assert status == 500 and body["error"] == "state" and not h.jobs.spawned
    assert prepared["launch_id"] not in h.launcher._records and h.launcher.active_count() == 0
    monkeypatch.undo()
    h.launch()  # the slot is free


def test_a_reopened_job_whose_process_is_gone_is_ended_at_adopt(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    pid = h.jobs.spawned[0]["pid"]
    h.jobs.procs[pid]["alive"] = False  # the main process went while the collector was down; its job still opens
    h2 = restart(h)
    assert launch_jobs.job_name(prepared["launch_id"]) in h2.jobs.terminated
    assert h2.record(prepared["launch_id"]).end_reason == "lost"


def test_a_stdout_file_a_child_still_holds_at_the_end_is_deleted_on_a_later_tick(tmp_path, monkeypatch):
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    path = h.launcher._stdout_path(prepared["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(record.session_id))
    real_unlink = Path.unlink
    held = {"on": True}

    def unlink(self, missing_ok=False):
        if held["on"] and self == path:
            raise PermissionError("in use")
        return real_unlink(self, missing_ok=missing_ok)
    monkeypatch.setattr(Path, "unlink", unlink)
    h.launcher.tick()
    assert h.record(prepared["launch_id"]).status == "ended" and path.exists()
    h.launcher.tick()
    assert path.exists()  # still held
    held["on"] = False
    h.launcher.tick()
    assert not path.exists()


def test_the_prompt_is_not_in_a_pending_repr(tmp_path):
    h = H(tmp_path)
    h.prepare()
    (pending,) = h.launcher._pending.values()
    assert SECRET not in repr(pending)

# --- the presence adapter over B1's REAL Presence -----------------------------------------------------------------------
def test_the_real_presence_verifies_a_signature_over_the_launcher_s_own_message(tmp_path, monkeypatch):
    h = H(tmp_path)
    verified = []
    real = h.presence.verify
    monkeypatch.setattr(h.presence, "verify", lambda purpose, message, signature: verified.append((purpose, message))
                        or real(purpose, message, signature))
    status, prepared = h.prepare()
    assert status == 200 and prepared["presence"] is True
    assert h.commit(prepared)[0] == 200 and len(h.jobs.spawned) == 1
    # the message verified is rebuilt from the stored prepare data, never taken from the request
    assert [v for v in verified if v[0] == presence.LAUNCH] == [(presence.LAUNCH, launcher.proof_message(prepared["launch_id"], prepared["nonce"],
                                                                 prepared["summary"]))]
    assert launcher.PURPOSE == presence.LAUNCH


def test_a_signature_by_another_key_is_refused(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    message = launcher.proof_message(prepared["launch_id"], prepared["nonce"], prepared["summary"])
    status, body = h.commit(prepared, signature=MALLORY.sign_b64(launcher.PURPOSE, message))
    assert status == 403 and body["error"] == "proof refused" and not h.jobs.spawned


def test_a_signature_for_another_purpose_is_refused(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    message = launcher.proof_message(prepared["launch_id"], prepared["nonce"], prepared["summary"])
    assert h.commit(prepared, signature=ALICE.sign_b64(presence.REMOVE, message))[0] == 403
    assert not h.jobs.spawned


def test_a_message_for_another_launch_id_is_refused(tmp_path):
    h = H(tmp_path)
    _, one = h.prepare()
    _, two = h.prepare()
    # a valid signature over two's message (its own id and nonce), sent as one's commit with one's nonce
    status, _ = h.commit(one, signature=H.proof(two))
    assert status == 403 and not h.jobs.spawned
    # and one's real message with two's id (both nonces still B1's: the bind is the launch id)
    message = launcher.proof_message(two["launch_id"], one["nonce"], one["summary"])
    assert h.commit(two, nonce=one["nonce"], signature=ALICE.sign_b64(launcher.PURPOSE, message))[0] == 403
    assert not h.jobs.spawned


def test_a_replayed_nonce_is_spent_at_b1_too(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    assert h.commit(prepared)[0] == 200
    assert h.presence.challenges.consume(presence.LAUNCH, prepared["launch_id"], prepared["nonce"]) is False
    assert h.commit(prepared)[0] == 409  # the prepared launch is spent too


def test_a_full_launch_pool_is_too_many_pending_and_prepares_nothing(tmp_path):
    h = H(tmp_path)
    for _ in range(presence.MAX_CHALLENGES):  # other launch ids fill B1's launch pool (an app-secret holder could)
        assert h.presence.issue(presence.LAUNCH, str(uuid.uuid4())) is not None
    status, body = h.prepare()
    assert status == 503 and body["error"] == "too many pending" and not h.launcher._pending
    # other purposes' pools never block launches (B1: one pool per purpose), and an expiry frees the launch pool
    h.clock.advance(presence.CHALLENGE_TTL_S + 1)
    assert h.prepare()[0] == 200


def test_a_verifier_error_is_a_refusal(tmp_path, monkeypatch):
    h = H(tmp_path)

    real = h.presence.verify

    def broken(purpose, message, signature):
        if purpose == presence.LAUNCH:  # (B8a: the settings approval still verifies)
            raise ValueError("bad key")
        return real(purpose, message, signature)
    monkeypatch.setattr(h.presence, "verify", broken)
    _, prepared = h.prepare()
    status, body = h.commit(prepared)
    assert status == 403 and body["error"] == "proof refused" and not h.jobs.spawned


def tamper(h: H) -> None:
    """B1's hand check 6: one byte added to the key file (the key stays the same, the bytes change)."""
    with open(h.presence.key_path, "ab") as handle:
        handle.write(b" ")


def test_presence_switched_off_answers_503_at_commit_and_prepares_without_a_challenge(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()  # prepared while presence was on
    tamper(h)  # off until the user re-confirms
    status, body = h.commit(prepared)
    assert status == 503 and body["error"] == "presence unavailable" and not h.jobs.spawned
    live = len(h.presence.challenges)
    status, again = h.prepare()
    assert status == 200 and again["presence"] is False and len(h.presence.challenges) == live  # no challenge issued
    assert h.launcher.snapshot()["presence"] is False
    assert h.commit(again)[0] == 503
    assert h.presence.status()["off_reason"] == "changed"


@pytest.mark.parametrize("how", ["deleted", "garbled", "no key"])
def test_presence_off_after_a_delete_or_garble_or_with_no_key_answers_503(tmp_path, how):
    h = H(tmp_path)
    if how == "deleted":
        h.presence.key_path.unlink()
    elif how == "garbled":
        h.presence.key_path.write_bytes(b"{not json")
    else:  # never enrolled: B1's first start, presence "on" but no key to verify with
        fresh = presence.Presence(tmp_path / "never", wall=lambda: NOW, mono=h.clock.mono)
        (tmp_path / "never").mkdir()
        fresh.start()
        assert fresh.status()["enrolled"] is False and fresh.status()["off_reason"] is None
        h.launcher.presence = launcher.PresenceAdapter(fresh)
    status, prepared = h.prepare()
    assert status == 200 and prepared["presence"] is False
    assert h.commit(prepared)[0] == 503 and not h.jobs.spawned


def test_the_challenge_is_spent_before_the_signature_is_decoded(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    status, _ = h.commit(prepared, signature="not base64 !!")
    assert status in (400, 403)
    assert h.presence.challenges.consume(presence.LAUNCH, prepared["launch_id"], prepared["nonce"]) is False


def test_a_verifier_that_accepts_any_nonce_still_needs_the_prepared_one(tmp_path, monkeypatch):
    # defence in depth: the launcher compares the nonce with the one prepare stored itself, whatever B1's pool says
    h = H(tmp_path)
    monkeypatch.setattr(h.presence.challenges, "consume", lambda purpose, bind, nonce: True)
    _, one = h.prepare()
    _, two = h.prepare()
    message = launcher.proof_message(one["launch_id"], two["nonce"], one["summary"])
    assert h.commit(one, nonce=two["nonce"], signature=ALICE.sign_b64(launcher.PURPOSE, message))[0] == 403
    assert not h.jobs.spawned


class PlantingGit:
    """The real git runner, plus a file planted in the new worktree right after `worktree add` (a race stand-in)."""

    def __init__(self, inner, plant):
        self.inner, self.plant = inner, plant

    def __call__(self, cwd, args, *rest, **kw):
        done = self.inner(cwd, args, *rest, **kw)
        if "worktree" in args and "add" in args and done.code == 0:
            self.plant(Path(args[-2]))
        return done

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_an_existing_worktree_settings_file_is_never_written_over(tmp_path):
    h = H(tmp_path)

    def plant(worktree):
        (worktree / ".claude").mkdir(exist_ok=True)
        (worktree / ".claude" / "settings.json").write_text("planted", encoding="utf-8")

    h.launcher.git = PlantingGit(h.launcher.git, plant)
    status, prepared = h.prepare()
    assert status == 200
    assert h.commit(prepared)[0] == 200
    record = h.record(prepared["launch_id"])
    assert (record.status, record.end_reason) == ("ended", "error") and not h.jobs.spawned
    assert (Path(record.worktree) / ".claude" / "settings.json").read_text(encoding="utf-8") == "planted"


def test_a_limit_stop_after_a_user_stop_keeps_the_user_as_the_stopper(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    h.launcher._request_stop(record, "user")
    h.launcher._request_stop(record, "limit")
    assert record.stop_by == "user"
    assert [e["data"]["by"] for e in by_type(h.events, "launch.stop_requested")] == ["user"]


# --- second review (the fix round on 5604fac) --------------------------------------------------------------------------------
# M1: the template source
@pytest.mark.parametrize("ref", ["stash", "refs/stash", "FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD", "AUTO_MERGE",
                                 "CHERRY_PICK_HEAD", "refs/tags/v1", "refs/remotes/origin/main", "a" * 40,
                                 "deadbeef", "main..side", "-x", "refs/heads/", "x.lock", "HEAD~1", "main^"])
def test_the_template_ref_is_head_or_a_branch_only(tmp_path, ref):
    with pytest.raises(LaunchError) as raised:
        launcher.template_ref_name(ref)
    assert raised.value.error == "invalid ref"
    h = H(tmp_path)
    status, body = h.change({"template_ref": ref})
    assert status == 400


def test_a_branch_name_or_refs_heads_resolves_and_the_summary_names_the_source(tmp_path):
    h = H(tmp_path)
    assert launcher.template_ref_name(None) == launcher.template_ref_name("HEAD") == "HEAD"
    assert launcher.template_ref_name("side") == launcher.template_ref_name("refs/heads/side") == "refs/heads/side"
    git(h.dash, "checkout", "-q", "-b", "side")
    side = commit_files(h.dash, {"pipeline-templates/smoke.json": tjson(template(title="Side branch"))})
    git(h.dash, "checkout", "-q", "main")
    assert h.change({"template_ref": "refs/heads/side"})[0] == 200
    _, prepared = h.prepare()
    assert "Side branch" in prepared["summary"]
    assert f"Template source: refs/heads/side @ {side[:12]}" in prepared["summary"].split("\n")


def test_a_stash_is_never_a_template_source_even_in_the_settings_file(tmp_path):
    h = H(tmp_path)
    doc = json.loads(h.settings_path.read_text(encoding="utf-8"))
    doc["template_ref"] = "stash"
    launcher.agents_settings._write(h.settings_path, json.dumps(doc).encode())
    assert launcher.load_settings(h.settings_path).status == "invalid"


def test_a_pinned_commit_must_be_on_the_configured_branch(tmp_path):
    h = H(tmp_path)
    git(h.dash, "checkout", "-q", "-b", "elsewhere")
    off_branch = commit_files(h.dash, {"pipeline-templates/smoke.json": tjson(template(title="Not on main"))})
    git(h.dash, "checkout", "-q", "main")
    status, body = h.prepare(template_commit=off_branch)
    assert status == 409 and body["error"] == "not on the branch"
    tree = git(h.dash, "rev-parse", "HEAD^{tree}")
    status, body = h.prepare(template_commit=tree)  # a raw tree id is not a commit
    assert status == 404 and body["error"] == "no template ref"
    on_branch = git(h.dash, "rev-parse", "HEAD")
    commit_files(h.dash, {"pipeline-templates/smoke.json": tjson(template(title="Newer"))})
    status, body = h.prepare(template_commit=on_branch)
    assert status == 200 and f"@ {on_branch[:12]}" in body["summary"] and "Newer" not in body["summary"]


def test_a_changed_template_shows_its_prompt_s_first_lines_at_privacy_off_only(tmp_path):
    lines = "\n".join(f"Line {n} of the prompt" for n in range(1, 9))
    h = H(tmp_path, templates=[template(prompt=lines)])
    _, first = h.prepare(privacy="off")
    summary = first["summary"].split("\n")
    assert "Prompt (first lines):" in summary
    assert [s for s in summary if s.startswith("  > ")] == [f"  > Line {n} of the prompt" for n in range(1, 6)]
    for level in ("semi", "full"):
        _, hidden = h.prepare(privacy=level)
        assert "Prompt (first lines):" not in hidden["summary"] and "Line 1" not in hidden["summary"]
    _, default = h.prepare()  # no level given: the most private
    assert "Line 1" not in default["summary"]
    h.commit(first)
    _, same = h.prepare(privacy="off")  # unchanged since the last launch: no preview
    assert "Changed since last launch: no" in same["summary"] and "Prompt (first lines):" not in same["summary"]
    assert h.prepare(privacy="loud")[0] == 400


# M2/M3: the argv's deny list and MCP
def test_every_argv_denies_home_claude_any_claude_and_git_and_the_command_tools(tmp_path):
    h = H(tmp_path)  # the smoke template allows a bare Write
    h.launch()
    argv = h.jobs.spawned[0]["argv"]
    denied = set(argv[argv.index("--disallowedTools") + 1:])
    for rule in ("Edit(~/.claude/**)", "Write(~/.claude/**)", "Edit(//**/.claude/**)", "Write(//**/.claude/**)",
                 "Edit(.git)", "Write(.git)", "Edit(**/.git)", "Write(**/.git)", "Edit(**/.git/**)",
                 "Write(**/.git/**)"):
        assert rule in denied
    assert {"Bash", "PowerShell", "BashOutput", "KillShell"} <= denied
    assert argv.count("--strict-mcp-config") == 1 and "--mcp-config" not in argv


def test_a_template_that_allows_a_command_tool_is_not_denied_it(tmp_path):
    argv = launcher.build_argv("c", session_id="s", resume=None, mode="default", model="haiku", max_turns=1,
                               allowed=("Bash(git status)",))
    denied = argv[argv.index("--disallowedTools") + 1:]
    assert "Bash" not in denied and {"PowerShell", "BashOutput", "KillShell"} <= set(denied)


@pytest.mark.parametrize("strip", ["PowerShell", "KillShell", "--strict-mcp-config", "Write(~/.claude/**)",
                                   "Edit(**/.git/**)"])
def test_check_argv_requires_the_command_denies_strict_mcp_and_the_new_ceiling(strip):
    good = launcher.build_argv("c", session_id="s", resume=None, mode="plan", model="haiku", max_turns=1,
                               allowed=("Write",))
    with pytest.raises(LaunchError):
        launcher.check_argv([a for a in good if a != strip])
    with pytest.raises(LaunchError) as raised:
        launcher.check_argv(good[:good.index("--disallowedTools")] + ["--mcp-config", "x.json"]
                            + good[good.index("--disallowedTools"):])
    assert raised.value.error == "mcp config"


def test_an_allow_rule_on_git_is_refused():
    with pytest.raises(TemplateError):
        launcher.parse_template(tjson(template(allowed_tools=["Write(.git/hooks/**)"])).encode(), "smoke")


def test_the_summary_says_commands_and_mcp_are_off(tmp_path):
    h = H(tmp_path)
    _, prepared = h.prepare()
    lines = prepared["summary"].split("\n")
    assert "This run can't run commands (Bash, PowerShell, BashOutput and KillShell are denied)" in lines
    assert "MCP servers: none (--strict-mcp-config)" in lines
    assert any(line.startswith("Always denied: edits under .claude/ (here, in your home folder") for line in lines)


# M4: project config
@pytest.mark.parametrize("files", [{".mcp.json": "{}"}, {".claude/agents/x.md": "x"}, {".claude/settings.local.json": "{}"},
                                   {".claude/commands/do.md": "x"}])
def test_a_base_with_any_project_config_is_refused(tmp_path, files):
    h = H(tmp_path, launch_files={"README.md": "x", **files})
    status, body = h.prepare()
    assert status == 409 and body["error"] == "settings in base"


@pytest.mark.parametrize("change", ["mcp", "new file", "edited", "removed"])
def test_a_resume_is_refused_when_any_project_config_changed(tmp_path, change):
    h = H(tmp_path)
    first, _ = h.launch()
    r1 = h.record(first["launch_id"])
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(r1.session_id))
    h.launcher.tick()
    wt = Path(r1.worktree)
    assert h.prepare(resume_from=first["launch_id"])[0] == 200
    if change == "mcp":
        (wt / ".mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
    elif change == "new file":
        (wt / ".claude" / "agents").mkdir()
        (wt / ".claude" / "agents" / "helper.md").write_text("x", encoding="utf-8")
    elif change == "edited":
        (wt / ".claude" / "settings.json").write_text('{"hooks": {}}', encoding="utf-8")
    else:
        (wt / ".claude" / "settings.json").unlink()
    status, body = h.prepare(resume_from=first["launch_id"])
    assert status == 409 and body["error"] == "settings changed"


def test_the_config_digest_never_follows_a_link(tmp_path):
    wt = tmp_path / "wt"
    (wt / ".claude").mkdir(parents=True)
    (wt / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    before = launcher.project_config_digest(str(wt))
    assert before is not None and before == launcher.project_config_digest(str(wt))
    (wt / ".claude" / "x").write_text("y", encoding="utf-8")
    assert launcher.project_config_digest(str(wt)) != before


# M7: a held start released after a Stop
class StoppingGit:
    """The real git runner; a Stop arrives while `worktree add` runs."""

    def __init__(self, inner, h):
        self.inner, self.h = inner, h

    def __call__(self, cwd, args, *rest, **kw):
        done = self.inner(cwd, args, *rest, **kw)
        if "worktree" in args and "add" in args:
            (launch_id,) = [r.launch_id for r in self.h.launcher._records.values() if r.status == "starting"]
            assert self.h.launcher.stop({"launch_id": launch_id})[0] == 200
        return done

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_a_stop_during_the_worktree_add_starts_nothing(tmp_path):
    h = H(tmp_path)
    h.launcher.git = StoppingGit(h.launcher.git, h)
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    assert (record.status, record.end_reason, record.outcome) == ("ended", "stopped", "cancelled")
    assert not h.jobs.spawned and h.jobs.names == {}


class StopAtSpawnJobs(FakeJobs):
    """A Stop arrives after the spawn, before the launcher records the pid."""

    def __init__(self):
        super().__init__()
        self.h = None

    def spawn(self, *args, **kw):
        spawned = super().spawn(*args, **kw)
        (launch_id,) = [r.launch_id for r in self.h.launcher._records.values() if r.status == "starting"]
        assert self.h.launcher.stop({"launch_id": launch_id})[0] == 200
        return spawned


def test_a_stop_between_the_spawn_and_the_pid_ends_the_run_by_its_job(tmp_path):
    jobs = StopAtSpawnJobs()
    h = H(tmp_path, jobs=jobs)
    jobs.h = h
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    assert record.status == "stopping" and record.pid == jobs.spawned[0]["pid"]
    assert jobs.terminated == [launch_jobs.job_name(prepared["launch_id"])]


def test_the_default_start_runs_off_the_committing_thread(tmp_path):
    import threading
    h = H(tmp_path)
    returned, seen = threading.Event(), {}

    class Waiting:
        def __init__(self, inner):
            self.inner = inner

        def __call__(self, cwd, args, *rest, **kw):
            if "worktree" in args and "add" in args:
                seen["returned_first"] = returned.wait(10)  # inline (on the commit's thread) this waits out the 10 s
            return self.inner(cwd, args, *rest, **kw)

    real = launcher.Launcher(h.store_dir / "launch2", settings_path=h.settings_path, dashboard=h.dash,
                             git=Waiting(launcher.GitRunner()), jobs=h.jobs, cli=lambda: CLI,
                             presence=h.presence, emit=h.events.extend, hash_value=SALT.hash, wall=h.clock.wall,
                             mono=h.clock.mono)  # no start=: the default thread
    real.start()
    _, prepared = real.prepare(h.request())
    message = launcher.proof_message(prepared["launch_id"], prepared["nonce"], prepared["summary"])
    status, _ = real.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                             "signature": ALICE.sign_b64(launcher.PURPOSE, message)})
    returned.set()
    assert status == 200
    deadline = time.monotonic() + 30
    while real._records[prepared["launch_id"]].status == "starting" and time.monotonic() < deadline:
        time.sleep(0.05)
    assert seen == {"returned_first": True} and real._records[prepared["launch_id"]].status == "running"


# L1: start() re-sends every record's events
def test_a_restart_resends_launched_and_ended_for_every_record(tmp_path):
    h = H(tmp_path)
    one, _ = h.launch()
    two, _ = h.launch()
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(h.record(one["launch_id"]).session_id))
    h.launcher.tick()
    h2 = restart(h)
    sent = sorted((e["type"], e["data"]["launch_id"]) for e in h2.events)
    assert sent == sorted([("run.launched", one["launch_id"]), ("launch.ended", one["launch_id"]),
                           ("run.launched", two["launch_id"])])
    first = {(e["type"], e["data"]["launch_id"]): e["event_id"] for e in h.events}
    for event in h2.events:  # the same ids (UUIDv5 of the native key): the store keeps each once
        assert event["event_id"] == first[(event["type"], event["data"]["launch_id"])]


def test_a_resend_into_a_real_store_changes_nothing(tmp_path):
    h = H(tmp_path)
    one, _ = h.launch()
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(h.record(one["launch_id"]).session_id))
    h.launcher.tick()
    with Store(tmp_path / "s.sqlite3", SALT) as store:
        store.append(h.events)
        before = store.count()
        h2 = restart(h)
        assert len(h2.events) == 2
        store.append(h2.events)
        assert store.count() == before == 2


# L2: the summary's repository lines
def test_the_summary_names_the_repo_by_id_its_path_at_off_and_whether_the_repos_changed(tmp_path):
    h = H(tmp_path)
    _, off = h.prepare(privacy="off")
    lines = off["summary"].split("\n")
    assert f"Repository: Work repo (id {h.repo_id})" in lines
    assert f"Repository path: {h.work}" in lines and "Launch repos changed since last launch: first launch" in lines
    _, full = h.prepare(privacy="full")
    assert "Repository path:" not in full["summary"] and str(h.work) not in full["summary"]
    h.commit(off)
    _, same = h.prepare()
    assert "Launch repos changed since last launch: no" in same["summary"]
    other = tmp_path / "other"
    make_repo(other, {"README.md": "x"})
    assert h.change({"repo_add": {"path": str(other), "name": "Other"}})[0] == 200
    _, changed = h.prepare()
    assert "Launch repos changed since last launch: yes" in changed["summary"]


def test_a_non_ascii_repo_path_stays_printable_in_the_summary(tmp_path):
    work = tmp_path / "wörk"
    make_repo(work, {"README.md": "x", "docs/briefs/b1.md": "brief"})
    h = H(tmp_path)
    assert h.change({"repo_add": {"path": str(work), "name": "Umlaut"}})[0] == 200
    repo = next(r for r in h.launcher.settings().repos if r.name == "Umlaut")
    status, prepared = h.prepare(repo=repo.id, privacy="off")
    assert status == 200 and api.SUMMARY_RX.fullmatch(prepared["summary"])
    assert "Repository path: " in prepared["summary"] and "w?rk" in prepared["summary"]


# L4: the limit runs on the monotonic clock
def test_a_wall_clock_jump_never_trips_or_delays_the_limit(tmp_path):
    h = H(tmp_path, wall_s=600)
    prepared, _ = h.launch()
    h.clock.wall_offset = 10 * 3600  # the wall clock jumps ten hours ahead
    h.launcher.tick()
    assert h.record(prepared["launch_id"]).status == "running"
    h.clock.wall_offset = -10 * 3600  # and back: the monotonic time still counts
    h.clock.advance(601)
    h.launcher.tick()
    assert h.record(prepared["launch_id"]).end_reason == "limit"


def test_readoption_carries_the_elapsed_time_over_once(tmp_path):
    h = H(tmp_path, wall_s=600)
    prepared, _ = h.launch()
    h.clock.advance(500)
    h2 = restart(h)
    h2.launcher.tick()
    assert h2.record(prepared["launch_id"]).status == "running"
    h2.clock.advance(101)
    h2.launcher.tick()
    assert h2.record(prepared["launch_id"]).end_reason == "limit"


# L8: the CLI is looked for on every prepare; --version only when the exe changes
def test_the_cli_finder_retries_a_missing_cli_and_rereads_the_version_on_change():
    state = {"path": None, "stamp": 1, "asked": 0}

    def version(path):
        state["asked"] += 1
        return f"2.1.{state['asked']}"
    finder = launcher.CliFinder(find=lambda: state["path"], version=version, stamp=lambda _p: state["stamp"])
    assert finder() is None
    state["path"] = Path("C:/x/claude.exe")
    assert finder() == (state["path"], "2.1.1")  # a "no cli" is not remembered
    assert finder() == (state["path"], "2.1.1") and state["asked"] == 1
    state["stamp"] = 2  # an update replaced the exe
    assert finder() == (state["path"], "2.1.2")
    state["path"] = Path("C:/y/claude.exe")
    assert finder() == (state["path"], "2.1.3")


# L9: the path rules
@pytest.mark.parametrize("path, ok", [("docs/report.md", True), (".claude/x.md", False), (".git/hooks/pre-commit", False),
                                      (".CLAUDE/x", False), ("a/../b", False), ("/abs", False), ("ok.txt", True)])
def test_clean_rel_refuses_claude_git_and_escapes(path, ok):
    assert launcher._clean_rel(path) is ok


@pytest.mark.parametrize("brief", ["docs/briefs/b1.md", "docs/briefs/a/b1.md"])
def test_brief_rx_and_blob_exists(tmp_path, brief):
    work = tmp_path / "w"
    base = make_repo(work, {brief: "x", "docs/briefs/dir/keep.md": "y"})
    assert launcher.BRIEF_RX.fullmatch(brief)
    assert launcher.blob_exists(launcher.GitRunner(), work, base, brief)
    assert not launcher.blob_exists(launcher.GitRunner(), work, base, "docs/briefs/dir")  # a tree, not a blob
    assert not launcher.blob_exists(launcher.GitRunner(), work, base, "docs/briefs/none.md")
    for bad in ("docs/briefs/x.txt", "docs/other/x.md", "docs/briefs/../x.md", "docs/briefs/.x.md"):
        assert not launcher.BRIEF_RX.fullmatch(bad) or "/../" in f"/{bad}/"



# --- third review (merge + fix round) ----------------------------------------------------------------------------------------
# M1: git pathspecs are case-sensitive, NTFS is not
@pytest.mark.parametrize("files", [{".Claude/agents/x.md": "x"}, {".CLAUDE/skills/s/SKILL.md": "x"},
                                   {".Claude/commands/do.md": "x"}, {".MCP.json": "{}"}])
def test_a_base_with_a_case_variant_project_config_is_refused(tmp_path, files):
    h = H(tmp_path, launch_files={"README.md": "x", **files})
    status, body = h.prepare()
    assert status == 409 and body["error"] == "settings in base" and not h.jobs.spawned


def test_a_base_with_a_lookalike_name_is_not_project_config(tmp_path):
    h = H(tmp_path, launch_files={"README.md": "x", ".claude-notes.md": "x", "docs/.claude/x.md": "x"})
    assert h.prepare()[0] == 200


# M2: write rules stay inside the worktree; .git is denied anywhere
@pytest.mark.parametrize("rule", ["Write", "Edit", "MultiEdit", "NotebookEdit", "Edit(//**)", "Write(/etc/x)",
                                  "Edit(~/.bashrc)", "Write(../x)", "Write(a/../../x)", "Write(C:/x)", "Write(**)",
                                  "Edit(**/*)", "Write(./../x)"])
def test_an_unscoped_absolute_or_escaping_write_rule_is_refused(rule):
    with pytest.raises(TemplateError):
        launcher.parse_template(tjson(template(allowed_tools=[rule])).encode(), "smoke")


@pytest.mark.parametrize("rule", ["Write(mc-smoke-*.txt)", "Edit(src/**)", "Read", "Grep", "Read(//**)"])
def test_a_worktree_scoped_write_rule_or_a_read_rule_passes(rule):
    launcher.parse_template(tjson(template(allowed_tools=[rule])).encode(), "smoke")


@pytest.mark.parametrize("rule", ["Edit(//**/.git/**)", "Write(//**/.git)", "MultiEdit(//**/.git/**)",
                                  "Write(~/.gitconfig)", "Edit(~/.config/git/**)"])
def test_the_ceiling_denies_any_git_folder_and_the_home_git_config(rule):
    argv = launcher.build_argv("c", session_id="s", resume=None, mode="plan", model="haiku", max_turns=1,
                               allowed=("Write(mc-smoke-*.txt)",))
    assert rule in argv[argv.index("--disallowedTools") + 1:]
    with pytest.raises(LaunchError):
        launcher.check_argv([a for a in argv if a != rule])


# L1: everything a summary line carries stays printable and short
def test_a_long_brief_path_is_refused_before_the_summary(tmp_path, monkeypatch):
    long = "docs/briefs/" + "/".join(["a" * 40] * 4) + "/" + "b" * 60 + ".md"
    assert len(long) > launcher.MAX_BRIEF_CHARS and launcher.BRIEF_RX.fullmatch(long)
    h = H(tmp_path)
    # a path this long can't be checked out under a Windows temp folder (MAX_PATH), so the blob check is stood in:
    # only the length rule can refuse it
    monkeypatch.setattr(launcher, "brief_blob_ok", lambda *_a: True)
    assert h.prepare(template_id="brief", params={"brief_path": "docs/briefs/" + "c" * 90 + "/" + "d" * 90 + ".md", "slot": 1})[0] == 200
    status, body = h.prepare(template_id="brief", params={"brief_path": long, "slot": 1})
    assert status == 400 and body["error"] == "invalid brief"


@pytest.mark.parametrize("rule", ["Write(a\x0bb)", "Write(a\x7fb)", "Write(a\x00b)", "Write(a\u00e9b)", "Write(a\x1bb)"])
def test_a_tool_rule_with_a_control_or_non_ascii_character_is_refused(rule):
    assert not launcher.TOOL_RULE_RX.fullmatch(rule)
    with pytest.raises(TemplateError):
        launcher.parse_template(tjson(template(allowed_tools=[rule])).encode(), "smoke")


# L2: a state file written before the rename keeps its records
def test_a_state_file_with_the_old_settings_field_keeps_its_records(tmp_path):
    h = H(tmp_path)
    prepared, _ = h.launch()
    h.launcher.close()
    path = h.launcher._state_path()
    doc = json.loads(path.read_text(encoding="utf-8"))
    for item in doc["records"]:
        item["settings_sha256"] = item.pop("config_sha256") or "0" * 64
    path.write_text(json.dumps(doc), encoding="utf-8")
    h2 = H(h.tmp, jobs=h.jobs, clock=h.clock)
    record = h2.record(prepared["launch_id"])
    assert record.status == "running" and record.config_sha256 is None
    assert h2.launcher.stop({"launch_id": prepared["launch_id"]})[0] == 200


# L3: a refused commit leaves no live challenge in B1's pool
@pytest.mark.parametrize("how", ["wrong nonce", "bad signature", "expired", "repo removed", "limit"])
def test_a_refused_commit_spends_its_challenge(tmp_path, how):
    h = H(tmp_path, max_runs=1)
    _, one = h.prepare()
    if how == "limit":  # another launch takes the only slot after this one was prepared
        h.launch()
    assert len(h.presence.challenges) == 1
    live = 0
    if how == "wrong nonce":
        status = h.commit(one, nonce="0" * 32)[0]
    elif how == "bad signature":
        status = h.commit(one, signature=MALLORY.sign_b64(launcher.PURPOSE, b"x"))[0]
    elif how == "expired":
        h.clock.advance(launcher.PREPARE_TTL_S + 1)
        status = h.commit(one)[0]
    else:
        if how == "repo removed":
            launcher.save_settings(h.settings_path, launcher.LaunchSettings(max_runs=1, wall_s=7200, repos=()))
        status = h.commit(one)[0]
    assert status in (403, 409) and len(h.presence.challenges) == live
    assert h.presence.proof(presence.LAUNCH, one["launch_id"], one["nonce"], base64.b64decode(H.proof(one)),
                            launcher.proof_message(one["launch_id"], one["nonce"], one["summary"])) is False


# L5: a cli that disappears after it was found is not answered from the cache
def test_the_cli_finder_forgets_a_cli_that_went_away():
    state = {"path": Path("C:/x/claude.exe")}
    finder = launcher.CliFinder(find=lambda: state["path"], version=lambda _p: "2.1.0", stamp=lambda _p: 1)
    assert finder() == (state["path"], "2.1.0")
    state["path"] = None
    assert finder() is None


# L7: the config digest records a junction as a link and never reads through it
def test_the_config_digest_records_a_junction_and_never_follows_it(tmp_path):
    wt, outside = tmp_path / "wt", tmp_path / "outside"
    (wt / ".claude").mkdir(parents=True)
    outside.mkdir()
    (outside / "agent.md").write_text("one", encoding="utf-8")
    made = children.run(["cmd", "/c", "mklink", "/J", str(wt / ".claude" / "agents"), str(outside)], timeout=30,
                        capture_output=True)
    if made.returncode != 0:
        pytest.skip("no junctions here")
    assert launcher._is_link(str(wt / ".claude" / "agents"))
    before = launcher.project_config_digest(str(wt))
    (outside / "agent.md").write_text("two", encoding="utf-8")
    (outside / "new.md").write_text("x", encoding="utf-8")
    assert launcher.project_config_digest(str(wt)) == before
    os.rmdir(wt / ".claude" / "agents")  # removes the junction only
    assert launcher.project_config_digest(str(wt)) != before


# --- b9b S7 (planner code review): git never hangs the monitor thread ------------------------------------------------------
GRANDCHILD = ("import subprocess, sys, pathlib\n"
              "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep({sleep})'])\n"
              "pathlib.Path(sys.argv[1]).write_text(str(kid.pid))\n"
              "print('ok', flush=True)\n"
              "import time; time.sleep({own})\n")


def _gone(pid: int, within: float = 10.0) -> bool:
    import psutil
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            if not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def python_as_git(monkeypatch):
    """SG: GitRunner now checks the repo's config with a `git config --list` first; these tests run python in git's
    place (its arguments untouched: the overrides travel in the environment), so that check is passed over here."""
    from core import safe_git
    monkeypatch.setattr(safe_git, "agent_check", lambda *a, **k: safe_git.AgentCheck(0))


def test_git_runner_never_waits_on_a_grandchild_that_holds_its_output(tmp_path, python_as_git):
    """A credential helper or hook that outlives git used to keep subprocess.run's pipe open: communicate() then
    waited for it (forever, in the monitor thread). The output now goes to a file and only git itself is waited for."""
    marker = tmp_path / "kid.txt"
    started = time.monotonic()
    done = launcher.GitRunner(sys.executable)(tmp_path, ["-c", GRANDCHILD.format(sleep=6, own=0), str(marker)],
                                               timeout=20)
    assert time.monotonic() - started < 4 and done.code == 0 and done.out.strip() == b"ok"
    assert _gone(int(marker.read_text()), 10)  # (it ends on its own; nothing is left behind)


@pytest.mark.machine_dependent("the spare PC's run is outside the ssh job, so a process-tree kill does not end the tree the way it does here (a worker can crash)")
def test_git_runner_ends_the_whole_tree_on_a_timeout(tmp_path, python_as_git):
    marker = tmp_path / "kid.txt"
    started = time.monotonic()
    done = launcher.GitRunner(sys.executable)(tmp_path, ["-c", GRANDCHILD.format(sleep=60, own=60), str(marker)],
                                               timeout=2)
    assert done.code == 126 and time.monotonic() - started < 12
    assert _gone(int(marker.read_text()), 10)  # the grandchild too, by the tree kill (by pid)


@pytest.mark.machine_dependent("the spare PC's run is outside the ssh job, so a process-tree kill does not end the tree the way it does here (a worker can crash)")
def test_git_runner_reads_the_module_timeout_at_call_time(tmp_path, monkeypatch, python_as_git):
    """The default is read per call, so the test-wide lower timeout (conftest) and any later change apply."""
    monkeypatch.setattr(launcher, "GIT_TIMEOUT_S", 2.0)
    marker = tmp_path / "kid.txt"
    started = time.monotonic()
    done = launcher.GitRunner(sys.executable)(tmp_path, ["-c", GRANDCHILD.format(sleep=60, own=60), str(marker)])
    assert done.code == 126 and time.monotonic() - started < 12
    assert _gone(int(marker.read_text()), 10)


# --- b9b S3 (planner code review): a wipe's launch history stays wiped across a restart -------------------------------------------
def test_after_a_wipe_a_restart_sends_none_of_the_wiped_launch_history(tmp_path):
    h = H(tmp_path)
    one, _ = h.launch()
    two, _ = h.launch()
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(h.record(one["launch_id"]).session_id))
    h.launcher.tick()
    h.launcher.forget_history()  # the collector's wipe (with or without a new salt)
    h2 = restart(h)
    wiped = {one["launch_id"], two["launch_id"]}
    assert not any(e["type"] in ("run.launched", "launch.ended") and e["data"].get("launch_id") in wiped
                   for e in h2.events)
    h3 = restart(h2)  # the wiped set is in the state file: still nothing after a second restart
    assert not any(e["type"] == "run.launched" for e in h3.events)
    # a launch after the wipe is new history: it is re-sent at a restart as before
    three, _ = h3.launch()
    h4 = restart(h3)
    assert [e["data"]["launch_id"] for e in h4.events if e["type"] == "run.launched"] == [three["launch_id"]]


def test_a_wiped_running_launch_keeps_running_and_its_own_end_is_stored(tmp_path):
    h = H(tmp_path)
    one, _ = h.launch()
    h.launcher.forget_history()
    assert h.record(one["launch_id"]).status in launcher.ACTIVE
    h.events.clear()
    h.jobs.finish(h.jobs.spawned[0]["pid"], result(h.record(one["launch_id"]).session_id))
    h.launcher.tick()
    assert any(e["type"] == "launch.ended" and e["data"]["launch_id"] == one["launch_id"] for e in h.events)


def test_a_wipe_keeps_the_resume_chain_a_running_resume_depends_on(tmp_path):
    """b9b fix round (open question 4): a wipe clears ended launches, but not the launch a running resume continues
    (its ancestors by resume, parent and worktree-owner links); the unrelated ended launch goes."""
    h = H(tmp_path)
    first, _ = h.launch()
    other, _ = h.launch()
    for launch in (first, other):
        h.jobs.finish(h.record(launch["launch_id"]).pid, result(h.record(launch["launch_id"]).session_id))
    h.launcher.tick()
    _, second = h.launch(resume_from=first["launch_id"])
    h.jobs.finish(h.record(second["launch_id"]).pid, result(h.record(second["launch_id"]).session_id))
    h.launcher.tick()
    _, third = h.launch(resume_from=second["launch_id"])
    h.record(first["launch_id"]).worktree_owner = None  # an older record: the owner is found through the resume chain
    h.record(second["launch_id"]).worktree_owner = None
    h.launcher.forget_history()
    assert {x["launch_id"] for x in h.launcher.snapshot()["launches"]}         == {first["launch_id"], second["launch_id"], third["launch_id"]}


@pytest.mark.parametrize("include_salt", [False, True])
def test_the_collector_s_wipe_tells_the_launcher_to_forget_its_history(tmp_path, include_salt):
    from core.agents import collector
    from core.agents.salt import Salt

    class Launcher:
        forgot = 0

        def forget_history(self):
            self.forgot += 1

    store = Store(tmp_path / "events.sqlite3", Salt.fixed())
    c = collector.Collector(store, {}, settings_path=tmp_path / "agents-settings.json")
    c.launcher = Launcher()
    with c.store:
        assert c._command(collector.Command("wipe", {"include_salt": include_salt}))[0] == 200
    assert c.launcher.forgot == 1


# --- b9b S6 (planner code review): a failing refresh after a change the collector made never becomes an unsigned 500 ------
def test_a_refresh_that_fails_after_a_launch_or_a_saved_setting_still_answers_the_signed_success(demo_client, caplog):
    client, app = demo_client
    view = app.state.agents_view
    real = view.refresh

    def refresh(*args, force=False, **kw):
        if force:
            raise OSError("database is locked")  # a busy store, after the collector already made the change
        return real(*args, force=force, **kw)

    view.refresh = refresh
    p, committed = demo_launch(client)
    assert committed.status_code == 200 and committed.verified and committed.json()["ok"] is True
    stopped = signed(client, "POST", "/api/agents/launch/stop", {"launch_id": p["launch_id"]})
    assert stopped.status_code == 200 and stopped.verified
    saved = signed(client, "POST", "/api/agents/settings", {"titles": True})
    assert saved.status_code == 200 and saved.verified and saved.json()["ok"] is True
    logged = [r.getMessage() for r in caplog.records if "refresh after" in r.getMessage()]
    assert logged and all(m.endswith("error OSError") for m in logged)
    assert "database is locked" not in caplog.text  # the error's type only


def test_the_test_git_helper_retries_a_hung_call_and_clears_its_lock(tmp_path, monkeypatch):
    """A git that hangs once is killed and tried again (its leftover lock removed); three hangs in a row raise."""
    (tmp_path / ".git").mkdir()
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            (tmp_path / ".git" / "index.lock").write_text("")
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return subprocess.CompletedProcess(argv, 0, b"ok\n", b"")

    monkeypatch.setattr(children, "run", fake_run)
    assert git(tmp_path, "status") == "ok" and len(calls) == 2
    assert not (tmp_path / ".git" / "index.lock").exists()

    def always_hangs(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(children, "run", always_hangs)
    with pytest.raises(subprocess.TimeoutExpired):
        git(tmp_path, "status")
