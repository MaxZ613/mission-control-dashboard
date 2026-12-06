"""Widget improvements W4 (brief wi-e): core/stage_progress.py and GET /api/stage-progress.

Each project's stage comes from its own `docs/progress.md` block, else from its newest brief (by git commit time, through
core/safe_git.py). Projects here are temp folders and temp git repos under tmp_path; the real launch settings are never
read. No answer and no log line holds a project's path."""

import importlib.util
import json
import logging
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import children
from _needs import needs_private_docs
import pytest
from fastapi.testclient import TestClient
from helpers import ROOT, make_app

from core import safe_git, stage_progress
from core.projects_list import Project, ProjectsResult
from core.stage_progress import (
    ERROR_DOCS_REFUSED, ERROR_NO_DOCS, ERROR_NO_PROJECT, ERROR_UNREADABLE, MAX_PROGRESS_BYTES, StageProgressCache, build_answer, parse_block, project_progress,
    read_briefs,
)

pytestmark = pytest.mark.timeout(180)  # temp repos and git processes: process starts on this PC sometimes stall

IDENTITY = ["-c", "user.name=Test", "-c", "user.email=test@localhost.invalid"]
NAME = "Secret Client Project"
STAGE_KEYS = {"id", "name", "source", "stage", "sub_stage", "step", "state", "updated", "strip", "truncated", "error",
              "progress_file"}  # wi-j1: progress_file


@pytest.fixture(autouse=True)
def short_git_timeout(monkeypatch):
    monkeypatch.setattr(safe_git, "GIT_TIMEOUT_S", 10.0)


def block(*lines: str, tag: str = "progress") -> str:
    return f"# Progress\n\nSome words.\n\n```{tag}\n" + "\n".join(lines) + "\n```\n"


def make_project(root: Path, progress: str | bytes | None = None, briefs: dict[str, float] | None = None) -> Path:
    """A project folder with `docs/progress.md` (when given) and `docs/briefs/<name>` files with the given mtimes."""
    (root / "docs").mkdir(parents=True)
    if progress is not None:
        (root / "docs" / "progress.md").write_bytes(progress.encode() if isinstance(progress, str) else progress)
    if briefs is not None:
        (root / "docs" / "briefs").mkdir()
        for name, mtime in briefs.items():
            (root / "docs" / "briefs" / name).write_bytes(b"# a brief\n")
            os.utime(root / "docs" / "briefs" / name, (mtime, mtime))
    return root


def entry(path: Path) -> dict:
    return project_progress("h:0123456789abcdef", NAME, str(path))


def git(repo: Path, *args: str, date: str = "2026-01-01T00:00:00Z") -> None:
    env = {**safe_git.build_env(), "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    children.run(["git", *IDENTITY, "-C", str(repo), *args], env=env, check=True, capture_output=True, timeout=60)


def junction(link: Path, target: Path) -> bool:
    """A directory junction (no admin rights needed); False where it cannot be made."""
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    except (ImportError, AttributeError, OSError):
        return False
    return os.path.lexists(link)


def keys_anywhere(value):
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in keys_anywhere(item)}
    if isinstance(value, list):
        return {key for item in value for key in keys_anywhere(item)}
    return set()


def no_git(monkeypatch, reason=safe_git.REASON_GIT_MISSING):
    calls = []

    def run(repo, args, timeout=None):
        calls.append(args)
        return safe_git.GitAnswer(False, reason=reason)

    monkeypatch.setattr(safe_git, "run", run)
    return calls


# --- the progress block --------------------------------------------------------------------------------------------------

def test_only_the_first_progress_block_is_read_and_other_tags_are_ignored():
    text = (block("stage: 9", tag="python") + block("stage: 5", "sub-stage: 5.1", "step: saved jobs", "state: building",
                                                    "updated: 2026-11-22") + block("stage: 7", "step: second block"))
    assert parse_block(text) == {"stage": "5", "sub-stage": "5.1", "step": "saved jobs", "state": "building",
                                 "updated": "2026-11-22"}


