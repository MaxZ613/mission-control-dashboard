"""wi-j1: telling "not set up" apart from broken, for Stage progress (core/stage_progress.py) and Build and test health
(core/test_health.py), and the two routes' shapes.

Each case is built in a temp project under tmp_path and gives its exact fixed values; the real launch settings are never
read. No answer holds a project's path."""

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers import ROOT, make_app
from test_test_health import approved

from core import safe_git, stage_progress
from core import test_health as th
from core.projects_list import Project, ProjectsResult
from tools import test_record_pytest as record

pytestmark = pytest.mark.timeout(180)  # temp folders and a TestClient: process starts on this PC sometimes stall

NOW = datetime(2026, 11, 23, 12, 0, 0, tzinfo=timezone.utc)
NAME = "Secret Client Project"
BLOCK = "# Progress\n\n```progress\nstage: 5\nstep: a step\nstate: building\n```\n"
NO_BLOCK = "# Progress\n\nThe planner forgot the block.\n\n```text\nstage: 5\n```\n"


@pytest.fixture(autouse=True)
def no_git(monkeypatch):
    """No git here: brief dates come from mtimes, and nothing waits on a process start."""
    monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: safe_git.GitAnswer(
        False, reason=safe_git.REASON_GIT_MISSING))


def entry(path: Path) -> dict:
    return stage_progress.project_progress("h:0123456789abcdef", NAME, str(path))


def docs(root: Path, progress: str | None = None, briefs: tuple[str, ...] = ()) -> Path:
    (root / "docs").mkdir(parents=True)
    if progress is not None:
        (root / "docs" / "progress.md").write_text(progress, encoding="utf-8")
    if briefs:
        (root / "docs" / "briefs").mkdir()
        for name in briefs:
            (root / "docs" / "briefs" / name).write_bytes(b"# a brief\n")
    return root


def junction(link: Path, target: Path) -> bool:
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    except (ImportError, AttributeError, OSError):
        return False
    return os.path.lexists(link)


def as_file(root: Path) -> Path:
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_bytes(b"not a folder")
    return root


def docs_as_file(root: Path) -> Path:
    root.mkdir(parents=True)
    (root / "docs").write_bytes(b"a file named docs")
    return root


def progress_as_folder(root: Path) -> Path:
    (root / "docs" / "progress.md").mkdir(parents=True)
    return root


# (error, source, progress_file) for each case: the card's words depend on exactly these
STAGE_CASES = [
    ("no folder", lambda root: root, ("no project", "none", None)),
    ("the path is a file", as_file, ("no project", "none", None)),
    ("a folder without docs", lambda root: (root.mkdir(), root)[1], ("no docs", "none", "missing")),
    ("docs is a file", docs_as_file, ("docs refused", "none", None)),
    ("an empty docs folder", lambda root: docs(root), (None, "none", "missing")),
    ("progress.md without a block, no briefs", lambda root: docs(root, NO_BLOCK), ("no block", "none", "no block")),
    ("progress.md without a block, with briefs", lambda root: docs(root, NO_BLOCK, ("wi-a-plan.md",)),
     (None, "briefs", "no block")),
    ("progress.md is a folder, no briefs", progress_as_folder, ("progress refused", "none", "refused")),
    ("progress.md is a folder, with briefs",
     lambda root: (progress_as_folder(root), (root / "docs" / "briefs").mkdir(),
                   (root / "docs" / "briefs" / "wi-b-plan.md").write_bytes(b"#"), root)[-1],
     (None, "briefs", "refused")),
    ("briefs only", lambda root: docs(root, None, ("wi-c-plan.md",)), (None, "briefs", "missing")),
    ("a valid block", lambda root: docs(root, BLOCK), (None, "progress", "ok")),
    ("a valid block and briefs", lambda root: docs(root, BLOCK, ("wi-d-plan.md",)), (None, "progress", "ok")),
]


@pytest.mark.parametrize("build, expected", [case[1:] for case in STAGE_CASES], ids=[case[0] for case in STAGE_CASES])
def test_each_stage_progress_case_has_its_own_fixed_values(tmp_path, build, expected):
    found = entry(build(tmp_path / "p"))
    assert (found["error"], found["source"], found["progress_file"]) == expected
    assert found["error"] in (None, *stage_progress.ERRORS)
    assert found["progress_file"] in (None, *stage_progress.PROGRESS_FILES)
    if found["source"] == "none":  # nothing else leaks into a case with no source
        assert (found["stage"], found["step"], found["state"], found["strip"]) == (None, None, None, None)


