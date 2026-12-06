"""Widget improvements P0: core/projects_list.py, GET /api/projects and the demo server's two repos; W0's removals.

The projects come from the launch repos (the agents view's load_launch_settings, read-only). The PATH of a project never
leaves the backend: no answer and no log line holds it, and no log line holds a project's name either. The launch
settings here are fakes or files under tmp_path; the real agents-launch.json is never read."""

import importlib.util
import json
import logging
from dataclasses import replace
from types import SimpleNamespace

import children
import pytest
from fastapi.testclient import TestClient
from helpers import ROOT, make_app

from core import projects_list
from core.agents import api as agents_api
from core.agents import launcher
from core.projects_list import (
    APPROVAL_TTL_S, CACHE_TTL_S, REASON_AGENTS_OFF, REASON_NO_REPOS, REASON_UNAPPROVED, REASON_UNREADABLE, REASON_UNVERIFIED,
    CollectorApproval, Project, ProjectsCache, load_projects, read_projects,
)

spec = importlib.util.spec_from_file_location("demo_server_p0", ROOT / "tools" / "demo_server.py")
demo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(demo)

SECRET_PATH = r"C:\Users\someone\secret-client-repo"
SECRET_NAME = "Secret Client Project"
REPOS = (launcher.Repo("h:0123456789abcdef", SECRET_PATH, SECRET_NAME),
         launcher.Repo("h:fedcba9876543210", r"D:\work\second-repo", "Second Project"))


CHANGE_ID = "00000000-0000-4000-8000-000000000000"


def approval(doc):
    return launcher.Approval(doc, launcher.doc_sha256(doc), CHANGE_ID, "a" * 32, "c2lnbmF0dXJl")  # the formats load_settings checks


def settings(*repos, status="file", approved=True):
    """Launch settings; `approved` True gives them a matching approval block (its doc hashes; the collector's check is
    the `verify` callable)."""
    plain = launcher.LaunchSettings(repos=tuple(repos), status=status)
    return replace(plain, approved=approval(launcher.approval_doc(plain))) if approved and repos else plain


def yes():
    return True


def approved_read(loader):
    return read_projects(loader, yes)


def counting(value):
    """A loader that returns `value` (or raises it) and counts its calls."""
    def loader():
        loader.calls += 1
        if isinstance(value, BaseException):
            raise value
        return value
    loader.calls = 0
    return loader


def keys_anywhere(value):
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in keys_anywhere(item)}
    if isinstance(value, list):
        return {key for item in value for key in keys_anywhere(item)}
    return set()


class FakeCollector:
    """CollectorClient-like: launches() returns `answer` (a CollectorAnswer, or an exception to raise) and counts calls."""

    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def launches(self):
        self.calls += 1
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


# --- load_projects / read_projects ------------------------------------------------------------------------------------------

def test_no_loader_is_an_empty_list_because_the_agents_are_off():
    assert load_projects(None) == []
    assert read_projects(None) == projects_list.ProjectsResult((), REASON_AGENTS_OFF)


def test_a_raising_loader_is_an_empty_unreadable_list_and_the_log_names_only_the_exception_type(caplog):
    with caplog.at_level(logging.DEBUG):
        result = read_projects(counting(PermissionError(f"denied: {SECRET_PATH} ({SECRET_NAME})")))
        assert load_projects(counting(RuntimeError("boom"))) == []
    assert result.projects == () and result.reason == REASON_UNREADABLE
    assert [r.getMessage() for r in caplog.records if r.name == "core.projects_list"] == [
        "projects: the launch settings could not be read (PermissionError)",
        "projects: the launch settings could not be read (RuntimeError)"]


def test_an_invalid_settings_file_or_a_malformed_entry_is_unreadable():
    assert read_projects(lambda: settings(status="invalid")).reason == REASON_UNREADABLE
    broken = SimpleNamespace(status="file", repos=(SimpleNamespace(id="h:0123456789abcdef", name=SECRET_NAME, path=None),))
    assert read_projects(lambda: broken) == projects_list.ProjectsResult((), REASON_UNREADABLE)
    assert read_projects(lambda: SimpleNamespace(status="file", repos=(SimpleNamespace(id="", name="x", path="p"),))).reason == REASON_UNREADABLE
    for odd in ({"path": 7}, {"name": ["x"]}, {"id": 1}):  # truthy but not text: refused too, not served as it is
        repo = SimpleNamespace(**{"id": "h:0123456789abcdef", "name": "x", "path": "p", **odd})
        assert read_projects(lambda repo=repo: SimpleNamespace(status="file", repos=(repo,))).reason == REASON_UNREADABLE


