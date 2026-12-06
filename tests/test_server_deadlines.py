"""The /api/deadlines routes and the deadlines block of /api/health (all files live under tmp_path)."""

from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from helpers import ROOT, make_app, strict_json

import server

LOCAL_NOW = datetime(2026, 11, 12, 12, 0, 0)  # naive local time, injected through local_clock
ALIVE = "Alive Task | AL | 2026-11-12 09:00 | 2026-11-12 18:00"
EXPIRED = "Expired Task | EX | 2026-11-10 09:00 | 2026-11-12 09:00"
FAR_FUTURE = "Far | f | 2026-11-12 | 9999-12-31 23:30"
ARCHIVE_ENTRY = "[2026-11-11 09:00:00] COMPLETED (100% Score): Old | O | 2026-11-10 08:00 | 2026-11-11 08:00"
PRUNED_LINE = f"[2026-11-12 12:00:00] COMPLETED / PRUNED (>1H POST-DEADLINE): {EXPIRED}\n"


def deadline_app(tmp_path, content=None, archive=None, **kwargs):
    files = tmp_path / "deadlines.txt", tmp_path / "deadlines_archive.txt"
    if content is not None:
        files[0].write_bytes(content.encode())
    if archive is not None:
        files[1].write_bytes(archive.encode())
    kwargs.setdefault("local_clock", lambda: LOCAL_NOW)
    kwargs.setdefault("prune_enabled", False)
    return make_app(deadlines_path=files[0], archive_path=files[1], **kwargs), files


def state(path):
    return (path.read_bytes(), path.stat().st_mtime_ns) if path.exists() else None


def deny_everything_in(monkeypatch, directory):
    real_open = open

    def opener(file, *args, **kwargs):
        if Path(file).parent == directory:
            raise PermissionError("locked")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("core.deadlines.open", opener, raising=False)
    monkeypatch.setattr("core.deadlines.RETRY_DELAY_S", 0)


# --- the routes ---------------------------------------------------------------------------------------------

def test_deadlines_route_returns_the_tasks_hides_expired_ones_and_never_writes(tmp_path):
    app, (path, _) = deadline_app(tmp_path, f"# c\n{EXPIRED}\n{ALIVE}\nbroken line\n")
    before = state(path)
    with TestClient(app) as client:
        response = client.get("/api/deadlines")
    body = strict_json(response)
    assert response.status_code == 200 and set(body) == {"tasks", "skipped_lines", "file_found", "generated_at"}
    assert body["generated_at"] == LOCAL_NOW.astimezone().isoformat()
    assert (body["file_found"], body["skipped_lines"]) == (True, 1)
    (task,) = body["tasks"]
    assert (task["name"], task["state"], task["status"]) == ("Alive Task", "active", "green")
    assert {"id", "alias", "start", "deadline", "completed", "progress", "remaining_seconds",
            "grace_remaining_seconds"} <= set(task)
    assert state(path) == before  # the expired line is hidden, not removed


def test_missing_files_are_200_with_file_found_false(tmp_path):
    app, _ = deadline_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/deadlines").json() == {
            "tasks": [], "skipped_lines": 0, "file_found": False, "generated_at": LOCAL_NOW.astimezone().isoformat(),
        }
        assert client.get("/api/deadlines/archive").json() == {"entries": [], "file_found": False}


def test_archive_route_returns_entries_newest_first(tmp_path):
    app, _ = deadline_app(tmp_path, archive=f"{ARCHIVE_ENTRY}\nnot an entry\n")
    with TestClient(app) as client:
        response = client.get("/api/deadlines/archive")
    body = strict_json(response)
    assert response.status_code == 200 and body["file_found"] is True and len(body["entries"]) == 2
    assert body["entries"][0]["label"] == "COMPLETED (100% Score)"
    assert (body["entries"][1]["raw"], body["entries"][1]["label"]) == ("not an entry", None)


@pytest.mark.parametrize(
    "path, cause",
    [("/api/deadlines", "permission"), ("/api/deadlines/archive", "permission"), ("/api/deadlines", "directory")],
)
def test_unreadable_files_are_503_with_the_documented_body(tmp_path, monkeypatch, path, cause):
    if cause == "directory":
        (tmp_path / "deadlines.txt").mkdir()
        app, _ = deadline_app(tmp_path)
    else:
        app, _ = deadline_app(tmp_path, ALIVE, ARCHIVE_ENTRY)
        deny_everything_in(monkeypatch, tmp_path)
    with TestClient(app) as client:
        response = client.get(path)
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["message"] == "deadlines unreadable" and detail["error"]
    if cause == "permission":
        assert detail["error"] == "permission denied"