def test_unknown_keys_and_lines_without_a_colon_are_ignored_and_the_first_of_a_repeated_key_wins():
    values = parse_block(block("owner: someone", "stage: 5", "stage: 6", "just words", "  Step  :  spaced out  ",
                               "step_id: wi-c", "url: http://x:1"))
    assert values == {"stage": "5", "step": "spaced out", "step_id": "wi-c"}


def test_values_are_cut_to_80_characters_with_control_and_format_characters_dropped():
    values = parse_block(block("step: " + "x" * 200, "stage: 5\x1b[31m\x07", "sub-stage: 5.‮1​", "updated: \t2026\x00"))
    assert values["step"] == "x" * 80
    assert values["stage"] == "5[31m" and values["sub-stage"] == "5.1" and values["updated"] == "2026"


@pytest.mark.parametrize("given, shown", [
    ("building", "building"), ("Reviewing", "reviewing"), ("DONE", "done"), ("blocked", "blocked"), ("planned", "planned"),
    ("on hold", "on hold"), ("w" * 60, "w" * 40),
])
def test_a_known_state_is_normalised_and_another_is_shown_as_given_cut_to_40(given, shown):
    assert parse_block(block(f"state: {given}"))["state"] == shown


def test_crlf_and_a_bom_are_read():
    text = "﻿" + block("stage: 5", "state: done").replace("\n", "\r\n")
    assert parse_block(text) == {"stage": "5", "state": "done"}
    assert parse_block(block("stage: 5", "state: done").replace("\n", "\r")) == {"stage": "5", "state": "done"}  # old Mac CR


@pytest.mark.parametrize("text", ["# Progress\n\nstage: 5\n", "```progress\nstage: 5\n", "``` progress\nstage: 5\n```\n",
                                  ""], ids=["no fence", "unterminated", "space before the tag", "empty"])
def test_no_block_gives_none(text):
    assert parse_block(text) is None


def test_a_progress_file_with_a_bom_and_crlf_on_disk_is_the_source(tmp_path):
    project = make_project(tmp_path / "p", ("﻿" + block("stage: 5", "sub-stage: 5.1", "step: saved jobs",
                                                             "state: building", "updated: 2026-11-22")).replace("\n", "\r\n"))
    assert entry(project) == {"id": "h:0123456789abcdef", "name": NAME, "source": "progress", "stage": "5",
                              "sub_stage": "5.1", "step": "saved jobs", "state": "building", "updated": "2026-11-22",
                              "strip": None, "truncated": False, "error": None, "progress_file": "ok"}


def test_only_the_first_64_kb_of_progress_md_is_read(tmp_path, monkeypatch):
    no_git(monkeypatch)
    early = block("stage: 5", "state: done") + "x" * (2 * MAX_PROGRESS_BYTES)
    assert entry(make_project(tmp_path / "early", early))["stage"] == "5"  # an oversized file still parses
    late = "y" * MAX_PROGRESS_BYTES + block("stage: 6")
    found = entry(make_project(tmp_path / "late", late, briefs={"wi-a-plan.md": 1_700_000_000.0}))
    assert found["source"] == "briefs" and found["stage"] is None  # past the cap: no block, so the briefs
    assert found["progress_file"] == "no block" and found["error"] is None  # wi-j1: said, but the briefs still show


# --- the briefs fallback ---------------------------------------------------------------------------------------------------