def test_no_launch_repos_is_an_empty_list_with_its_own_reason():
    assert read_projects(lambda: settings()) == projects_list.ProjectsResult((), REASON_NO_REPOS)
    assert read_projects(lambda: launcher.LaunchSettings()).reason == REASON_NO_REPOS  # the defaults: no file yet


def test_the_launch_repos_become_projects_in_their_order_with_the_path_kept_for_the_backend():
    result = approved_read(lambda: settings(*REPOS))
    assert result.reason is None
    assert load_projects(lambda: settings(*REPOS), yes) == [Project("h:0123456789abcdef", SECRET_NAME, SECRET_PATH),
                                                        Project("h:fedcba9876543210", "Second Project", r"D:\work\second-repo")]
    assert [(p.id, p.name, p.path) for p in result.projects] == [(r.id, r.name, r.path) for r in REPOS]
    with pytest.raises(AttributeError):  # frozen
        result.projects[0].path = "elsewhere"


def test_the_real_launcher_file_reader_missing_file_and_written_file(tmp_path):
    path = tmp_path / launcher.SETTINGS_FILE
    no_check = {"check": lambda _path: None}  # the private-file ACL check is the launcher's own concern (tested there)
    assert read_projects(lambda: launcher.load_settings(path, **no_check)).reason == REASON_NO_REPOS  # missing
    doc = {"version": 1, "repos": [{"id": r.id, "path": r.path, "name": r.name} for r in REPOS]}
    path.write_text(json.dumps(doc), encoding="utf-8")  # a hand-written file: no approval block
    assert approved_read(lambda: launcher.load_settings(path, **no_check)).reason == REASON_UNAPPROVED
    path.write_text(json.dumps(launcher.settings_doc(settings(*REPOS))), encoding="utf-8")  # as the collector writes it
    assert [p.name for p in load_projects(lambda: launcher.load_settings(path, **no_check), yes)] == [SECRET_NAME, "Second Project"]
    path.write_text("{not json", encoding="utf-8")
    assert read_projects(lambda: launcher.load_settings(path, **no_check)).reason == REASON_UNREADABLE


# --- F1: only Hello-approved repos, vouched for by the collector -------------------------------------------------------------

def test_a_hand_edited_file_without_an_approval_block_lists_nothing():
    assert approved_read(lambda: settings(*REPOS, approved=False)) == projects_list.ProjectsResult((), REASON_UNAPPROVED)


def test_a_repo_outside_the_approved_doc_is_dropped_and_none_left_is_unapproved():
    approved_one = settings(REPOS[0])
    both = replace(settings(*REPOS, approved=False), approved=approved_one.approved)  # a repo added by hand after Hello
    assert [p.id for p in load_projects(lambda: both, yes)] == [REPOS[0].id]
    renamed = launcher.Repo(REPOS[0].id, REPOS[0].path, "Renamed by hand")  # the exact [id, path, name] must match
    moved = launcher.Repo(REPOS[0].id, r"C:\elsewhere", REPOS[0].name)
    for repo in (renamed, moved):
        edited = replace(settings(repo, approved=False), approved=approved_one.approved)
        assert approved_read(lambda edited=edited: edited).reason == REASON_UNAPPROVED


def test_a_doc_that_does_not_hash_to_its_doc_sha256_is_unapproved():
    good = settings(*REPOS)
    forged_doc = {**good.approved.doc, "repos": good.approved.doc["repos"] + [["h:1111111111111111", r"C:\evil", "Evil"]]}
    forged = replace(good, approved=launcher.Approval(forged_doc, good.approved.doc_sha256, CHANGE_ID, "a" * 32, "c2lnbmF0dXJl"))
    assert approved_read(lambda: forged).reason == REASON_UNAPPROVED
    wrong = replace(good, approved=launcher.Approval(good.approved.doc, "0" * 64, CHANGE_ID, "a" * 32, "c2lnbmF0dXJl"))
    assert approved_read(lambda: wrong).reason == REASON_UNAPPROVED
    odd = replace(good, approved=launcher.Approval(good.approved.doc, "\u00e9" * 64, CHANGE_ID, "a" * 32, "c2lnbmF0dXJl"))
    assert approved_read(lambda: odd).reason == REASON_UNAPPROVED  # a non-ASCII digest: refused, never an exception