@pytest.mark.parametrize("scenario", ["tasks", "archive", "prune"])
def test_out_of_range_dates_never_cause_a_500(tmp_path, scenario):
    if scenario == "archive":
        app, _ = deadline_app(tmp_path, archive="[0001-01-01 00:00:00] L: n | a | 0001-01-01 | 9999-12-31 23:59:59\n")
    else:
        app, _ = deadline_app(tmp_path, f"{FAR_FUTURE}\n{EXPIRED}\n{ALIVE}\n", prune_enabled=scenario == "prune")
    with TestClient(app) as client:
        deadlines = client.get("/api/deadlines")
        archive = client.get("/api/deadlines/archive")
        health = client.get("/api/health")
    assert deadlines.status_code == archive.status_code == health.status_code == 200
    if scenario == "archive":
        assert archive.json()["entries"][0]["start"] is None
    else:
        assert deadlines.json()["skipped_lines"] == 1  # the unusable far-future line is skipped, not a crash
        assert health.json()["deadlines"]["error"] is None
    if scenario == "prune":
        assert (tmp_path / "deadlines.txt").read_text() == f"{FAR_FUTURE}\n{ALIVE}\n"


# --- health ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "setup, expected",
    [
        ("found", {"file_found": True, "prune_enabled": True, "error": None}),
        ("missing", {"file_found": False, "prune_enabled": True, "error": None}),
        ("directory", {"file_found": False, "prune_enabled": True, "error": "IsADirectoryError"}),
        ("boom", {"file_found": False, "prune_enabled": True, "error": "OverflowError"}),
    ],
)
def test_health_reports_the_deadlines_file_and_never_fails(tmp_path, monkeypatch, setup, expected):
    if setup == "directory":
        (tmp_path / "deadlines.txt").mkdir()
    app, _ = deadline_app(tmp_path, ALIVE if setup in ("found", "boom") else None, prune_enabled=True)
    if setup == "boom":
        def boom(*args):
            raise OverflowError("date value out of range")

        monkeypatch.setattr(server, "read_deadlines", boom)
    with TestClient(app) as client:
        response = client.get("/api/health")
    assert response.status_code == 200 and response.json()["status"] == "ok"
    block = response.json()["deadlines"]
    if setup == "directory":  # the exact OS error name differs by platform: any non-empty reason will do
        assert block["file_found"] is False and block["error"]
    else:
        assert block == expected


# --- pruning (off unless asked for) ---------------------------------------------------------------------------

@pytest.mark.parametrize("prune_enabled", [False, True])
def test_pruning_only_writes_when_enabled(tmp_path, prune_enabled):
    app, (path, archive) = deadline_app(tmp_path, f"{EXPIRED}\n{ALIVE}\n", prune_enabled=prune_enabled)
    before = state(path)
    with TestClient(app) as client:
        for _ in range(3):
            body = client.get("/api/deadlines").json()
            client.get("/api/health")
    assert [t["name"] for t in body["tasks"]] == ["Alive Task"]
    if prune_enabled:
        assert path.read_text() == f"{ALIVE}\n" and archive.read_text() == PRUNED_LINE
    else:
        assert state(path) == before and not archive.exists() and not list(tmp_path.glob(".deadlines-*"))


@pytest.mark.parametrize("mode", ["order", "raises", "aborted"])
def test_prune_runs_before_the_read_and_a_failing_prune_never_fails_the_request(tmp_path, monkeypatch, mode):
    app, _ = deadline_app(tmp_path, f"{EXPIRED}\n{ALIVE}\n", prune_enabled=True)
    order = []
    real_prune, real_read = server.prune_expired, server.read_deadlines

    def prune(*args):
        order.append("prune")
        if mode == "raises":
            raise RuntimeError("prune exploded")
        if mode == "aborted":
            return {"pruned": 0, "aborted": "file changed"}
        return real_prune(*args)

    monkeypatch.setattr(server, "prune_expired", prune)
    monkeypatch.setattr(server, "read_deadlines", lambda *a: order.append("read") or real_read(*a))
    with TestClient(app) as client:
        response = client.get("/api/deadlines")
    assert response.status_code == 200 and [t["name"] for t in response.json()["tasks"]] == ["Alive Task"]
    assert order[:2] == ["prune", "read"]