@pytest.fixture
def repo(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    root = tmp_path / "repo"
    (root / "docs" / "briefs").mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    return root


def test_the_newest_brief_is_picked_by_commit_time_not_by_name_or_mtime(repo, monkeypatch):
    briefs = repo / "docs" / "briefs"
    (briefs / "wi-z-older.md").write_bytes(b"one\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first", date="2026-03-01T00:00:00Z")
    (briefs / "wi-a-newer.md").write_bytes(b"two\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "second", date="2026-03-05T00:00:00Z")
    (briefs / "wi-z-older.md").write_bytes(b"one, with a typo fixed\n")  # an edit is not a new brief (review R2)
    (briefs / "sub").mkdir()
    (briefs / "sub" / "wi-z-older.md").write_bytes(b"a sub-folder file of the same name\n")  # never lends its time (R1)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "third", date="2026-03-09T00:00:00Z")
    os.utime(briefs / "wi-a-newer.md", (1_600_000_000, 1_600_000_000))  # mtimes say the opposite: they are not used
    os.utime(briefs / "wi-z-older.md", (1_900_000_000, 1_900_000_000))
    calls = []
    real_run = safe_git.run
    monkeypatch.setattr(safe_git, "run", lambda *a, **k: calls.append(a[1]) or real_run(*a, **k))
    found = entry(repo)
    assert found["source"] == "briefs" and found["step"] == "wi-a-newer" and found["state"] == "planned"
    assert found["stage"] is None and found["sub_stage"] is None
    assert found["updated"] == datetime.fromtimestamp(
        datetime(2026, 3, 5, tzinfo=timezone.utc).timestamp(), tz=timezone.utc).astimezone().date().isoformat()
    assert len(calls) == 1 and calls[0][0] == "log"  # one git log, through safe_git


def test_a_brief_added_only_inside_a_merge_is_dated_by_the_merge(repo):
    briefs = repo / "docs" / "briefs"
    (briefs / "wi-a-base.md").write_bytes(b"base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base", date="2026-03-01T00:00:00Z")
    git(repo, "checkout", "-q", "-b", "side")
    (repo / "side.txt").write_bytes(b"side\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "side", date="2026-03-02T00:00:00Z")
    git(repo, "checkout", "-q", "main")
    (briefs / "wi-b-later.md").write_bytes(b"later, on main\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "later", date="2026-03-03T00:00:00Z")
    git(repo, "merge", "-q", "--no-ff", "--no-commit", "side", date="2026-03-07T00:00:00Z")
    (briefs / "wi-m-in-merge.md").write_bytes(b"added in the merge commit itself\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "merge side", date="2026-03-07T00:00:00Z")
    os.utime(briefs / "wi-m-in-merge.md", (1_600_000_000, 1_600_000_000))  # its mtime is old: the merge time must win
    os.utime(briefs / "wi-b-later.md", (1_600_000_000, 1_600_000_000))
    found = entry(repo)
    assert found["step"] == "wi-m-in-merge"
    assert found["updated"] == stage_progress._date(datetime(2026, 3, 7, tzinfo=timezone.utc).timestamp())


def test_a_brief_git_never_committed_is_dated_by_its_mtime(repo):
    briefs = repo / "docs" / "briefs"
    (briefs / "wi-a-committed.md").write_bytes(b"one\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first", date="2026-03-01T00:00:00Z")
    (briefs / "wi-b-new.md").write_bytes(b"two\n")  # untracked, written now
    assert entry(repo)["step"] == "wi-b-new"


@pytest.mark.parametrize("files, state, strip", [
    (["wi-c-git.md"], "planned", {"brief": True, "report": False, "review": False}),
    (["wi-c-git.md", "wi-c-report.md"], "built", {"brief": True, "report": True, "review": False}),
    (["wi-c-git.md", "wi-c-report.md", "wi-c-review.md"], "reviewed", {"brief": True, "report": True, "review": True}),
    (["wi-c-git.md", "wi-d-report.md", "wi-c-report.txt"], "planned", {"brief": True, "report": False, "review": False}),
    (["wi-c-git.md", "wi-c-Report.md", "WI-C-REVIEW.MD"], "reviewed", {"brief": True, "report": True, "review": True}),
], ids=["brief only", "a report", "a review", "another step's report", "any case (review R4)"])
def test_the_state_and_strip_follow_the_steps_report_and_review(tmp_path, monkeypatch, files, state, strip):
    no_git(monkeypatch)
    found = entry(make_project(tmp_path / "p", briefs={name: 1_700_000_000.0 for name in files}))
    assert (found["source"], found["state"], found["strip"]) == ("briefs", state, strip)


def test_reports_reviews_common_files_shots_and_other_files_are_never_the_newest_brief(tmp_path, monkeypatch):
    no_git(monkeypatch)
    project = make_project(tmp_path / "p", briefs={"wi-a-plan.md": 1_700_000_000.0, "wi-b-report.md": 1_800_000_000.0,
                                                   "wi-b-review.md": 1_800_000_001.0, "wi-common.md": 1_800_000_002.0,
                                                   "notes.txt": 1_800_000_003.0})
    shots = project / "docs" / "briefs" / "wi-b-shots"
    shots.mkdir()
    (shots / "zz-newest.md").write_bytes(b"in a shots folder\n")
    found = entry(project)
    assert found["step"] == "wi-a-plan" and found["strip"] == {"brief": True, "report": False, "review": False}


@pytest.mark.parametrize("reason", [safe_git.REASON_GIT_MISSING, safe_git.REASON_UNSAFE_CONFIG, safe_git.REASON_NOT_A_REPO])
def test_without_git_or_when_safe_git_refuses_the_mtime_orders_the_briefs(tmp_path, monkeypatch, reason):
    calls = no_git(monkeypatch, reason)
    project = make_project(tmp_path / "p", briefs={"wi-a-old.md": 1_700_000_000.0, "wi-b-new.md": 1_800_000_000.0})
    assert entry(project)["step"] == "wi-b-new" and len(calls) == 1


def test_a_future_mtime_is_capped_at_now(tmp_path, monkeypatch):
    no_git(monkeypatch)
    project = make_project(tmp_path / "p", briefs={"wi-a-copied.md": 4_000_000_000.0, "wi-b-real.md": 1_800_000_000.0})
    monkeypatch.setattr(stage_progress.time, "time", lambda: 1_700_000_000.0)  # both are "now"; the name breaks the tie
    found = entry(project)
    assert found["step"] == "wi-b-real" and found["updated"] == stage_progress._date(1_700_000_000.0)


def test_a_brief_id_is_the_stem_up_to_the_second_dash():
    assert [stage_progress.step_id_of(s) for s in ("wi-c-git", "fe1-03-panel-x", "wi-c", "notes")] == \
        ["wi-c", "fe1-03", "wi-c", "notes"]


def test_progress_md_with_a_step_id_gets_the_strip_and_a_bad_step_id_gets_none(tmp_path, monkeypatch):
    no_git(monkeypatch)
    briefs = {"wi-e-stage-progress.md": 1.0, "wi-e-report.md": 2.0, "wi-f-other.md": 3.0}
    found = entry(make_project(tmp_path / "a", block("stage: 5", "step_id: wi-e"), briefs))
    assert found["source"] == "progress" and found["strip"] == {"brief": True, "report": True, "review": False}
    assert found["step"] is None and found["state"] is None  # missing keys are null, not ""
    for bad in ("../../wi-e", "wi e", ""):
        assert entry(make_project(tmp_path / f"b{len(bad)}", block("stage: 5", f"step_id: {bad}"), briefs))["strip"] is None


def test_at_most_2000_brief_files_are_listed(tmp_path, monkeypatch):
    no_git(monkeypatch)
    assert stage_progress.MAX_BRIEFS == 2000
    monkeypatch.setattr(stage_progress, "MAX_BRIEFS", 3)
    project = make_project(tmp_path / "p", briefs={f"wi-{i}-plan.md": float(i + 1) for i in range(6)})
    assert len(read_briefs(project, project / "docs").names) == 3
    assert entry(project)["truncated"] is True  # the answer says the listing is partial (review R-E5)
    small = make_project(tmp_path / "q", briefs={"wi-a-plan.md": 1.0, "wi-b-plan.md": 2.0})
    assert entry(small)["truncated"] is False


def test_every_entry_counts_toward_the_cap_not_only_md_files(tmp_path, monkeypatch):
    no_git(monkeypatch)
    monkeypatch.setattr(stage_progress, "MAX_BRIEFS", 3)
    project = make_project(tmp_path / "p", briefs={f"note-{i}.txt": 1.0 for i in range(5)})
    (project / "docs" / "briefs" / "zz-wi-a-plan.md").write_bytes(b"# a brief\n")  # scandir order is by name on NTFS
    listing = read_briefs(project, project / "docs")
    assert listing.truncated is True and len(listing.names) <= 1


# --- staying inside docs/ ---------------------------------------------------------------------------------------------------

@pytest.mark.machine_dependent("a junction made by a non-admin user cannot be followed in the spare PC's ssh session (Windows error 448)")
def test_a_junction_out_of_docs_is_refused(tmp_path, monkeypatch):
    no_git(monkeypatch)
    outside = make_project(tmp_path / "outside", block("stage: 9", "step: outside secret"), {"wi-x-outside.md": 1.0})
    project = tmp_path / "p"
    project.mkdir()
    if not junction(project / "docs", outside / "docs"):
        pytest.skip("directory junctions are not available here")
    assert entry(project)["source"] == "none" and entry(project)["error"] == ERROR_DOCS_REFUSED  # wi-j1: not "no docs"
    inner = make_project(tmp_path / "q", block("stage: 5"))
    assert junction(inner / "docs" / "briefs", outside / "docs" / "briefs")
    found = entry(inner)  # a briefs folder that is a junction out of docs: no listing
    assert found["source"] == "progress" and found["stage"] == "5"
    assert read_briefs(inner, inner / "docs") is None


def test_a_symlinked_progress_md_or_brief_leading_out_of_docs_is_refused(tmp_path, monkeypatch):
    no_git(monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_bytes(block("stage: 9", "step: outside secret").encode())
    project = make_project(tmp_path / "p", briefs={"wi-a-plan.md": 1.0})
    try:
        os.symlink(outside / "secret.md", project / "docs" / "progress.md")
        os.symlink(outside / "secret.md", project / "docs" / "briefs" / "wi-z-linked.md")
    except OSError:
        pytest.skip("symlinks need a privilege on this machine (Developer Mode off): the junction test covers folders")
    found = entry(project)
    assert found["source"] == "briefs" and found["step"] == "wi-a-plan"  # neither link is followed
    assert found["progress_file"] == "refused" and found["error"] is None  # wi-j1


@pytest.mark.parametrize("setup, error", [
    (lambda root: root.mkdir(), ERROR_NO_DOCS),
    (lambda root: (root.mkdir(), (root / "docs").write_bytes(b"a file")), ERROR_DOCS_REFUSED),  # wi-j1
    (lambda root: None, ERROR_NO_PROJECT),  # wi-j1
    (lambda root: (root / "docs").mkdir(parents=True), None),
    (lambda root: (root / "docs" / "briefs").mkdir(parents=True), None),
], ids=["no docs folder", "docs is a file", "no project folder", "empty docs", "empty briefs"])
def test_nothing_to_read_is_source_none(tmp_path, setup, error):
    setup(tmp_path / "p")
    found = entry(tmp_path / "p")
    assert found["source"] == "none" and found["error"] == error and found["strip"] is None and found["step"] is None


def test_a_read_failure_is_unreadable_and_logs_only_the_exception_type(tmp_path, monkeypatch, caplog):
    project = make_project(tmp_path / NAME, block("stage: 5"))
    monkeypatch.setattr(stage_progress, "read_progress", lambda docs: (_ for _ in ()).throw(PermissionError(str(docs))))
    with caplog.at_level(logging.DEBUG):
        found = entry(project)
    assert found["source"] == "none" and found["error"] == ERROR_UNREADABLE
    assert stage_progress.ERRORS == ("unreadable", "no docs", "no project", "docs refused", "no block",
                                     "progress refused")  # wi-j1
    assert "PermissionError" in caplog.text and NAME not in caplog.text and str(tmp_path) not in caplog.text


# --- the answer and the route -----------------------------------------------------------------------------------------------

def test_the_route_answers_ids_names_and_progress_and_never_a_path(tmp_path, monkeypatch):
    no_git(monkeypatch)
    secret = make_project(tmp_path / "secret-client-repo", block("stage: 5", "step: saved jobs", "state: building"))
    other = make_project(tmp_path / "second-repo", briefs={"wi-a-plan.md": 1_700_000_000.0})
    projects = SimpleNamespace(get=lambda: ProjectsResult((Project("h:1", NAME, str(secret)),
                                                           Project("h:2", "Second", str(other))), None))
    app = make_app()
    app.state.stage_progress._projects = projects  # the route reads app.state.projects's paths; here a fake list
    with TestClient(app) as client:
        response = client.get("/api/stage-progress")
    body = response.json()
    assert response.status_code == 200 and set(body) == {"projects", "reason", "generated_at"} and body["reason"] is None
    assert [(p["id"], p["source"]) for p in body["projects"]] == [("h:1", "progress"), ("h:2", "briefs")]
    assert all(set(p) == STAGE_KEYS for p in body["projects"]) and "path" not in keys_anywhere(body)
    text = response.text
    for path in (secret, other, tmp_path):
        assert str(path) not in text and str(path).replace("\\", "\\\\") not in text and path.name not in text


def test_the_route_by_default_reads_the_projects_list_and_passes_its_reason_on():
    with TestClient(make_app()) as client:  # no agents config: the projects list says "agents off"
        body = client.get("/api/stage-progress").json()
    assert body["projects"] == [] and body["reason"] == "agents off" and body["generated_at"].endswith("Z")


def test_the_answer_is_cached_for_60_seconds():
    reads = []
    projects = SimpleNamespace(get=lambda: reads.append(1) or ProjectsResult((), "no launch repos"))
    clock = [0.0]
    cache = StageProgressCache(projects, mono=lambda: clock[0],
                               now=lambda: datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc))
    assert cache.get() == {"projects": [], "reason": "no launch repos", "generated_at": "2026-11-22T12:00:00Z"}
    clock[0] = 59.9
    cache.get()
    assert len(reads) == 1 and stage_progress.CACHE_TTL_S == 60.0
    clock[0] = 60.0
    cache.get()
    assert len(reads) == 2


def test_build_answer_survives_a_project_that_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(stage_progress, "_docs_dir", lambda project: 1 / 0)
    body = build_answer(ProjectsResult((Project("h:1", NAME, str(tmp_path)),), None))
    assert body["projects"][0]["error"] == ERROR_UNREADABLE and body["projects"][0]["name"] == NAME


# --- this repo and the demo -------------------------------------------------------------------------------------------------

@needs_private_docs
def test_this_repos_own_progress_md_parses():
    values = parse_block((ROOT / "docs" / "progress.md").read_text(encoding="utf-8"))
    assert values is not None and values["stage"] == "5" and re.fullmatch(r"5\.\d+", values["sub-stage"])
    assert values["state"] in stage_progress.STATES and values["step"] and len(values["step"]) <= 80
    assert datetime.strptime(values["updated"], "%Y-%m-%d")


def test_the_demo_repos_have_one_progress_file_and_one_briefs_folder(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    spec = importlib.util.spec_from_file_location("demo_server_wie", ROOT / "tools" / "demo_server.py")
    demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(demo)
    repos = demo.make_demo_repos(tmp_path)
    try:
        body = build_answer(ProjectsResult(tuple(Project(repo_id, name, path) for repo_id, path, name in repos), None))
        first, second = body["projects"]
        assert (first["source"], first["stage"], first["sub_stage"], first["state"]) == ("progress", "5", "5.2", "building")
        assert first["strip"] == {"brief": True, "report": False, "review": False}
        assert (second["source"], second["state"]) == ("briefs", "built")
        assert second["strip"] == {"brief": True, "report": True, "review": False}
        assert [first["step"], second["step"]] == list(demo.DEMO_STEP_NAMES)
        assert all(len(name) >= 10 for name in demo.DEMO_STEP_NAMES) and str(tmp_path) not in json.dumps(body)
        status = safe_git.run(repos[0][1], ["status", "--porcelain"]).text()  # the docs stay out of the git card's counts
        assert status.splitlines() == [" M src/app.txt", "?? notes.txt"]
    finally:
        demo.remove_tree(tmp_path / "mission-control")
        demo.remove_tree(tmp_path / "website")