def test_a_docs_junction_is_refused_not_unset(tmp_path):
    outside = docs(tmp_path / "outside", BLOCK)
    project = tmp_path / "p"
    project.mkdir()
    if not junction(project / "docs", outside / "docs"):
        pytest.skip("directory junctions are not available here")
    assert (entry(project)["error"], entry(project)["progress_file"]) == ("docs refused", None)


@pytest.mark.machine_dependent("a junction made by a non-admin user cannot be followed in the spare PC's ssh session (Windows error 448)")
def test_a_progress_md_leading_out_of_docs_is_refused_not_missing(tmp_path):
    """A junction named progress.md (a file symlink needs a privilege here; a junction does not) leads out of docs."""
    outside = tmp_path / "outside"
    outside.mkdir()
    project = docs(tmp_path / "p")
    if not junction(project / "docs" / "progress.md", outside):
        pytest.skip("directory junctions are not available here")
    found = entry(project)
    assert (found["error"], found["source"], found["progress_file"]) == ("progress refused", "none", "refused")


@pytest.mark.machine_dependent("a junction made by a non-admin user cannot be followed in the spare PC's ssh session (Windows error 448)")
def test_a_dangling_link_named_progress_md_is_refused_not_missing(tmp_path):
    """(review J1-R3) a junction named progress.md whose target is gone: there, but leads nowhere."""
    target = tmp_path / "gone"
    target.mkdir()
    project = docs(tmp_path / "p")
    if not junction(project / "docs" / "progress.md", target):
        pytest.skip("directory junctions are not available here")
    target.rmdir()
    found = entry(project)
    assert (found["error"], found["source"], found["progress_file"]) == ("progress refused", "none", "refused")


@pytest.mark.parametrize("path", ["", ".", "relative/folder"], ids=["empty", "dot", "relative"])
def test_an_empty_or_relative_path_is_no_project_never_the_servers_folder(path):
    """(review J1-R6) Path("") is ".": it must not read the server's own working folder."""
    found = stage_progress.project_progress("h:1", NAME, path)
    assert (found["error"], found["progress_file"]) == ("no project", None)


def test_an_unlistable_docs_logs_only_the_exception_type(tmp_path, monkeypatch, caplog):
    """(review J1-R4) the unreadable case keeps its log line, naming only the exception type."""
    project = docs(tmp_path / NAME, BLOCK)
    real_scandir = os.scandir
    monkeypatch.setattr(stage_progress.os, "scandir", lambda p=".": (_ for _ in ()).throw(PermissionError(str(p)))
                        if Path(p) == project / "docs" else real_scandir(p))
    with caplog.at_level("DEBUG"):
        assert entry(project)["error"] == "unreadable"
    assert "PermissionError" in caplog.text and NAME not in caplog.text and str(tmp_path) not in caplog.text


def test_the_frontend_schema_lists_the_same_fixed_values():
    """(review J1-R1) frontend/src/api/schemas.ts and the backend tuples stay one list: a value added on one side only
    would make the whole answer fail to parse (Stage progress, Build and test health and the Overnight report)."""
    schemas = ROOT / "frontend" / "src" / "api" / "schemas.ts"
    if not schemas.exists():
        pytest.skip("no frontend in this copy (tools/mutation_check.py copies code and tests only)")
    text = schemas.read_text(encoding="utf-8")

    def const(name: str) -> tuple[str, ...]:
        match = re.search(rf"export const {name} = \[(.*?)\] as const;", text, re.DOTALL)
        assert match is not None, name
        return tuple(re.findall(r'"([^"]*)"', match.group(1)))

    assert const("STAGE_ERRORS") == stage_progress.ERRORS
    assert const("PROGRESS_FILES") == stage_progress.PROGRESS_FILES
    assert const("TEST_ERRORS") == th.ERRORS