@pytest.mark.parametrize(
    "env, expected",
    [("1", True), (None, False), ("0", False), ("", False), ("true", False), ("yes", False)],
)
def test_the_prune_flag_comes_from_the_environment_only_when_not_given(tmp_path, monkeypatch, env, expected):
    if env is not None:
        monkeypatch.setenv("DASHBOARD_V2_PRUNE", env)
    app, (path, _) = deadline_app(tmp_path, f"{EXPIRED}\n{ALIVE}\n", prune_enabled=None)
    with TestClient(app) as client:
        assert client.get("/api/health").json()["deadlines"]["prune_enabled"] is expected
        client.get("/api/deadlines")
    assert (path.read_text() == f"{ALIVE}\n") is expected


def test_an_explicit_prune_flag_wins_and_the_environment_is_read_only_once(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    monkeypatch.setenv("DASHBOARD_V2_PRUNE", "1")
    content = "\n".join([EXPIRED, ALIVE]) + "\n"
    explicit, (explicit_path, _) = deadline_app(tmp_path / "a", content, prune_enabled=False)
    monkeypatch.delenv("DASHBOARD_V2_PRUNE")
    later, (later_path, _) = deadline_app(tmp_path / "b", content, prune_enabled=None)
    monkeypatch.setenv("DASHBOARD_V2_PRUNE", "1")  # too late for `later`: it already decided
    before = (state(explicit_path), state(later_path))
    with TestClient(explicit) as one, TestClient(later) as two:
        one.get("/api/deadlines")
        two.get("/api/deadlines")
    assert (state(explicit_path), state(later_path)) == before


def test_repeated_aborted_prunes_through_the_api_leave_one_archive_line(tmp_path, monkeypatch):
    app, (path, archive) = deadline_app(tmp_path, f"{EXPIRED}\n{ALIVE}\n", prune_enabled=True)
    monkeypatch.setattr("core.deadlines.RETRY_DELAY_S", 0)

    def denied(src, dst):
        raise PermissionError("locked")

    monkeypatch.setattr("core.deadlines.os.replace", denied)
    with TestClient(app) as client:
        for _ in range(5):
            assert client.get("/api/deadlines").status_code == 200
    assert archive.read_text().splitlines() == [PRUNED_LINE.strip()]
    assert path.read_text() == f"{EXPIRED}\n{ALIVE}\n"  # the file itself was never changed


# --- paths and the clock ---------------------------------------------------------------------------------------

def test_the_routes_use_the_given_paths_never_the_project_files_and_the_default_local_clock(tmp_path, monkeypatch):
    seen = []
    real_read, real_archive = server.read_deadlines, server.read_archive
    monkeypatch.setattr(server, "read_deadlines", lambda p, n: seen.append(p) or real_read(p, n))
    monkeypatch.setattr(server, "read_archive", lambda p: seen.append(p) or real_archive(p))
    app, (path, archive) = deadline_app(tmp_path, ALIVE)
    with TestClient(app) as client:
        client.get("/api/deadlines")
        client.get("/api/deadlines/archive")
        client.get("/api/health")
    assert set(seen) == {path, archive} and not any(p.parent == ROOT for p in seen)
    default_clock = make_app(deadlines_path=tmp_path / "d.txt", archive_path=tmp_path / "a.txt")
    with TestClient(default_clock) as client:
        stamp = client.get("/api/deadlines").json()["generated_at"]
    assert abs((datetime.now().astimezone() - datetime.fromisoformat(stamp)).total_seconds()) < 60


def test_a_prune_that_found_nothing_is_not_logged_above_debug(tmp_path, caplog):
    app, _ = deadline_app(tmp_path, f"{ALIVE}\n", prune_enabled=True)
    with caplog.at_level("DEBUG", logger="server"), TestClient(app) as client:
        assert client.get("/api/deadlines").status_code == 200
    prune_lines = [r for r in caplog.records if "prune" in r.getMessage()]
    assert prune_lines and all(r.levelname == "DEBUG" for r in prune_lines)