def test_a_settings_status_other_than_file_is_unapproved():
    assert approved_read(lambda: replace(settings(*REPOS), status="defaults")).reason == REASON_UNAPPROVED


@pytest.mark.parametrize("path", [
    r"\\server\share\repo", "//server/share/repo", r"\\?\C:\repo", r"\\.\C:\repo", r"relative\repo", "repo",
    "C:repo", "C:\\repo\x00x",
], ids=["UNC", "UNC forward", "long path", "device", "relative", "bare", "drive relative", "NUL"])
def test_only_a_plain_drive_path_is_served(path):
    repo = launcher.Repo("h:2222222222222222", path, "Odd path")
    assert approved_read(lambda: settings(repo)).reason == REASON_UNAPPROVED
    assert not projects_list.safe_path(path)
    assert projects_list.safe_path(r"C:\work\repo") and projects_list.safe_path("d:/work/repo")


def test_the_collector_vouches_and_its_absence_fails_closed():
    assert read_projects(lambda: settings(*REPOS)).reason == REASON_UNVERIFIED  # no verify at all
    assert read_projects(lambda: settings(*REPOS), lambda: None).reason == REASON_UNVERIFIED
    assert read_projects(lambda: settings(*REPOS), lambda: False).reason == REASON_UNAPPROVED
    ok = agents_api.CollectorAnswer("ok", {"ok": True, "settings_approved": True}, 200)
    cases = [(None, REASON_UNVERIFIED), (FakeCollector(agents_api.CollectorAnswer("down")), REASON_UNVERIFIED),
             (FakeCollector(agents_api.CollectorAnswer("unverified", status=200)), REASON_UNVERIFIED),
             (FakeCollector(agents_api.CollectorAnswer("error", {"error": "x"}, 500)), REASON_UNVERIFIED),
             (FakeCollector(OSError(SECRET_PATH)), REASON_UNVERIFIED),
             (FakeCollector(agents_api.CollectorAnswer("ok", {"ok": True, "settings_approved": False}, 200)), REASON_UNAPPROVED),
             (FakeCollector(agents_api.CollectorAnswer("ok", {"ok": True, "settings_approved": "yes"}, 200)), REASON_UNAPPROVED),
             (FakeCollector(ok), None)]
    for collector, reason in cases:
        assert read_projects(lambda: settings(*REPOS), CollectorApproval(lambda c=collector: c)).reason == reason, collector


def test_the_collector_is_asked_at_most_every_30_seconds_and_only_after_the_local_checks():
    collector, clock = FakeCollector(agents_api.CollectorAnswer("ok", {"settings_approved": True}, 200)), [50.0]
    check = CollectorApproval(lambda: collector, mono=lambda: clock[0])
    assert APPROVAL_TTL_S == 30.0
    assert check() is True and check() is True and collector.calls == 1
    clock[0] += 29.9
    collector.answer = agents_api.CollectorAnswer("down")
    assert check() is True and collector.calls == 1
    clock[0] += 0.1
    assert check() is None and collector.calls == 2  # 30 s on: asked again, and a down collector is remembered too
    assert check() is None and collector.calls == 2
    fresh = FakeCollector(agents_api.CollectorAnswer("ok", {"settings_approved": True}, 200))
    assert read_projects(lambda: settings(*REPOS, approved=False), CollectorApproval(lambda: fresh)).reason == REASON_UNAPPROVED
    assert fresh.calls == 0  # a file that fails locally never costs a collector call


# --- the cache -------------------------------------------------------------------------------------------------------------

