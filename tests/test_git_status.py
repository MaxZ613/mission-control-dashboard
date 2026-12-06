"""core/git_status.py and the git source (widget improvements W2, brief wi-c).

The parser runs on recorded `git status --porcelain=v2 --branch -z` outputs (git 2.56); the end-to-end tests use real
temp repos through core/safe_git.py. gh is never started: a fake runner stands in for it (the default runner is checked
with a fake Popen). The agents counts use a fake view and a fake board.
"""

import json
import logging
import subprocess
import threading
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from helpers import make_app, wait_until
from test_safe_git import Plant, fwd, plain_git

from core import git_status, safe_git
from core.agents import api as agents_api
from core.agents import launcher
from core.projects_list import Project, ProjectsResult

pytestmark = pytest.mark.timeout(180)  # real git processes: process starts on this PC sometimes stall

HASH_A, HASH_B, HASH_C = "h:aaaaaaaaaaaa0001", "h:bbbbbbbbbbbb0002", "h:cccccccccccc0003"
REPO_1, REPO_2 = "h:1111111111110001", "h:2222222222220002"
RUN_ID = "11111111-2222-4333-8444-555555555555"
OID = "1e3ff115277b32f7da0f" "a1f940abf5b37e2b611e"
ENTRY = b" N... 100644 100644 100644 " + b"d" * 40 + b" " + b"d" * 40 + b" "


@pytest.fixture(autouse=True)
def roomy_git_timeouts(monkeypatch):
    monkeypatch.setattr(safe_git, "GIT_TIMEOUT_S", 10.0)
    monkeypatch.setattr(git_status, "GIT_TIMEOUT_S", 10.0)  # 5 s in production; a loaded PC can stall a start


def status(*records: bytes) -> bytes:
    return b"\0".join(records) + b"\0"


def one(xy: bytes, path: bytes = b"file.txt") -> bytes:
    return b"1 " + xy + ENTRY + path


def pr(number=1, title="A change", draft=False, head="topic"):
    return {"number": number, "title": title, "isDraft": draft, "headRefName": head}