def test_a_docs_symlink_is_refused_not_unset(tmp_path):
    outside = docs(tmp_path / "outside", BLOCK)
    project = tmp_path / "p"
    project.mkdir()
    try:
        os.symlink(outside / "docs", project / "docs", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks need a privilege on this machine (Developer Mode off): the junction test covers folders")
    assert entry(project)["error"] == "docs refused"


def test_a_docs_folder_resolving_outside_the_project_is_refused(tmp_path, monkeypatch):
    project = docs(tmp_path / "p", BLOCK)
    real_resolve = Path.resolve

    def resolve(self, strict=False):  # a mismatched path (a mount point or a case-folded alias): docs is elsewhere
        if self.name == "docs":
            return real_resolve(tmp_path, strict=strict) / "elsewhere" / "docs"
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert (entry(project)["error"], entry(project)["source"]) == ("docs refused", "none")


def test_a_docs_folder_that_cannot_be_listed_is_unreadable(tmp_path, monkeypatch):
    project = docs(tmp_path / "p", BLOCK)
    real_scandir = os.scandir

    def scandir(path="."):
        if Path(path) == project / "docs":
            raise PermissionError("denied: " + str(path))
        return real_scandir(path)

    monkeypatch.setattr(stage_progress.os, "scandir", scandir)
    found = entry(project)
    assert (found["error"], found["source"], found["progress_file"]) == ("unreadable", "none", None)


def test_a_docs_entry_that_cannot_be_looked_at_is_unreadable_not_unset(tmp_path, monkeypatch):
    project = docs(tmp_path / "p", BLOCK)
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        if Path(path) == project / "docs":
            raise PermissionError("denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(stage_progress.os, "lstat", lstat)
    assert entry(project)["error"] == "unreadable"


def test_the_stage_progress_contract_tuples():
    assert stage_progress.ERRORS == ("unreadable", "no docs", "no project", "docs refused", "no block",
                                     "progress refused")
    assert stage_progress.PROGRESS_FILES == ("ok", "missing", "no block", "refused")


# --- test health ------------------------------------------------------------------------------------------------------------

def write_record(folder: Path, lines: list[dict] | None) -> None:
    (folder / ".mc").mkdir(parents=True, exist_ok=True)
    data = b"" if not lines else b"".join(record.build_line(line) for line in lines)
    (folder / ".mc" / "test-runs.jsonl").write_bytes(data)


RUN = "00000000-0000-4000-8000-000000000001"
VALID = [{"v": 1, "suite": "pytest", "run": RUN, "event": "start", "started_at": "2026-11-23T11:00:00Z"},
         {"v": 1, "suite": "pytest", "run": RUN, "event": "end", "started_at": "2026-11-23T11:00:00Z", "duration_s": 3.0,
          "passed": 5, "failed": 0, "errors": 0, "skipped": 0, "exit": 0, "cut_short": False, "commit": None,
          "dirty": None, "failed_ids": []}]


def unreadable(folder: Path) -> Path:
    (folder / ".mc" / "test-runs.jsonl").mkdir(parents=True)  # a folder where the file should be: opening it fails
    return folder


# (error, present, recorded) for each case
HEALTH_CASES = [
    ("no folder", lambda folder: folder, ("no project", False, False)),
    ("the path is a file", as_file, ("no project", False, False)),
    ("no record", lambda folder: (folder.mkdir(), folder)[1], (None, False, False)),
    ("an empty record", lambda folder: (write_record(folder, None), folder)[1], (None, True, False)),
    ("a valid record", lambda folder: (write_record(folder, VALID), folder)[1], (None, True, True)),
    ("an unreadable record", unreadable, ("unreadable", True, False)),
]


@pytest.mark.parametrize("build, expected", [case[1:] for case in HEALTH_CASES], ids=[case[0] for case in HEALTH_CASES])
def test_each_test_health_case_has_its_own_fixed_values(tmp_path, build, expected):
    folder = build(tmp_path / "p")
    asked = []
    health = th.TestHealth(lambda: ProjectsResult((Project("h:1", NAME, str(folder)),), None), clock=lambda: NOW,
                           folder=lambda path: asked.append(path) or Path(path))
    project = health.get()["projects"][0]
    assert (project["error"], project["present"], project["recorded"]) == expected
    assert project["error"] in (None, *th.ERRORS)
    if expected[0] == "no project":
        assert asked == []  # a missing folder is never looked up (no git question about it)


@pytest.mark.parametrize("path", ["", ".", "relative/folder"], ids=["empty", "dot", "relative"])
def test_test_health_an_empty_or_relative_path_is_no_project_never_the_servers_record(path, tmp_path, monkeypatch):
    """(R-J1-4) "." would resolve against the server's working folder and show its own record under this name."""
    write_record(tmp_path, VALID)  # a record in the working folder, which a relative path would find
    (tmp_path / "relative" / "folder").mkdir(parents=True)
    write_record(tmp_path / "relative" / "folder", VALID)
    monkeypatch.chdir(tmp_path)
    asked = []
    health = th.TestHealth(lambda: ProjectsResult((Project("h:1", NAME, path),), None), clock=lambda: NOW,
                           folder=lambda p: asked.append(p) or Path(p))
    project = health.get()["projects"][0]
    assert (project["error"], project["present"], project["recorded"]) == ("no project", False, False)
    assert asked == []


def test_an_empty_record_has_no_bad_lines_and_no_suites(tmp_path):
    write_record(tmp_path, None)
    answer = th.read_record(tmp_path, NOW)
    assert answer == {"suites": {"pytest": None, "vitest": None, "playwright": None}, "recorded": False,
                      "present": True, "bad_lines": 0, "error": None}


def test_the_test_health_contract_tuple():
    assert th.ERRORS == ("unreadable", "no project")


# --- the routes -------------------------------------------------------------------------------------------------------------

STAGE_KEYS = {"id", "name", "source", "stage", "sub_stage", "step", "state", "updated", "strip", "truncated", "error",
              "progress_file"}
HEALTH_KEYS = {"id", "name", "suites", "recorded", "present", "bad_lines", "error"}


def test_both_routes_answer_the_new_fields_for_every_case_and_never_a_path(tmp_path):
    missing = tmp_path / "secret-missing-folder"
    unset = tmp_path / "secret-unset-folder"
    unset.mkdir()
    broken = docs(tmp_path / "secret-broken-folder", NO_BLOCK)
    write_record(broken, None)
    repos = [("h:0000000000000001", str(missing), "Missing"), ("h:0000000000000002", str(unset), "Unset"),
             ("h:0000000000000003", str(broken), "Broken")]
    app = make_app(projects_loader=lambda: approved(*repos), projects_verify=lambda: True, clock=lambda: NOW)
    with TestClient(app) as client:
        stages = client.get("/api/stage-progress")
        health = client.get("/api/test-health")
    assert stages.status_code == health.status_code == 200
    stage_body, health_body = stages.json(), health.json()
    assert all(set(p) == STAGE_KEYS for p in stage_body["projects"])
    assert all(set(p) == HEALTH_KEYS for p in health_body["projects"])
    by_name = {p["name"]: (p["error"], p["progress_file"]) for p in stage_body["projects"]}
    assert by_name == {"Missing": ("no project", None), "Unset": ("no docs", "missing"),
                       "Broken": ("no block", "no block")}
    by_name = {p["name"]: (p["error"], p["present"]) for p in health_body["projects"]}
    assert by_name == {"Missing": ("no project", False), "Unset": (None, False), "Broken": (None, True)}
    text = stages.text + health.text
    for path in (missing, unset, broken, tmp_path):
        assert path.name not in text and str(path).replace("\\", "\\\\") not in text
    assert "secret" not in json.dumps([stage_body, health_body]).lower()


def test_the_conventions_doc_names_every_fixed_value():
    """The doc (sections 1 and 2) is where another repo's agent learns these values: it names each one."""
    doc = ROOT / "docs" / "dashboard-conventions.md"
    if not doc.exists():
        pytest.skip("no docs in this copy (tools/mutation_check.py copies code and tests only)")
    text = doc.read_text(encoding="utf-8").replace("\r\n", "\n")
    sections = re.split(r"^## ", text, flags=re.MULTILINE)
    one = next(part for part in sections if part.startswith("1. "))
    two = next(part for part in sections if part.startswith("2. "))
    # (review J1-R8) each value quoted as the answer has it, in its own section (not a word that happens to appear)
    for value in (*stage_progress.ERRORS, *stage_progress.PROGRESS_FILES):
        assert f'"{value}"' in one, value
    for value in th.ERRORS:
        assert f'"{value}"' in two, value
    assert "`progress_file`" in one and "`present`" in two