def test_the_cache_reads_once_per_30_seconds():
    loader, clock = counting(settings(*REPOS)), [1000.0]
    cache = ProjectsCache(loader, mono=lambda: clock[0], verify=yes)
    assert CACHE_TTL_S == 30.0
    assert cache.get().projects and loader.calls == 1
    clock[0] += 29.9
    assert cache.get().projects and loader.calls == 1
    clock[0] += 0.1
    assert cache.get().projects and loader.calls == 2  # 30 s after the last read: read again
    loader_failing = counting(OSError("gone"))
    failing = ProjectsCache(loader_failing, mono=lambda: clock[0])
    assert failing.get().reason == REASON_UNREADABLE and failing.get().reason == REASON_UNREADABLE
    assert loader_failing.calls == 1  # a failure is remembered for the same 30 s (no log line per request)


# --- GET /api/projects -------------------------------------------------------------------------------------------------------

def test_the_route_answers_ids_and_names_and_never_a_path():
    with TestClient(make_app(projects_loader=lambda: settings(*REPOS), projects_verify=yes)) as client:
        response = client.get("/api/projects")
    body = response.json()
    assert response.status_code == 200 and body == {
        "projects": [{"id": "h:0123456789abcdef", "name": SECRET_NAME}, {"id": "h:fedcba9876543210", "name": "Second Project"}],
        "source": "launch-repos", "available": True, "reason": None}
    assert "path" not in keys_anywhere(body)
    assert all(r.path not in response.text and r.path.replace("\\", "\\\\") not in response.text for r in REPOS)


@pytest.mark.parametrize("loader, reason", [
    (None, REASON_AGENTS_OFF),
    (lambda: settings(), REASON_NO_REPOS),
    (lambda: settings(status="invalid"), REASON_UNREADABLE),
    (counting(OSError(SECRET_PATH)), REASON_UNREADABLE),
    (lambda: settings(*REPOS, approved=False), REASON_UNAPPROVED),
], ids=["agents off", "no launch repos", "invalid file", "raising loader", "unapproved"])
def test_the_route_says_why_there_are_no_projects(loader, reason):
    with TestClient(make_app(projects_loader=loader, projects_verify=yes)) as client:
        response = client.get("/api/projects")
    assert response.status_code == 200
    assert response.json() == {"projects": [], "source": "launch-repos", "available": False, "reason": reason}
    assert reason in projects_list.REASONS
    assert projects_list.REASONS == ("agents off", "no launch repos", "unreadable", "unapproved", "unverified")  # fixed


def test_the_route_is_cached_and_by_default_reads_the_agents_launch_settings():
    loader = counting(settings(*REPOS))
    collector = FakeCollector(agents_api.CollectorAnswer("ok", {"ok": True, "settings_approved": True}, 200))
    config = agents_api.AgentsConfig(None, None, collector=collector, reason="test", load_launch_settings=loader)
    with TestClient(make_app(agents=config)) as client:  # the agents routes stay off (no key); the collector is asked
        first = client.get("/api/projects").json()
        second = client.get("/api/projects").json()
    assert first == second and first["available"] and loader.calls == 1 and collector.calls == 1
    collector.answer = agents_api.CollectorAnswer("down")
    with TestClient(make_app(agents=config)) as client:
        assert client.get("/api/projects").json()["reason"] == REASON_UNVERIFIED
    with TestClient(make_app()) as client:  # no agents config: no loader
        assert client.get("/api/projects").json()["reason"] == REASON_AGENTS_OFF


def test_no_repo_path_or_name_is_ever_logged(caplog):
    leaky = OSError(f"[WinError 5] Access is denied: '{SECRET_PATH}\\agents-launch.json' for {SECRET_NAME}")
    with caplog.at_level(logging.DEBUG):
        for loader in (lambda: settings(*REPOS), counting(leaky), lambda: SimpleNamespace(
                status="file", repos=(SimpleNamespace(id="h:0123456789abcdef", name=SECRET_NAME, path=7),))):
            with TestClient(make_app(projects_loader=loader, projects_verify=yes)) as client:
                assert client.get("/api/projects").status_code == 200
    logged = " ".join(f"{r.getMessage()} {r.args!r} {r.exc_text or ''}" for r in caplog.records)
    assert caplog.records and SECRET_PATH not in logged and "secret-client-repo" not in logged and SECRET_NAME not in logged


# --- W0: the GCP usage source is gone ---------------------------------------------------------------------------------------

