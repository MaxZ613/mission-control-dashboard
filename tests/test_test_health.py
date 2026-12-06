"""wi-d: the test-run record's reader (core/test_health.py), GET /api/test-health and the demo server's fixture records."""

import json
import shutil
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import children
import pytest
from fastapi.testclient import TestClient
from helpers import make_app

from core import safe_git
from core import test_health as th
from core.agents import launcher
from core.projects_list import Project, ProjectsResult
from tools import demo_server as demo
from tools import test_record_pytest as record

pytestmark = pytest.mark.timeout(180)

NOW = datetime(2026, 11, 22, 12, 0, 0, tzinfo=timezone.utc)
C1, C2 = "a" * 40, "b" * 40
SECRET_LINE = "SE" "CRET-LINE-TEXT-77e1"


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class Record:
    """Builds a record file in `folder/.mc/` with the writers' own line builder."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.lines: list[bytes] = []
        self.n = 0

    def start(self, suite="pytest", ago=timedelta(minutes=10), run=None) -> str:
        self.n += 1
        run = run or f"00000000-0000-4000-8000-{self.n:012d}"
        self.lines.append(record.build_line({"v": 1, "suite": suite, "run": run, "event": "start",
                                             "started_at": iso(NOW - ago)}))
        return run

    def run(self, suite="pytest", ago=timedelta(minutes=10), duration=60.0, passed=10, failed=0, errors=0, skipped=0,
            code=None, cut=False, commit=C1, ids=(), with_start=True, dirty=False, flaky=None):
        """`dirty="absent"` leaves the field out (a line written before it existed)."""
        run = self.start(suite, ago) if with_start else f"00000000-0000-4000-9000-{self.n:012d}"
        entry = {
            "v": 1, "suite": suite, "run": run, "event": "end", "started_at": iso(NOW - ago), "duration_s": duration,
            "passed": passed, "failed": failed, "errors": errors, "skipped": skipped,
            "exit": (1 if failed or errors else 0) if code is None else code, "cut_short": cut, "commit": commit,
            "dirty": dirty, "failed_ids": list(ids)}
        if dirty == "absent":
            del entry["dirty"]
        if flaky is not None:
            entry["flaky_ids"] = list(flaky)
        self.lines.append(record.build_line(entry))
        return run

    def raw(self, data: bytes):
        self.lines.append(data if data.endswith(b"\n") else data + b"\n")

    def write(self) -> Path:
        (self.folder / ".mc").mkdir(parents=True, exist_ok=True)
        path = self.folder / ".mc" / "test-runs.jsonl"
        path.write_bytes(b"".join(self.lines))
        return path

    def read(self) -> dict:
        self.write()
        return th.read_record(self.folder, NOW)


@pytest.fixture
def rec(tmp_path):
    return Record(tmp_path / "project")


def test_the_last_run_per_suite_with_counts_duration_and_finished_at(rec):
    rec.run("pytest", ago=timedelta(days=1), passed=5)
    rec.run("pytest", ago=timedelta(minutes=30), duration=90.5, passed=412, failed=3, skipped=2, ids=("t::a",))
    rec.run("vitest", ago=timedelta(hours=1), passed=1995)
    answer = rec.read()
    assert answer["recorded"] is True and answer["bad_lines"] == 0 and answer["error"] is None
    pytest_ = answer["suites"]["pytest"]
    assert pytest_["last"] == {"started_at": "2026-11-22T11:30:00Z", "finished_at": "2026-11-22T11:31:30Z",
                               "duration_s": 90.5, "passed": 412, "failed": 3, "errors": 0, "skipped": 2, "exit": 1,
                               "cut_short": False}
    assert (pytest_["runs_7d"], pytest_["cut_short_7d"], pytest_["running"]) == (2, 0, None)
    assert answer["suites"]["vitest"]["last"]["passed"] == 1995
    assert answer["suites"]["playwright"] is None


def test_runs_older_than_a_week_are_not_counted_in_the_week(rec):
    rec.run(ago=timedelta(days=8))
    rec.run(ago=timedelta(days=8), cut=True, code=2)
    rec.run(ago=timedelta(days=6), cut=True, code=2)
    suite = rec.read()["suites"]["pytest"]
    assert (suite["runs_7d"], suite["cut_short_7d"]) == (1, 1) and suite["last"]["cut_short"] is True


def test_flaky_is_a_test_that_failed_and_passed_on_the_same_commit(rec):
    rec.run(commit=C1, failed=1, passed=9, ids=("t::flaky", "t::always"))
    rec.run(commit=C1, failed=1, passed=9, ids=("t::always",))
    rec.run(commit=C2, failed=1, passed=9, ids=("t::other_commit",))  # failed on C2 ...
    rec.run(commit=C1, passed=10)  # ... passed only on C1: not flaky
    rec.run(commit=None, failed=1, passed=9, ids=("t::no_commit",))
    rec.run(commit=None, passed=10)
    assert rec.read()["suites"]["pytest"]["flaky"] == ["t::always", "t::flaky"]


def test_a_subset_rerun_or_a_cut_short_run_is_not_a_pass(rec):
    rec.run(commit=C1, passed=99, failed=1, ids=("t::slow",))
    rec.run(commit=C1, passed=3)  # ran 3 tests: says nothing about t::slow
    rec.run(commit=C1, passed=50, cut=True, code=2)  # cut short: neither
    assert rec.read()["suites"]["pytest"]["flaky"] == []
    rec.run(commit=C2, passed=9, failed=1, ids=("t::capped",))
    rec.run(commit=C2, passed=40, failed=60, ids=[f"t::n{n}" for n in range(50)])  # 60 failed, 50 ids kept (review R3)
    assert rec.read()["suites"]["pytest"]["flaky"] == []  # t::capped may be among the 10 ids it could not keep


def test_flaky_counts_only_runs_with_a_clean_working_tree(rec):
    rec.run(commit=C1, failed=1, passed=9, ids=("t::fixed_by_an_edit",))
    rec.run(commit=C1, passed=10, dirty=True)  # passed after an uncommitted fix: not flaky
    rec.run(commit=C1, passed=10, dirty=None)  # git could not say: not counted
    rec.run(commit=C1, passed=10, dirty="absent")  # an old line without the field: not counted
    assert rec.read()["suites"]["pytest"]["flaky"] == []
    rec.run(commit=C2, failed=1, passed=9, ids=("t::edited_then_failed",), dirty=True)
    rec.run(commit=C2, passed=10)  # clean pass, but the failure had uncommitted edits: not flaky
    assert rec.read()["suites"]["pytest"]["flaky"] == []
    rec.run(commit=C1, passed=10)  # a clean pass on C1: now the clean failure above is flaky
    assert rec.read()["suites"]["pytest"]["flaky"] == ["t::fixed_by_an_edit"]


def test_a_run_s_own_flaky_ids_are_flaky_whatever_the_tree(rec):
    rec.run("playwright", commit=None, passed=10, dirty=None, flaky=("a.spec.ts > retried",))
    rec.run("playwright", commit=None, passed=10, dirty="absent")
    suite = rec.read()["suites"]["playwright"]
    assert suite["flaky"] == ["a.spec.ts > retried"]
    rec.raw(b'{"v":1,"suite":"pytest","run":"r9","event":"end","started_at":"2026-11-22T11:00:00Z","duration_s":1,'
            b'"passed":1,"failed":0,"errors":0,"skipped":0,"exit":0,"cut_short":false,"commit":null,"dirty":"yes"}')
    assert rec.read()["bad_lines"] == 1  # dirty must be true, false or null


def test_flaky_looks_at_the_last_20_runs_and_lists_at_most_20_ids(rec):
    rec.run(commit=C1, failed=1, passed=9, ids=("t::old",))
    for _ in range(20):
        rec.run(commit=C1, passed=10)
    assert rec.read()["suites"]["pytest"]["flaky"] == []  # its failure is 21 runs back
    many = Record(rec.folder.parent / "many")
    many.run(commit=C1, failed=30, passed=0, ids=[f"t::n{n}" for n in range(30)])
    many.run(commit=C1, passed=30)
    assert len(many.read()["suites"]["pytest"]["flaky"]) == 20


def test_a_start_with_no_end_is_running_for_two_hours_then_cut_short(rec):
    rec.run(ago=timedelta(days=1))
    rec.start(ago=timedelta(minutes=119))
    suite = rec.read()["suites"]["pytest"]
    assert suite["running"] == {"started_at": iso(NOW - timedelta(minutes=119))}
    assert suite["runs_7d"] == 1 and suite["last"]["cut_short"] is False  # running is not over yet
    stale = Record(rec.folder.parent / "stale")
    stale.run(ago=timedelta(days=1))
    stale.start(ago=timedelta(hours=2, seconds=1))
    suite = stale.read()["suites"]["pytest"]
    assert suite["running"] is None and suite["cut_short_7d"] == 1
    assert suite["last"] == {"started_at": iso(NOW - timedelta(hours=2, seconds=1)), "finished_at": None, "duration_s": None,
                             "passed": None, "failed": None, "errors": None, "skipped": None, "exit": None,
                             "cut_short": True}


def test_a_start_with_no_end_is_cut_short_once_a_newer_run_of_the_suite_started(rec):
    rec.start(ago=timedelta(minutes=20))  # killed outright
    rec.run(ago=timedelta(minutes=10))
    rec.start("vitest", ago=timedelta(minutes=5))  # another suite: does not end pytest's
    answer = rec.read()["suites"]
    assert answer["pytest"]["cut_short_7d"] == 1 and answer["pytest"]["running"] is None
    assert answer["pytest"]["last"]["cut_short"] is False  # the newer run finished last
    assert answer["vitest"]["running"] is not None and answer["vitest"]["last"] is None


def test_bad_lines_are_skipped_counted_and_never_echoed(rec):
    rec.run(passed=7)
    for bad in (b"not json " + SECRET_LINE.encode(), json.dumps({"v": 2, "note": SECRET_LINE}).encode(),
                json.dumps([SECRET_LINE]).encode(), b"\xff\xfe" + SECRET_LINE.encode(),
                json.dumps({"v": 1, "suite": "jest", "run": "r1", "event": "end"}).encode(),
                json.dumps({"v": 1, "suite": "pytest", "run": "r 1", "event": "start", "started_at": iso(NOW)}).encode(),
                json.dumps({"v": 1, "suite": "pytest", "run": "r2", "event": "end", "started_at": iso(NOW),
                            "passed": True, "failed": 0, "errors": 0, "skipped": 0, "duration_s": 1, "exit": 0,
                            "cut_short": False, "commit": None}).encode(),
                json.dumps({"v": 1, "suite": "pytest", "run": "r3", "event": "end", "started_at": iso(NOW),
                            "passed": 1, "failed": 0, "errors": 0, "skipped": 0, "duration_s": 1, "exit": 0,
                            "cut_short": False, "commit": SECRET_LINE}).encode()):
        rec.raw(bad)
    rec.raw(b"   ")
    answer = rec.read()
    assert answer["bad_lines"] == 8 and answer["suites"]["pytest"]["last"]["passed"] == 7
    assert SECRET_LINE not in json.dumps(answer)


def test_a_line_over_the_size_limit_is_a_bad_line(rec):
    rec.run(passed=1)
    rec.raw(json.dumps({"v": 1, "suite": "pytest", "run": "big", "event": "start", "started_at": iso(NOW),
                        "pad": "x" * th.MAX_LINE_BYTES}).encode())
    answer = rec.read()
    assert answer["bad_lines"] == 1 and answer["suites"]["pytest"]["running"] is None


def test_a_huge_record_is_read_from_the_end(rec, monkeypatch):
    rec.run(passed=1)
    path = rec.write()
    with open(path, "r+b") as handle:  # 5 MB of junk with no line break, then the recent lines
        old = handle.read()
        handle.seek(0)
        handle.write(b"x" * (5 * 1024 * 1024) + b"\n" + old)
    for n in range(250):
        rec.lines = []
        rec.run(ago=timedelta(minutes=300 - n), passed=n)
        with open(path, "ab") as handle:
            handle.write(b"".join(rec.lines))
    read = []
    real_open = open

    class Counting:
        def __init__(self, *args, **kwargs):
            self.handle = real_open(*args, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

        def seek(self, *args):
            return self.handle.seek(*args)

        def tell(self):
            return self.handle.tell()

        def read(self, size=-1):
            read.append(size)
            return self.handle.read(size)

    monkeypatch.setattr(th, "open", Counting, raising=False)
    answer = th.read_record(rec.folder, NOW)
    assert read == [th.TAIL_LINES * (th.MAX_LINE_BYTES + 1)]  # one bounded read from the end, never the whole file
    assert answer["bad_lines"] == 0 and answer["suites"]["pytest"]["last"]["passed"] == 249
    assert answer["suites"]["pytest"]["runs_7d"] == 100  # 200 lines: the last 100 runs


def test_no_record_and_an_unreadable_record(rec):
    assert th.read_record(rec.folder, NOW) == {"suites": {"pytest": None, "vitest": None, "playwright": None},
                                               "recorded": False, "present": False, "bad_lines": 0, "error": None}
    (rec.folder / ".mc" / "test-runs.jsonl").mkdir(parents=True)  # a folder where the file should be
    assert th.read_record(rec.folder, NOW)["error"] == "unreadable"


def fixed_projects(*projects, reason=None):
    result = ProjectsResult(tuple(projects), reason if not projects else None)
    return lambda: result


def test_the_answer_has_ids_names_and_suites_never_a_path_or_a_commit(tmp_path):
    folder = tmp_path / "SECRETPATHFOLDER"
    rec = Record(folder)
    rec.run(commit="c" * 40, failed=1, ids=("tests/test_x.py::test_y",))
    rec.run(commit="c" * 40, passed=11)  # so the id is served, as flaky
    rec.write()
    health = th.TestHealth(fixed_projects(Project("h:0123456789abcdef", "Secret Project", str(folder))),
                           clock=lambda: NOW, folder=Path)
    answer = health.get()
    assert [p["id"] for p in answer["projects"]] == ["h:0123456789abcdef"] and answer["available"] is True
    assert answer["generated_at"] == "2026-11-22T12:00:00Z" and answer["reason"] is None
    assert set(answer["projects"][0]) == {"id", "name", "suites", "recorded", "present", "bad_lines", "error"}
    text = json.dumps(answer)
    assert "SECRETPATHFOLDER" not in text and str(tmp_path).replace("\\", "\\\\") not in text and "c" * 40 not in text
    assert "tests/test_x.py::test_y" in text  # test ids are code names: shown at every level


def test_no_projects_passes_the_projects_reason_through():
    answer = th.TestHealth(fixed_projects(reason="unverified"), clock=lambda: NOW).get()
    assert (answer["projects"], answer["available"], answer["reason"]) == ([], False, "unverified")


def test_the_answer_is_cached_for_15_seconds_and_the_folder_for_5_minutes(tmp_path):
    rec = Record(tmp_path / "p")
    rec.run(passed=1)
    rec.write()
    mono = [0.0]
    folders = []
    health = th.TestHealth(fixed_projects(Project("h:1", "P", str(rec.folder))), clock=lambda: NOW,
                           mono=lambda: mono[0], folder=lambda path: folders.append(path) or Path(path))
    first = health.get()
    rec.lines = []
    rec.run(passed=2)
    rec.write()
    mono[0] = 14.9
    assert health.get() is first
    mono[0] = 15.0
    assert health.get()["projects"][0]["suites"]["pytest"]["last"]["passed"] == 2
    assert len(folders) == 1
    mono[0] = 15.0 + th.ROOT_TTL_S
    health.get()
    assert len(folders) == 2


def test_a_failing_folder_lookup_or_projects_read_never_raises(tmp_path):
    def boom(_path):
        raise RuntimeError(str(tmp_path))

    (tmp_path / "somewhere").mkdir()  # the folder exists, so the lookup runs (wi-j1: a missing one is "no project")
    health = th.TestHealth(fixed_projects(Project("h:1", "P", str(tmp_path / "somewhere"))), clock=lambda: NOW,
                           folder=boom)
    assert health.get()["projects"][0]["recorded"] is False

    def broken():
        raise RuntimeError("no")

    assert th.TestHealth(broken, clock=lambda: NOW).get()["reason"] == "unreadable"


def git(repo: Path, *args):
    env = {**safe_git.build_env(), "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
    children.run(["git", "-c", "user.name=Test", "-c", "user.email=test@localhost.invalid", "-C", str(repo), *args],
                 env=env, check=True, capture_output=True, timeout=60)


def test_the_record_folder_of_a_worktree_is_the_main_checkout(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    monkeypatch.setattr(safe_git, "GIT_TIMEOUT_S", 10.0)
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "-q", "-b", "main")
    (main / "a.txt").write_text("a\n", encoding="utf-8")
    git(main, "add", "a.txt")
    git(main, "commit", "-q", "-m", "first")
    git(main, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    assert th.record_folder(str(tmp_path / "side")).resolve() == main.resolve()
    assert th.record_folder(str(main)).resolve() == main.resolve()
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setattr(safe_git, "run", lambda repo, args, timeout=None: safe_git.GitAnswer(False, reason="not a repo"))
    assert th.record_folder(str(plain)) == plain


def approved(*repos):
    plain = launcher.LaunchSettings(repos=tuple(launcher.Repo(*repo) for repo in repos), status="file")
    doc = launcher.approval_doc(plain)
    return replace(plain, approved=launcher.Approval(doc, launcher.doc_sha256(doc), "00000000-0000-4000-8000-000000000000",
                                                      "a" * 32, "c2lnbmF0dXJl"))


def test_the_route_serves_the_records_of_the_approved_projects(tmp_path):
    folder = tmp_path / "repo-folder"
    rec = Record(folder)
    rec.run("playwright", failed=2, passed=30, ids=("e2e/a.spec.ts > one", "e2e/b.spec.ts > two"))
    rec.write()
    loader = lambda: approved(("h:0123456789abcdef", str(folder), "Route Project"))  # noqa: E731
    with TestClient(make_app(projects_loader=loader, projects_verify=lambda: True, clock=lambda: NOW)) as client:
        response = client.get("/api/test-health")
    assert response.status_code == 200
    body = response.json()
    assert [p["name"] for p in body["projects"]] == ["Route Project"]
    assert body["projects"][0]["suites"]["playwright"]["last"]["failed"] == 2
    assert "repo-folder" not in response.text


def test_the_demo_repos_carry_one_green_project_with_a_flaky_test_and_one_with_failures(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    app = demo.build_app("ok", tmp_path, start_refresher=False, allowed_hosts={"testserver", "127.0.0.1"})
    with TestClient(app) as client:
        body = client.get("/api/test-health").json()
    first, second = body["projects"]
    assert (first["name"], second["name"]) == ("Mission Control (demo)", "Website (demo)")
    assert all(first["suites"][s]["last"]["failed"] == 0 and not first["suites"][s]["last"]["cut_short"]
               for s in th.SUITES)
    assert first["suites"]["pytest"]["flaky"] == [demo.DEMO_FLAKY_ID]
    assert second["suites"]["playwright"]["last"]["failed"] == 2
    assert second["suites"]["pytest"]["last"]["cut_short"] is True and second["suites"]["pytest"]["cut_short_7d"] == 1
    assert first["bad_lines"] == second["bad_lines"] == 0
    for folder in ("mission-control", "website"):  # .mc/ is excluded: the git widget's counts do not change
        status = safe_git.run(tmp_path / folder, ["status", "--porcelain"])
        assert status.ok and ".mc" not in status.text()