class Runner:
    """A fake gh: answers `result` (bytes) or raises it, and records each call."""

    def __init__(self, result=b"[]"):
        self.result = result
        self.calls = []

    def __call__(self, args, cwd, env, timeout):
        self.calls.append((list(args), cwd, dict(env), timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


@pytest.fixture
def plant(tmp_path):
    if git_status.shutil.which("git") is None:
        pytest.skip("git is not installed")
    return Plant(tmp_path)


def github(plant_, url="https://github.com/example/repo.git"):
    plain_git(plant_.repo, "remote", "add", "origin", url)


def monitor_for(*projects, runner=None, agents=None, mono=None):
    result = ProjectsResult(tuple(projects), None if projects else "no launch repos")
    return git_status.GitMonitor(lambda: result, agents or (lambda ids: {i: (None, git_status.AGENTS_OFF) for i in ids}),
                                 runner=runner or Runner(), **({"mono": mono} if mono else {}))


# --- the porcelain parser, on recorded outputs ----------------------------------------------------------------------------
def test_a_clean_tree_with_an_upstream():
    raw = status(b"# branch.oid " + OID.encode(), b"# branch.head main", b"# branch.upstream origin/main", b"# branch.ab +0 -0")
    assert git_status.parse_status(raw) == {"branch": "main", "detached": False, "ahead": 0, "behind": 0, "staged": 0,
                                            "changed": 0, "untracked": 0, "conflicted": 0}


def test_a_dirty_tree_counts_staged_changed_and_untracked_and_skips_a_rename_s_original_path():
    raw = status(b"# branch.oid " + OID.encode(), b"# branch.head main",
                 one(b"M."), one(b"A."), one(b".M"), one(b"MM"),  # staged, staged, changed, both
                 b"2 R." + ENTRY + b"R100 new.txt", b"? looks-untracked.txt",  # a rename: its original path is its own field
                 b"? a.txt", b"? b.txt", b"! ignored.txt")
    got = git_status.parse_status(raw)
    assert (got["staged"], got["changed"], got["untracked"], got["conflicted"]) == (4, 2, 2, 0)


def test_a_detached_head_has_no_branch():
    got = git_status.parse_status(status(b"# branch.oid " + OID.encode(), b"# branch.head (detached)"))
    assert got["detached"] is True and got["branch"] is None and got["ahead"] is None


def test_ahead_and_behind_are_read_in_that_order():
    got = git_status.parse_status(status(b"# branch.head topic", b"# branch.upstream origin/topic", b"# branch.ab +3 -2"))
    assert (got["ahead"], got["behind"]) == (3, 2)


def test_an_unmerged_entry_counts_as_conflicted_only():
    raw = status(b"# branch.head main", b"u UU N... 100644 100644 100644 100644 " + b"a" * 122 + b" both.txt", one(b".M"))
    got = git_status.parse_status(raw)
    assert (got["conflicted"], got["staged"], got["changed"]) == (1, 0, 1)


def test_no_upstream_or_a_gone_one_has_no_ahead_or_behind():
    for raw in (status(b"# branch.head main"), status(b"# branch.head main", b"# branch.upstream origin/gone"),
                status(b"# branch.head main", b"# branch.ab garbage")):
        got = git_status.parse_status(raw)
        assert got["ahead"] is None and got["behind"] is None


def test_an_initial_commit_and_an_odd_branch_name():
    got = git_status.parse_status(status(b"# branch.oid (initial)", b"# branch.head main", one(b"A.")))
    assert got["branch"] == "main" and got["staged"] == 1
    long = ("x" * 300).encode()
    assert git_status.parse_status(status(b"# branch.head " + long))["branch"] == "x" * git_status.MAX_BRANCH
    assert git_status.parse_status(status(b"# branch.head a\x1b[31mb\xe2\x80\xaec"))["branch"] == "a[31mbc"


def test_a_path_with_a_newline_or_a_space_is_one_record():
    # -z: records are NUL-separated, so a newline inside a file name cannot start a fake record (review R8)
    raw = status(b"# branch.head main", one(b".M", b"odd\n1 M. fake line.txt"), b"? new\n? line.txt")
    got = git_status.parse_status(raw)
    assert (got["staged"], got["changed"], got["untracked"]) == (0, 1, 1)


@pytest.mark.parametrize("url, github_", [
    ("https://github.com/o/r.git", True), ("git@github.com:o/r.git", True), ("ssh://git@github.com/o/r", True),
    ("git@github.com-work:o/r.git", True), ("ssh://git" "@ssh.github.com:443/o/r.git", True),
    ("https://GitHub.com/o/r", True), ("https://gitlab.example/notgithub.com.git", False),
    ("https://github.company.example/o/r", False), ("https://example.com/github.com", False),
])
def test_github_remotes_are_recognised_in_their_usual_forms(url, github_):
    # review R3: ssh host aliases and ssh over 443 count; GitHub Enterprise hosts are not github.com (gh needs a login there)
    assert bool(git_status.GITHUB_REMOTE.search(url)) is github_


def test_worktrees_are_counted_from_the_porcelain_list():
    raw = (b"worktree C:/x/main\0HEAD " + b"a" * 40 + b"\0branch refs/heads/main\0\0"
           b"worktree C:/x/wt\0HEAD " + b"b" * 40 + b"\0detached\0\0")
    assert git_status.parse_worktrees(raw) == 2 and git_status.parse_worktrees(b"") == 0


# --- git end to end, through safe_git -------------------------------------------------------------------------------------
def test_a_real_repo_end_to_end(plant):
    (plant.repo / "staged.txt").write_text("s\n", encoding="utf-8")
    plain_git(plant.repo, "add", "staged.txt")
    plant.dirty()
    (plant.repo / "new.txt").write_text("n\n", encoding="utf-8")
    plain_git(plant.repo, "worktree", "add", "-q", "-b", "other", fwd(plant.root / "wt"))
    info, error = git_status.git_info(str(plant.repo))
    assert error is None
    assert info == {"branch": "main", "detached": False, "ahead": None, "behind": None, "staged": 1, "changed": 1,
                    "untracked": 1, "conflicted": 0, "worktrees": 2}


def test_git_missing_a_timeout_and_not_a_repo(plant, monkeypatch, tmp_path):
    folder = tmp_path / "plain"
    folder.mkdir()
    assert git_status.git_info(str(folder)) == (None, "not a repo")
    calls = []
    monkeypatch.setattr(git_status.safe_git, "run", lambda repo, args, timeout=None: calls.append(timeout)
                        or safe_git.GitAnswer(False, reason=safe_git.REASON_TIMEOUT))  # a fake runner that times out
    assert git_status.git_info(str(plant.repo)) == (None, "timeout") and calls == [10.0]  # the timeout is passed
    monkeypatch.undo()
    monkeypatch.setattr(git_status, "GIT_TIMEOUT_S", 0.001)  # read at call time
    monkeypatch.setattr(safe_git, "GIT_TIMEOUT_S", 10.0)
    assert git_status.git_info(str(plant.repo)) == (None, "timeout")
    monkeypatch.setattr(git_status, "GIT_TIMEOUT_S", 10.0)
    monkeypatch.setattr(safe_git.shutil, "which", lambda name, path=None: None)
    assert git_status.git_info(str(plant.repo)) == (None, "git missing")


def test_every_safe_git_reason_maps_to_one_fixed_error():
    assert {git_status.error_of(reason) for reason in safe_git.REASONS} <= set(git_status.ERRORS)
    assert git_status.error_of(safe_git.REASON_FAILED) == "failed" and git_status.error_of("anything") == "failed"
    assert git_status.error_of(safe_git.REASON_UNSAFE_REPO) == "unsafe repo"


# --- gh -----------------------------------------------------------------------------------------------------------------------
def test_gh_missing_is_a_reason_not_an_error(plant):
    github(plant)
    cache = git_status.PrCache(Runner(git_status.GhMissing()))
    assert cache.get("p", str(plant.repo)) == (None, "gh missing")


def test_no_github_remote_never_starts_gh(plant):
    runner = Runner(json.dumps([pr()]).encode())
    assert git_status.PrCache(runner).get("p", str(plant.repo)) == (None, "no github remote")  # no remote at all
    plain_git(plant.repo, "remote", "add", "origin", "https://gitlab.example/notgithub.com.git")
    assert git_status.PrCache(runner).get("p", str(plant.repo)) == (None, "no github remote")
    assert runner.calls == []
    plain_git(plant.repo, "remote", "add", "mirror", "git@github.com:example/repo.git")  # any github remote counts
    assert git_status.PrCache(runner).get("p", str(plant.repo))[1] is None and len(runner.calls) == 1


@pytest.mark.parametrize("failure", [RuntimeError("SECRETSTDERR C:/x"), TimeoutError(), OSError("boom")],
                         ids=["non-zero exit", "timeout", "os error"])
def test_a_gh_failure_is_gh_failed_and_the_log_names_only_its_type(plant, failure, caplog):
    github(plant)
    with caplog.at_level(logging.DEBUG):
        assert git_status.PrCache(Runner(failure)).get("p", str(plant.repo)) == (None, "gh failed")
    assert "SECRETSTDERR" not in caplog.text and str(plant.root) not in caplog.text


def test_good_gh_output_is_validated_and_served_without_the_head_branch(plant):
    github(plant)
    runner = Runner(json.dumps([pr(7, "Fix it", False, "SECRET-HEAD"), pr(9, "Draft idea", True)]).encode())
    prs, reason = git_status.PrCache(runner).get("p", str(plant.repo))
    assert reason is None and prs == [{"number": 7, "title": "Fix it", "draft": False},
                                      {"number": 9, "title": "Draft idea", "draft": True}]
    args, cwd, env, timeout = runner.calls[0]
    assert args == ["pr", "list", "--state", "open", "--json", "number,title,isDraft,headRefName", "--limit", "20"]
    assert cwd == str(plant.repo) and timeout == git_status.GH_TIMEOUT_S


@pytest.mark.parametrize("raw", [
    b"not json", b'{"number": 1}', b"[1]", json.dumps([{**pr(), "number": True}]).encode(),
    json.dumps([{**pr(), "number": 0}]).encode(), json.dumps([{**pr(), "title": None}]).encode(),
    json.dumps([{**pr(), "isDraft": "no"}]).encode(), json.dumps([{k: v for k, v in pr().items() if k != "headRefName"}]).encode(),
    b"\xff\xfe",
], ids=["not json", "an object", "not objects", "bool number", "zero", "no title", "draft not bool", "no head", "bytes"])
def test_bad_gh_output_is_gh_failed(raw, plant):
    github(plant)
    assert git_status.PrCache(Runner(raw)).get("p", str(plant.repo)) == (None, "gh failed")


def test_a_long_title_is_cut_control_characters_dropped_and_the_list_capped():
    raw = json.dumps([pr(1, "T" * 500), pr(2, "a\u202eb\nc\x00d")] + [pr(n) for n in range(3, 40)]).encode()
    prs = git_status.parse_prs(raw)
    assert len(prs) == 20 and prs[0]["title"] == "T" * 120 and prs[1]["title"] == "abcd"


def test_gh_gets_the_hardened_environment_and_never_a_token(plant, monkeypatch):
    github(plant)
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GIT_DIR"):
        monkeypatch.setenv(name, "SECRET-VALUE")
    monkeypatch.setenv("APPDATA", "C:\\AppDataForGh")
    runner = Runner()
    git_status.PrCache(runner).get("p", str(plant.repo))
    env = runner.calls[0][2]
    assert "SECRET-VALUE" not in env.values() and not [k for k in env if "TOKEN" in k.upper()]
    hardened = safe_git.hardened_env()
    assert {k: env[k] for k in hardened} == hardened  # the same overrides as git -c, as GIT_CONFIG_COUNT/KEY/VALUE
    assert env["APPDATA"] == "C:\\AppDataForGh" and env["GH_PROMPT_DISABLED"] == "1"


class FakeProc:
    def __init__(self, code=0, hang=False, out=b"[]"):
        self.code, self.hang, self.out, self.pid = code, hang, out, 4242

    def wait(self, timeout=None):
        if self.hang:
            raise subprocess.TimeoutExpired("gh", timeout)
        return self.code


def test_the_default_runner_starts_gh_safely(monkeypatch, tmp_path):
    seen, killed = [], []

    def popen(argv, **kwargs):
        seen.append((argv, kwargs))
        kwargs["stdout"].write(proc.out)
        return proc

    monkeypatch.setattr(git_status.subprocess, "Popen", popen)
    monkeypatch.setattr(git_status.safe_git.launcher, "_kill_tree", lambda p: killed.append(p.pid))
    monkeypatch.setattr(git_status.shutil, "which", lambda name, path=None: "gh.exe" if name == "gh" else None)
    proc = FakeProc(out=b'[{"number": 1}]')
    assert git_status.run_gh(["pr", "list"], str(tmp_path), {"PATH": "x"}, 10.0) == b'[{"number": 1}]'
    argv, kwargs = seen[0]
    assert argv[0].endswith("gh.exe") and argv[0] != "gh.exe" and argv[1:] == ["pr", "list"]  # absolute path, a list
    assert kwargs["shell"] is False and kwargs["stdin"] is subprocess.DEVNULL and kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["env"] == {"PATH": "x"} and kwargs["cwd"] == str(tmp_path)
    proc = FakeProc(code=1)
    with pytest.raises(RuntimeError):
        git_status.run_gh([], str(tmp_path), {}, 10.0)
    proc = FakeProc(hang=True)
    with pytest.raises(TimeoutError):
        git_status.run_gh([], str(tmp_path), {}, 10.0)
    assert killed == [4242]  # the tree, by its pid
    monkeypatch.setattr(git_status.subprocess, "Popen", lambda argv, **kw: (_ for _ in ()).throw(FileNotFoundError()))
    with pytest.raises(git_status.GhMissing):
        git_status.run_gh([], str(tmp_path), {}, 10.0)
    monkeypatch.setattr(git_status.shutil, "which", lambda name, path=None: None)
    with pytest.raises(git_status.GhMissing):
        git_status.run_gh([], str(tmp_path), {}, 10.0)


def test_the_pr_list_is_asked_at_most_every_five_minutes(plant):
    github(plant)
    clock = [1000.0]
    runner = Runner(json.dumps([pr()]).encode())
    monitor = monitor_for(Project(REPO_1, "One", str(plant.repo)), runner=runner, mono=lambda: clock[0])
    monitor.fetch()
    clock[0] += 299.0
    assert monitor.fetch()["projects"][0]["prs"] == [{"number": 1, "title": "A change", "draft": False}]
    assert len(runner.calls) == 1
    clock[0] += 1.0
    monitor.fetch()
    assert len(runner.calls) == 2 and git_status.PR_TTL_S == 300.0
    runner.result = git_status.GhMissing()  # a failure is kept too
    clock[0] += 300.0
    monitor.fetch()
    clock[0] += 10.0
    assert monitor.fetch()["projects"][0]["prs_reason"] == "gh missing" and len(runner.calls) == 3
    monitor.prs.keep_only([])  # a project no longer listed is forgotten
    monitor.fetch()
    assert len(runner.calls) == 4


# --- agents -----------------------------------------------------------------------------------------------------------------
def node(pill, project, stale=False, children=()):
    return {"run_id": RUN_ID, "pill": pill, "project_hash": project, "stale": stale, "title": "SECRET-TITLE",
            "children": list(children)}


def fake_view(monkeypatch, board, launches):
    monkeypatch.setattr(agents_api, "live", lambda view, level: board if level == "off" else {})
    state = SimpleNamespace(launches={f"l{i}": {"data": data} for i, data in enumerate(launches)})
    return SimpleNamespace(_lock=threading.Lock(), state=lambda: state)


def test_agents_are_counted_per_repo_by_the_board_s_own_state(monkeypatch):
    board = {"groups": [
        {"root_run_id": RUN_ID, "runs": [node("working", HASH_A, children=[node("waiting", HASH_A), node("idle", HASH_A)])]},
        {"root_run_id": RUN_ID, "runs": [node("working", HASH_A)]},  # a desktop session in the same folder counts
        {"root_run_id": RUN_ID, "runs": [node("idle", HASH_A, stale=True, children=[node("working", HASH_C)])]},
        {"root_run_id": RUN_ID, "runs": [node("working", HASH_B), node("working", None), node("odd", HASH_A)]},
    ]}
    launches = [{"repo": REPO_1, "project": HASH_A}, {"repo": REPO_1, "project": HASH_C},  # a moved folder: two hashes
                {"repo": REPO_2, "project": "not a hash"}, "junk", {"repo": "h:9999999999990009", "project": HASH_B}]
    view = fake_view(monkeypatch, board, launches)
    got = git_status.agents_by_repo(view, [REPO_1, REPO_2])
    assert got == {REPO_1: ({"running": 3, "waiting": 1, "idle": 1}, None), REPO_2: (None, "none seen yet")}


def test_agents_off_and_an_unreadable_board(monkeypatch, caplog):
    assert git_status.agents_by_repo(None, [REPO_1]) == {REPO_1: (None, "agents off")}

    def broken(view, level):
        raise RuntimeError(f"store at C:/SECRET {HASH_A}")

    monkeypatch.setattr(agents_api, "live", broken)
    with caplog.at_level(logging.DEBUG):
        got = git_status.agents_by_repo(SimpleNamespace(), [REPO_1])
    assert got == {REPO_1: (None, "unavailable")} and "SECRET" not in caplog.text and HASH_A not in caplog.text
    raising = monitor_for(Project(REPO_1, "One", "C:/none"), agents=lambda ids: 1 / 0)
    monkeypatch.setattr(git_status, "git_info", lambda path, budget=None: (None, "not a repo"))
    assert raising.fetch()["projects"][0]["agents_reason"] == "unavailable"


def test_the_app_without_agents_answers_agents_off(plant):
    app = make_app(projects_loader=lambda: launch_settings((REPO_1, str(plant.repo), "One")), projects_verify=lambda: True)
    with TestClient(app) as client:
        body = client.post("/api/git/refresh").json()
    assert body["projects"][0]["agents"] is None and body["projects"][0]["agents_reason"] == "agents off"


# --- the source, the routes, privacy -----------------------------------------------------------------------------------------
def launch_settings(*repos):
    plain = launcher.LaunchSettings(repos=tuple(launcher.Repo(*repo) for repo in repos), status="file")
    doc = launcher.approval_doc(plain)
    return replace(plain, approved=launcher.Approval(doc, launcher.doc_sha256(doc), "00000000-0000-4000-8000-000000000000",
                                                     "a" * 32, "c2lnbmF0dXJl"))


def keys_and_values(value):
    if isinstance(value, dict):
        return [*value, *(x for item in value.values() for x in keys_and_values(item))]
    if isinstance(value, list):
        return [x for item in value for x in keys_and_values(item)]
    return [value]


def test_the_routes_serve_the_cached_body_and_a_refresh(plant):
    github(plant)
    runner = Runner(json.dumps([pr(5, "Hello")]).encode())
    app = make_app(projects_loader=lambda: launch_settings((REPO_1, str(plant.repo), "One")), projects_verify=lambda: True,
                   gh_runner=runner)
    with TestClient(app) as client:
        assert client.get("/api/git").status_code == 503  # nothing fetched yet (the refresher is off here)
        body = client.post("/api/git/refresh").json()
        assert client.get("/api/git").json() == body
        client.post("/api/git/refresh")
        assert "git" in client.get("/api/health").json()["caches"]
    assert set(body) == {"projects", "available", "reason", "fetched_at", "stale", "error"}
    assert body["available"] is True and body["reason"] is None and body["stale"] is False
    assert body["projects"] == [{"id": REPO_1, "name": "One", "git": {
        "branch": "main", "detached": False, "ahead": None, "behind": None, "staged": 0, "changed": 0, "untracked": 0,
        "conflicted": 0, "worktrees": 1}, "error": None, "prs": [{"number": 5, "title": "Hello", "draft": False}],
        "prs_reason": None, "agents": None, "agents_reason": "agents off"}]
    assert len(runner.calls) == 1  # a refresh re-reads git, the PR list keeps its 5 minute cache


def test_no_projects_says_why():
    with TestClient(make_app()) as client:
        body = client.post("/api/git/refresh").json()
    assert body["projects"] == [] and body["available"] is False and body["reason"] == "agents off"


def test_no_path_stderr_hash_or_run_id_in_the_answer_or_the_logs(plant, tmp_path, monkeypatch, caplog):
    github(plant)
    secret = tmp_path / "SECRETFOLDER"
    secret.mkdir()
    board = {"groups": [{"root_run_id": RUN_ID, "runs": [node("working", HASH_A)]}]}
    view = fake_view(monkeypatch, board, [{"repo": REPO_1, "project": HASH_A}])
    app = make_app(projects_loader=lambda: launch_settings((REPO_1, str(plant.repo), "One"), (REPO_2, str(secret), "Two")),
                   projects_verify=lambda: True, gh_runner=Runner(RuntimeError(f"SECRETSTDERR {plant.repo}")),
                   git_agents=lambda _view, ids: git_status.agents_by_repo(view, ids))
    with caplog.at_level(logging.DEBUG), TestClient(app) as client:
        text = client.post("/api/git/refresh").text
    body = json.loads(text)
    assert [p["error"] for p in body["projects"]] == [None, "not a repo"]
    assert body["projects"][0]["agents"] == {"running": 1, "waiting": 0, "idle": 0}
    assert body["projects"][0]["prs_reason"] == "gh failed" and body["projects"][1]["prs_reason"] == "not checked"
    values = [str(v) for v in keys_and_values(body)]
    for leak in (str(plant.root), fwd(plant.root), "SECRETFOLDER", "SECRETSTDERR", HASH_A, RUN_ID, "SECRET-TITLE", "path"):
        assert not [v for v in values if leak in v], leak
        assert leak == "path" or leak not in caplog.text, leak


def test_every_git_call_goes_through_safe_git(plant, monkeypatch):
    github(plant)
    real_popen, real_run = subprocess.Popen, subprocess.run
    started = []

    def popen(argv, *args, **kwargs):
        started.append(list(argv))
        return real_popen(argv, *args, **kwargs)

    def run(argv, *args, **kwargs):
        started.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(subprocess, "run", run)
    runner = Runner(b"[]")
    body = monitor_for(Project(REPO_1, "One", str(plant.repo)), runner=runner).fetch()
    assert body["projects"][0]["error"] is None and len(runner.calls) == 1
    flags = [item for flag in safe_git.CONFIG_OVERRIDES for item in ("-c", flag)]
    assert len(started) >= 6  # status, worktrees and the remote check, each after its config check
    for argv in started:
        assert argv[0].lower().endswith(("git.exe", "git")) and argv[1] == "--no-optional-locks", argv
        assert argv[2:2 + len(flags)] == flags, argv


def test_a_planted_malicious_repo_runs_nothing(plant):
    github(plant)
    second = plant.root / "second.config"
    own = plant.repo / ".git" / "config"
    base = own.read_text(encoding="utf-8")  # with the github remote

    def evil(name: str, with_filter: bool) -> str:
        text = (f"[core]\n\tfsmonitor = {plant.script('fsmonitor-' + name)}\n\thooksPath = {fwd(plant.hooks)}\n"
                f"[diff]\n\texternal = {plant.script('external-' + name)}\n")
        return text + (f'[filter "x"]\n\tclean = {plant.script("clean-" + name, "cat")}\n' if with_filter else "")

    def plant_configs(with_filter: bool) -> None:
        own.write_text(base + evil("a", with_filter) + f"[include]\n\tpath = {fwd(second)}\n", encoding="utf-8")
        second.write_text(evil("b", with_filter), encoding="utf-8")

    plant_configs(with_filter=True)
    (plant.hooks / "post-index-change").write_text(f'#!/bin/sh\necho ran > "{fwd(plant.marker("hook"))}"\n',
                                                   encoding="utf-8", newline="\n")
    (plant.repo / ".gitattributes").write_text("*.txt filter=x\n", encoding="utf-8")
    plant.dirty()
    runner = Runner(b"[]")
    body = monitor_for(Project(REPO_1, "Evil", str(plant.repo)), runner=runner).fetch()
    row = body["projects"][0]
    assert row["error"] == "unsafe config" and row["git"] is None and row["prs_reason"] == "not checked"
    assert runner.calls == [] and list(plant.root.glob("marker-*")) == []
    plant_configs(with_filter=False)  # only what a -c switches off: git works, and still runs nothing
    body = monitor_for(Project(REPO_1, "Evil", str(plant.repo)), runner=runner).fetch()
    assert body["projects"][0]["error"] is None and body["projects"][0]["git"]["changed"] == 1
    assert list(plant.root.glob("marker-*")) == [] and len(runner.calls) == 1


def test_a_planted_submodule_s_filter_never_runs(plant):
    # fix round F1 (review R-C1): the parent's config check never reads .git/modules/<sub>/config, and a plain status
    # starts a child status in the submodule, which would run the submodule's own filter. --ignore-submodules=all stops it.
    source = plant.root / "subsource"
    source.mkdir()
    plain_git(source, "init", "-q", "-b", "main")
    (source / ".gitattributes").write_text("*.txt filter=evil\n", encoding="utf-8")
    (source / "a.txt").write_text("one\n", encoding="utf-8")
    plain_git(source, "add", ".")
    plain_git(source, "commit", "-q", "-m", "sub")
    plain_git(plant.repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", fwd(source), "sub")
    plain_git(plant.repo, "commit", "-q", "-m", "add the submodule")
    plant.config(f'[filter "evil"]\n\tclean = {plant.script("subfilter", "cat")}\n',
                 plant.repo / ".git" / "modules" / "sub" / "config")
    (plant.repo / "sub" / "a.txt").write_text("two\n", encoding="utf-8")  # a touched file in the submodule
    plain_git(plant.repo, "status", "--porcelain=v2")  # CONTROL: plain git runs the submodule's filter
    assert plant.marker("subfilter").exists()
    plant.clear()
    info, error = git_status.git_info(str(plant.repo))
    assert error is None and info["changed"] == 0  # the submodule is not looked into at all
    assert not plant.marker("subfilter").exists()


def test_close_waits_for_the_fetch_in_flight_and_starts_no_git_after(monkeypatch):
    entered, gate, started = threading.Event(), threading.Event(), []

    def slow_git(path, budget=None):
        started.append(path)
        entered.set()
        gate.wait(10)
        return None, "not a repo"

    monkeypatch.setattr(git_status, "git_info", slow_git)
    monitor = monitor_for(Project(REPO_1, "One", "C:/one"), Project(REPO_2, "Two", "C:/two"))
    worker = threading.Thread(target=monitor.fetch, daemon=True)
    worker.start()
    assert entered.wait(10)
    assert monitor.close(wait_s=0.05) is False  # still running: it waited, then gave up
    gate.set()
    assert monitor.close(wait_s=10) is True
    worker.join(10)
    assert started == ["C:/one"]  # the second project was never started after close
    with pytest.raises(git_status.SourceUnavailable):
        monitor.fetch()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_one_fetch_has_a_time_budget_and_the_projects_left_say_timeout(monkeypatch):
    # review R1: safe_git makes two git calls per run, each with the timeout given, so a git step gets at most half of
    # what is left; once the budget is spent nothing more starts and the projects left say "timeout"
    clock, timeouts = Clock(), []
    monkeypatch.setattr(git_status, "FETCH_BUDGET_S", 90.0)
    monkeypatch.setattr(git_status, "GIT_TIMEOUT_S", 5.0)

    def slow_run(repo, args, timeout=None):
        timeouts.append((args[0], timeout))
        clock.now += 40.0  # every git step is slow
        if args[0] == "config":
            return safe_git.GitAnswer(True, b"remote.origin.url https://github.com/o/r.git\n", None, 0)
        return safe_git.GitAnswer(True, status(b"# branch.head main") if args[0] == "status" else b"", None, 0)

    monkeypatch.setattr(safe_git, "run", slow_run)
    runner = Runner()
    monitor = monitor_for(Project(REPO_1, "One", "C:/one"), Project(REPO_2, "Two", "C:/two"), runner=runner, mono=clock)
    rows = monitor.fetch()["projects"]
    assert timeouts == [("status", 5.0), ("worktree", 5.0), ("config", 5.0)]  # 90, 50 and 10 s left: halves capped at 5
    assert rows[0]["error"] is None and rows[0]["prs"] is None and rows[0]["prs_reason"] == "not checked"
    assert runner.calls == []  # -30 s left: gh never started
    assert rows[1]["git"] is None and rows[1]["error"] == "timeout" and rows[1]["prs_reason"] == "not checked"
    assert rows[1]["agents_reason"] == "agents off"  # the counts still come
    clock.now += 1.0
    monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: (timeouts.append((args[0], timeout)),
                        safe_git.GitAnswer(True, b"remote.origin.url https://github.com/o/r.git\n" if args[0] == "config"
                                           else status(b"# branch.head main"), None, 0))[1])
    again = monitor.fetch()["projects"]  # a not-checked PR answer was not cached: the next fetch asks gh
    assert again[0]["prs"] == [] and again[1]["prs"] == []
    assert [call[1] for call in runner.calls] == ["C:/one", "C:/two"]
    assert {call[3] for call in runner.calls} == {git_status.GH_TIMEOUT_S}  # time left: gh's own timeout


def test_a_small_budget_halves_the_git_timeout_and_gh_gets_what_is_left():
    clock = Clock()
    budget = git_status.Budget(12.0, clock)
    assert budget.git() == 6.0 and budget.gh() == 10.0  # GIT_TIMEOUT_S is 10 here (fixture): min(10, 12 / 2)
    clock.now += 6.0
    assert budget.git() == 3.0 and budget.gh() == 6.0
    clock.now += 5.5
    with pytest.raises(git_status.OutOfTime):
        budget.git()  # 0.5 s left: start nothing


def test_close_stops_the_next_git_step_inside_a_project(monkeypatch):
    # review R1/R8: closing during the status call starts no worktree call (not only no next project)
    calls = []
    monitor = monitor_for(Project(REPO_1, "One", "C:/one"))

    def run(repo, args, timeout=None):
        calls.append(args[0])
        monitor._closed.set()
        return safe_git.GitAnswer(True, status(b"# branch.head main"), None, 0)

    monkeypatch.setattr(safe_git, "run", run)
    rows = monitor.fetch()["projects"]
    assert calls == ["status"] and rows[0]["error"] == "timeout"


def test_the_demo_shows_real_repo_states_a_fake_gh_and_the_demo_agents(tmp_path):
    import importlib.util

    from helpers import ROOT

    spec = importlib.util.spec_from_file_location("demo_server_wi_c", ROOT / "tools" / "demo_server.py")
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    app = demo.build_app("ok", tmp_path, start_refresher=False, allowed_hosts={"testserver"})
    with TestClient(app) as client:
        body = client.post("/api/git/refresh").json()
    first, second = body["projects"]
    assert first["git"]["branch"] == "feature/demo-widgets" and (first["git"]["ahead"], first["git"]["behind"]) == (1, 0)
    assert [(p["number"], p["draft"]) for p in first["prs"]] == [(12, False), (14, True)]
    assert first["agents_reason"] is None and sum(first["agents"].values()) > 0  # demo_agents' launch repo stands in
    assert second["git"]["ahead"] is None and second["prs_reason"] == "gh missing"
    assert second["agents_reason"] == "none seen yet" and str(tmp_path) not in json.dumps(body)


def test_the_source_is_on_the_refresher_every_30_seconds_and_streamed():
    app = make_app()
    source = app.state.refresher._sources["git"]
    assert source.interval_s == git_status.REFRESH_S == 30.0 and source.timeout_s == git_status.SOURCE_TIMEOUT_S
    assert "git" in app.state.hub._sources  # the stream carries it under the key "git"
    with TestClient(app) as client:
        client.post("/api/git/refresh")
        assert wait_until(lambda: app.state.cache.get("git") is not None)