def test_health_has_no_gcp_and_the_gcp_route_is_an_ordinary_404():
    with TestClient(make_app()) as client:
        health = client.get("/api/health").json()
        gone = client.get("/api/gcp-usage")
    assert "gcp" not in health and "gcp" not in health["caches"]
    assert gone.status_code == 404 and gone.json() == {"detail": {"message": "Not Found", "error": "not found"}}
    assert not (ROOT / "core" / "gcp_usage.py").exists()


# --- the demo server's two repos --------------------------------------------------------------------------------------------

def porcelain(repo):
    return children.run(["git", "-C", str(repo), "status", "--porcelain=v2", "--branch"], capture_output=True, text=True,
                        check=True, timeout=30, env={**demo.os.environ, **demo.GIT_ENV}).stdout.splitlines()


def head(repo):
    return children.run(["git", "-C", str(repo), "rev-parse", "main"], capture_output=True, text=True, check=True,
                        timeout=30, env={**demo.os.environ, **demo.GIT_ENV}).stdout.strip()


@pytest.mark.timeout(120)  # about a dozen git processes: process starts on this PC sometimes stall
def test_the_demo_repos_are_real_deterministic_and_removed_with_the_temp_directory(tmp_path):
    made = demo.make_demo_repos(tmp_path / "one")
    assert [(repo_id, name) for repo_id, _path, name in made] == [(r[0], r[2]) for r in demo.DEMO_REPOS]
    for (_id, path, _name), (_, _folder, _, branch) in zip(made, demo.DEMO_REPOS, strict=True):
        lines = porcelain(path)
        assert f"# branch.head {branch}" in lines  # the second branch is checked out
        assert [line.split()[0] + " " + line.split()[1] for line in lines if line.startswith("1 ")] == ["1 .M"]  # one modified
        assert [line for line in lines if line.startswith("? ")] == ["? notes.txt"]  # one untracked
    again = demo.make_demo_repos(tmp_path / f"{demo.TEMP_PREFIX}crashed")  # as a killed demo would leave them
    assert [head(path) for _, path, _ in made] == [head(path) for _, path, _ in again]  # the same commits on every start
    assert [head(path) for _, path, _ in made][0] != [head(path) for _, path, _ in made][1]
    demo.remove_tree(tmp_path / "one")  # git's objects are read-only on Windows: they go too
    assert not (tmp_path / "one").exists()
    # a crashed demo's leftovers (no owner file, over an hour old) are swept, read-only git objects included
    assert demo.sweep_stale_dirs(tmp_path, now=demo.time.time() + 2 * demo.STALE_WITHOUT_OWNER_S) == [f"{demo.TEMP_PREFIX}crashed"]
    assert list(tmp_path.iterdir()) == []


def test_without_git_the_demo_has_no_projects_and_says_so_in_one_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(demo.shutil, "which", lambda name: None)
    assert demo.make_demo_repos(tmp_path) == []
    assert demo.make_demo_repos(tmp_path, git=str(tmp_path / "no-such-git.exe")) == []  # a git that cannot start
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["demo server: git not found on PATH; the projects list is empty",
                     "demo server: the demo repos could not be made (FileNotFoundError); the projects list is empty"]
    assert str(tmp_path) not in " ".join(lines)
    projects = demo.DemoProjects(tmp_path / "x")
    assert read_projects(projects).reason == REASON_NO_REPOS
    monkeypatch.setattr(demo, "make_demo_repos", lambda parent: [("h:1", str(parent / "r"), "Later (demo)")])
    assert [p.name for p in load_projects(projects, yes)] == ["Later (demo)"]  # a failed attempt is not kept: the next read retries


@pytest.mark.timeout(120)
def test_the_demo_app_serves_the_two_demo_projects(tmp_path):
    app = demo.build_app("ok", tmp_path, start_refresher=False, allowed_hosts={"testserver"})
    with TestClient(app) as client:
        body = client.get("/api/projects").json()
    assert [p["name"] for p in body["projects"]] == ["Mission Control (demo)", "Website (demo)"] and body["available"]
    assert str(tmp_path) not in json.dumps(body) and {"Mission Control (demo)", "Website (demo)"} <= set(demo.PRIVATE_STRINGS)
