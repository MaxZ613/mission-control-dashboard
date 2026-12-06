"""Marking a deadline complete (and undoing it): core.deadlines.set_task_completed and the two POST routes.

Every test writes to files under tmp_path; nothing resolves the real deadlines.txt. The write path is the first code
in the backend that changes a user file, so it is tested for: byte preservation (line endings, BOM, other encodings,
comments, blank lines, no final newline), atomicity (temp file, no leftovers, retries), concurrency, never logging a
name, and the Origin rule on the routes.
"""

import logging
import os
import threading
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from test_server_deadlines import ALIVE, EXPIRED, LOCAL_NOW, deadline_app, state

import server
from core import deadlines as dl

NOW = LOCAL_NOW
TAURI = "http://tauri.localhost"
A = "Alpha Task | AL | 2026-11-12 09:00 | 2026-11-12 18:00"
B = "Beta Task | BE | 2026-11-12 10:00 | 2026-11-13 18:00"
C = "Gamma Task | GA | 2026-11-12 11:00 | 2026-11-14 18:00"


def ids(path, now=NOW):
    return {t["name"]: t["id"] for t in dl.read_deadlines(path, now)["tasks"]}


def task(path, name, now=NOW):
    return next(t for t in dl.read_deadlines(path, now)["tasks"] if t["name"] == name)


def write(path, text: str | bytes):
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return path


@pytest.fixture
def file(tmp_path):
    return tmp_path / "deadlines.txt"


def leftovers(folder):
    return [p.name for p in folder.iterdir() if p.name.startswith(".deadlines-")]


def fresh_backup(path):
    """(wi-b) A just-made deadlines.txt.bak, so the next change skips the backup and a test sees only the main write."""
    dl.backup_path(path).write_bytes(b"backup")


# --- marking: what changes -------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "line, completed_line",
    [
        (A, A + " | COMPLETED"),  # four fields: the status is appended
        (A + " | ", A + " | COMPLETED"),  # an empty fifth field (the trailing space goes)
        (A + " |", A + " | COMPLETED"),
        (A + " |  | note", A + " | COMPLETED | note"),  # an empty status slot before another column
        (A + "   ", A + " | COMPLETED"),
    ],
)
def test_complete_sets_the_fifth_column_and_nothing_else(file, line, completed_line):
    write(file, f"# head\n{line}\n{B}\n")
    assert dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW) is True
    assert file.read_bytes() == f"# head\n{completed_line}\n{B}\n".encode()
    assert task(file, "Alpha Task")["state"] == "completed" and task(file, "Beta Task")["state"] != "completed"


@pytest.mark.parametrize("flag", ["COMPLETED", "completed", "DONE", "FINISHED", "TRUE", " done "])
def test_completing_a_task_that_already_has_a_flag_writes_nothing(file, flag):
    write(file, f"{A} | {flag}\n{B}\n")
    before = state(file)
    assert dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW) is False
    assert state(file) == before  # not even the modification time moved


@pytest.mark.parametrize(
    "line, plain",
    [
        (A + " | COMPLETED", A),
        (A + " | DONE", A),
        (A + " | done  ", A),
        (A + " | COMPLETED | note", A + " | | note"),  # a column follows: the slot is emptied, "note" keeps its place
    ],
)
def test_uncomplete_removes_the_status_field(file, line, plain):
    write(file, f"{B}\n{line}\n")
    assert dl.set_task_completed(file, ids(file)["Alpha Task"], False, NOW) is True
    assert file.read_bytes() == f"{B}\n{plain}\n".encode()
    assert task(file, "Alpha Task")["state"] != "completed"


@pytest.mark.parametrize("tail", ["", " | PENDING", " | note-like text", " |"])
def test_uncomplete_of_a_task_that_is_not_complete_is_a_no_op(file, tail):
    write(file, f"{A}{tail}\n")
    before = state(file)
    assert dl.set_task_completed(file, ids(file)["Alpha Task"], False, NOW) is False
    assert state(file) == before


def test_complete_then_uncomplete_restores_a_four_field_line_exactly(file):
    original = f"# c\n\n{A}\n{B}\n"
    write(file, original)
    target = ids(file)["Alpha Task"]
    dl.set_task_completed(file, target, True, NOW)
    assert file.read_bytes() != original.encode()
    dl.set_task_completed(file, target, False, NOW)
    assert file.read_bytes() == original.encode()


def test_text_in_the_status_column_is_never_overwritten(file):
    write(file, f"{A} | my own note\n")
    before = state(file)
    with pytest.raises(dl.TaskNotMarkable):
        dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
    assert state(file) == before


def test_undo_keeps_a_later_column_in_its_place(file):
    write(file, f"{A} | | TRUE\n")
    target = ids(file)["Alpha Task"]
    assert task(file, "Alpha Task")["completed"] is False  # the empty slot is not a flag, TRUE is the 6th column
    write(file, f"{A} | DONE | TRUE\n")
    dl.set_task_completed(file, target, False, NOW)
    assert file.read_bytes() == f"{A} | | TRUE\n".encode()
    assert task(file, "Alpha Task")["completed"] is False


def test_a_failed_last_check_leaves_no_temp_file(file, monkeypatch):
    write(file, f"{A}\n")
    target = ids(file)["Alpha Task"]
    real, reads = dl._read_bytes, []

    def second_fails(path):
        reads.append(1)
        if len(reads) == 2:
            raise dl.DeadlinesUnreadable("permission denied")
        return real(path)

    monkeypatch.setattr(dl, "_read_bytes", second_fails)
    with pytest.raises(dl.DeadlinesUnreadable):
        dl.set_task_completed(file, target, True, NOW)
    assert leftovers(file.parent) == [] and file.read_bytes() == f"{A}\n".encode()


def test_completing_twice_is_one_write(file):
    write(file, f"{A}\n")
    target = ids(file)["Alpha Task"]
    assert [dl.set_task_completed(file, target, True, NOW) for _ in range(2)] == [True, False]


def test_a_commented_out_task_line_has_no_id_and_cannot_be_marked(file):
    write(file, f"# {A}\n{B}\n")
    # the id the line would have if the comment were parsed as a task (name keeps its "# ")
    ghost = dl.task_id("# Alpha Task", datetime(2026, 11, 12, 9, 0), datetime(2026, 11, 12, 18, 0))
    before = file.read_bytes()
    with pytest.raises(dl.TaskNotFound):
        dl.set_task_completed(file, ghost, True, NOW)
    assert file.read_bytes() == before


# --- byte preservation ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("eol", [b"\n", b"\r\n", b"\r"])
def test_line_endings_are_kept_for_every_line(file, eol):
    body = eol.join([b"# comment", b"", A.encode(), b"   ", B.encode(), b"junk"]) + eol
    write(file, body)
    dl.set_task_completed(file, ids(file)["Beta Task"], True, NOW)
    assert file.read_bytes() == body.replace(B.encode(), B.encode() + b" | COMPLETED")


def test_mixed_line_endings_are_kept_line_by_line(file):
    body = f"# c\r\n{A}\n{B}\r\n{C}\r".encode()
    write(file, body)
    dl.set_task_completed(file, ids(file)["Beta Task"], True, NOW)
    assert file.read_bytes() == f"# c\r\n{A}\n{B} | COMPLETED\r\n{C}\r".encode()


@pytest.mark.parametrize("eol", [b"\n", b"\r\n"])
def test_no_final_newline_stays_none_and_a_final_one_stays(file, eol):
    last = eol.join([A.encode(), B.encode()])
    write(file, last)  # no trailing newline
    dl.set_task_completed(file, ids(file)["Beta Task"], True, NOW)
    assert file.read_bytes() == eol.join([A.encode(), B.encode() + b" | COMPLETED"])
    write(file, last + eol)
    dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
    assert file.read_bytes() == eol.join([A.encode() + b" | COMPLETED", B.encode()]) + eol


def test_a_bom_on_the_first_line_is_kept_even_when_that_line_is_the_task(file):
    write(file, b"\xef\xbb\xbf" + A.encode() + b"\r\n" + B.encode() + b"\r\n")
    dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
    assert file.read_bytes() == b"\xef\xbb\xbf" + A.encode() + b" | COMPLETED\r\n" + B.encode() + b"\r\n"
    dl.set_task_completed(file, ids(file)["Alpha Task"], False, NOW)
    assert file.read_bytes() == b"\xef\xbb\xbf" + A.encode() + b"\r\n" + B.encode() + b"\r\n"


def test_other_encodings_and_unicode_elsewhere_are_kept_byte_for_byte(file):
    latin = "Caf\xe9 | CF | 2026-11-12 09:00 | 2026-11-12 18:00".encode("latin-1")  # not valid UTF-8
    unicode_line = "Ünï cödé ✓ | UC | 2026-11-12 09:00 | 2026-11-12 18:00".encode()
    body = b"# \xff\xfe stray bytes\n" + latin + b"\n" + unicode_line + b"\n" + B.encode() + b"\n"
    write(file, body)
    dl.set_task_completed(file, ids(file)["Beta Task"], True, NOW)
    assert file.read_bytes() == body.replace(B.encode(), B.encode() + b" | COMPLETED")
    # and the line with the undecodable name can itself be marked, keeping its bytes
    target = next(t["id"] for t in dl.read_deadlines(file, NOW)["tasks"] if t["alias"] == "CF")
    dl.set_task_completed(file, target, True, NOW)
    assert latin + b" | COMPLETED\n" in file.read_bytes()
    assert unicode_line + b"\n" in file.read_bytes()


def test_lines_that_only_look_like_tasks_are_never_touched(file):
    text = f"# {A}\n{A} extra|but|broken\nBad | B | not a date | 2026-11-12 18:00\n{A}\n"
    write(file, text)
    dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
    assert file.read_bytes() == text.replace(f"\n{A}\n", f"\n{A} | COMPLETED\n").encode()


def test_file_permissions_survive(file):
    write(file, f"{A}\n")
    file.chmod(0o444 if os.name == "nt" else 0o640)
    mode = file.stat().st_mode & 0o777
    if os.name == "nt":  # a read-only file cannot be replaced on Windows: the write is refused, nothing changes
        with pytest.raises(dl.DeadlinesUnwritable):
            dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
        file.chmod(0o666)
        assert file.read_bytes() == f"{A}\n".encode()
    else:
        dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
        assert file.stat().st_mode & 0o777 == mode


# --- finding the task --------------------------------------------------------------------------------------------

def test_the_id_read_deadlines_gives_is_the_id_that_finds_the_line_even_with_duplicates(file):
    write(file, f"{A}\n{B}\n{A}\n{A}\n")
    tasks = dl.read_deadlines(file, NOW)["tasks"]
    alpha_ids = [t["id"] for t in tasks if t["name"] == "Alpha Task"]
    assert len(set(alpha_ids)) == 3 and sum(i.endswith(("-2", "-3")) for i in alpha_ids) == 2
    # completing the third copy changes only the third copy
    dl.set_task_completed(file, alpha_ids[2], True, NOW)
    assert file.read_bytes() == f"{A}\n{B}\n{A}\n{A} | COMPLETED\n".encode()
    dl.set_task_completed(file, alpha_ids[1], True, NOW)
    assert file.read_bytes() == f"{A}\n{B}\n{A} | COMPLETED\n{A} | COMPLETED\n".encode()
    assert [t["completed"] for t in dl.read_deadlines(file, NOW)["tasks"] if t["name"] == "Alpha Task"] == [False, True, True]


def test_ids_follow_the_tasks_read_deadlines_lists_not_hidden_ones(file):
    # an expired line before the task is hidden by read_deadlines and must not shift or capture an id
    write(file, f"{EXPIRED}\n{A}\n")
    assert dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW) is True
    assert file.read_bytes() == f"{EXPIRED}\n{A} | COMPLETED\n".encode()


@pytest.mark.parametrize("wanted", ["", "nope", "0" * 12, "../etc", "x-2"])
def test_an_unknown_id_is_task_not_found_and_nothing_changes(file, wanted):
    write(file, f"{A}\n")
    before = state(file)
    with pytest.raises(dl.TaskNotFound):
        dl.set_task_completed(file, wanted, True, NOW)
    assert state(file) == before


def test_an_expired_task_cannot_be_marked(file):
    write(file, f"{EXPIRED}\n{A}\n")
    expired_id = dl.task_id("Expired Task", datetime(2026, 11, 10, 9), datetime(2026, 11, 12, 9))
    with pytest.raises(dl.TaskNotFound):
        dl.set_task_completed(file, expired_id, True, NOW)


def test_a_missing_file_is_task_not_found_and_is_not_created(file):
    with pytest.raises(dl.TaskNotFound):
        dl.set_task_completed(file, "abc", True, NOW)
    assert not file.exists() and leftovers(file.parent) == []


# --- atomic writes, retries and failures -----------------------------------------------------------------------

def test_no_temp_file_is_left_behind(file):
    write(file, f"{A}\n{B}\n")
    dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
    dl.set_task_completed(file, ids(file)["Alpha Task"], False, NOW)
    assert leftovers(file.parent) == [] and sorted(p.name for p in file.parent.iterdir()) == ["deadlines.txt", "deadlines.txt.bak"]


def test_the_new_content_arrives_through_os_replace_from_a_temp_file_in_the_same_folder(file, monkeypatch):
    write(file, f"{A}\n")
    fresh_backup(file)
    seen = []
    real = os.replace

    def spy(src, dst):
        seen.append((os.path.dirname(src), os.path.basename(src), os.path.samefile(dst, file)))
        return real(src, dst)

    monkeypatch.setattr(dl.os, "replace", spy)
    dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
    assert len(seen) == 1 and seen[0][0] == str(file.parent) and seen[0][1].startswith(".deadlines-") and seen[0][2]


def test_a_sharing_violation_on_replace_is_retried(file, monkeypatch):
    write(file, f"{A}\n")
    fresh_backup(file)
    real, calls = os.replace, []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) < dl.RETRY_ATTEMPTS:
            raise PermissionError("in use")
        return real(src, dst)

    monkeypatch.setattr(dl.os, "replace", flaky)
    monkeypatch.setattr(dl, "RETRY_DELAY_S", 0)
    assert dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW) is True
    assert len(calls) == dl.RETRY_ATTEMPTS and file.read_bytes() == f"{A} | COMPLETED\n".encode()


def test_a_replace_that_keeps_failing_is_unwritable_and_the_file_is_untouched(file, monkeypatch):
    write(file, f"{A}\n")
    fresh_backup(file)
    before = state(file)

    def never(src, dst):
        raise PermissionError("in use")

    monkeypatch.setattr(dl.os, "replace", never)
    monkeypatch.setattr(dl, "RETRY_DELAY_S", 0)
    with pytest.raises(dl.DeadlinesUnwritable, match="PermissionError"):
        dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
    assert state(file) == before and leftovers(file.parent) == []


def test_a_temp_file_that_cannot_be_created_is_unwritable(file, monkeypatch):
    write(file, f"{A}\n")
    fresh_backup(file)

    def refuse(*args, **kwargs):
        raise OSError("read-only folder")

    monkeypatch.setattr(dl.tempfile, "mkstemp", refuse)
    with pytest.raises(dl.DeadlinesUnwritable, match="OSError"):
        dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)


def test_the_new_file_gets_the_old_files_permissions_and_a_discarded_temp_is_made_deletable(file, monkeypatch):
    write(file, f"{A}\n")
    modes = []
    real = os.chmod

    def spy(path, mode):
        modes.append((os.path.basename(path), mode))
        return real(path, mode)

    monkeypatch.setattr(dl.os, "chmod", spy)
    dl.set_task_completed(file, ids(file)["Alpha Task"], True, NOW)
    assert [m for name, m in modes if name.startswith(".deadlines-")] == [file.stat().st_mode & 0o777]
    assert modes and modes[0][0].startswith(".deadlines-")  # chmod ran on the temp file, before the swap


def test_a_discarded_temp_file_is_chmodded_then_removed(tmp_path):
    temp = tmp_path / ".deadlines-x.tmp"
    temp.write_bytes(b"x")
    temp.chmod(0o444)
    dl._discard(temp)
    assert not temp.exists()
    dl._discard(temp)  # already gone: still quiet


def test_an_unreadable_file_is_deadlines_unreadable(file):
    file.mkdir()  # a directory where the file should be
    with pytest.raises(dl.DeadlinesUnreadable):
        dl.set_task_completed(file, "abc", True, NOW)


def test_a_change_between_read_and_swap_starts_again_and_keeps_the_other_edit(file, monkeypatch):
    write(file, f"{A}\n{B}\n")
    target = ids(file)["Alpha Task"]
    real, reads = dl._read_bytes, []

    def racing(path):
        reads.append(1)
        if len(reads) == 2:  # the last check of the first attempt: someone appends a line first
            with open(path, "ab") as handle:
                handle.write(f"{C}\n".encode())
        return real(path)

    monkeypatch.setattr(dl, "_read_bytes", racing)
    assert dl.set_task_completed(file, target, True, NOW) is True
    assert file.read_bytes() == f"{A} | COMPLETED\n{B}\n{C}\n".encode()  # their line survived, ours landed
    assert leftovers(file.parent) == []


def test_a_file_that_keeps_changing_is_busy_and_nothing_is_lost(file, monkeypatch):
    write(file, f"{A}\n")
    target = ids(file)["Alpha Task"]
    real, reads = dl._read_bytes, []

    def always(path):
        reads.append(1)
        if len(reads) % 2 == 0:
            with open(path, "ab") as handle:
                handle.write(b"# edit\n")
        return real(path)

    monkeypatch.setattr(dl, "_read_bytes", always)
    with pytest.raises(dl.DeadlinesBusy):
        dl.set_task_completed(file, target, True, NOW)
    assert file.read_bytes().startswith(f"{A}\n".encode()) and b"COMPLETED" not in file.read_bytes()
    assert leftovers(file.parent) == []


def test_marking_never_logs_a_task_name(file, caplog):
    write(file, f"{A}\n")
    with caplog.at_level(logging.DEBUG):
        target = ids(file)["Alpha Task"]
        dl.set_task_completed(file, target, True, NOW)
        dl.set_task_completed(file, target, False, NOW)
    assert "Alpha" not in caplog.text and "AL |" not in caplog.text


# --- one writer at a time -----------------------------------------------------------------------------------------

def test_many_threads_marking_different_tasks_lose_nothing(file):
    names = [f"Task {i:02d} | T{i} | 2026-11-12 09:00 | 2026-11-13 {i % 24:02d}:00" for i in range(12)]
    write(file, "\n".join(names) + "\n")
    all_ids = [t["id"] for t in dl.read_deadlines(file, NOW)["tasks"]]
    errors, barrier = [], threading.Barrier(len(all_ids))

    def mark(one):
        barrier.wait()
        try:
            dl.set_task_completed(file, one, True, NOW)
        except Exception as exc:  # noqa: BLE001 - collected and asserted below
            errors.append(exc)

    threads = [threading.Thread(target=mark, args=(i,)) for i in all_ids]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == []
    assert all(t["completed"] for t in dl.read_deadlines(file, NOW)["tasks"])
    assert file.read_bytes().count(b"COMPLETED") == 12 and leftovers(file.parent) == []


def test_many_threads_marking_the_same_task_write_once(file):
    write(file, f"{A}\n{B}\n")
    target = ids(file)["Alpha Task"]
    results, barrier = [], threading.Barrier(8)

    def mark():
        barrier.wait()
        results.append(dl.set_task_completed(file, target, True, NOW))

    threads = [threading.Thread(target=mark) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == [False] * 7 + [True]
    assert file.read_bytes() == f"{A} | COMPLETED\n{B}\n".encode()


def test_marking_and_pruning_cannot_interleave(file, tmp_path):
    """prune_expired takes the same lock: while a mark holds it, a prune waits."""
    write(file, f"{EXPIRED}\n{A}\n")
    order, entered = [], threading.Event()
    real = dl._replace_if_unchanged

    def slow(path, content, original_hash):
        order.append("mark-start")
        entered.set()
        threading.Event().wait(0.3)
        out = real(path, content, original_hash)
        order.append("mark-done")
        return out

    dl._replace_if_unchanged = slow
    try:
        marker = threading.Thread(target=dl.set_task_completed, args=(file, ids(file)["Alpha Task"], True, NOW))
        marker.start()
        assert entered.wait(5)
        pruner = threading.Thread(target=lambda: (dl.prune_expired(file, tmp_path / "arch.txt", NOW), order.append("prune-done")))
        pruner.start()
        marker.join()
        pruner.join()
    finally:
        dl._replace_if_unchanged = real
    assert order == ["mark-start", "mark-done", "prune-done"]
    assert file.read_bytes() == f"{A} | COMPLETED\n".encode()


# --- the routes -------------------------------------------------------------------------------------------------

def routes_app(tmp_path, content=f"{A}\n{B}\n", **kwargs):
    app, (path, _) = deadline_app(tmp_path, content, **kwargs)
    return app, path


def tid(path, name):
    return ids(path)[name]


def test_complete_with_an_allowed_origin_writes_and_answers_with_the_deadlines_body(tmp_path):
    app, path = routes_app(tmp_path)
    target = tid(path, "Alpha Task")
    with TestClient(app) as client:
        response = client.post(f"/api/deadlines/{target}/complete", headers={"Origin": TAURI})
        assert response.status_code == 200
        assert response.json() == client.get("/api/deadlines").json()  # the very body GET gives, right now
    body = response.json()
    assert set(body) == {"tasks", "skipped_lines", "file_found", "generated_at"}
    assert {t["name"]: t["state"] for t in body["tasks"]}["Alpha Task"] == "completed"
    assert path.read_bytes() == f"{A} | COMPLETED\n{B}\n".encode()


def test_uncomplete_undoes_it_and_answers_with_the_body(tmp_path):
    app, path = routes_app(tmp_path, f"{A} | COMPLETED\n{B}\n")
    target = tid(path, "Alpha Task")
    with TestClient(app) as client:
        response = client.post(f"/api/deadlines/{target}/uncomplete", headers={"Origin": TAURI})
    assert response.status_code == 200
    assert {t["name"]: t["completed"] for t in response.json()["tasks"]} == {"Alpha Task": False, "Beta Task": False}
    assert path.read_bytes() == f"{A}\n{B}\n".encode()


@pytest.mark.parametrize("verb", ["complete", "uncomplete"])
def test_a_missing_origin_is_403_origin_required_and_nothing_is_written(tmp_path, verb):
    app, path = routes_app(tmp_path)
    before = state(path)
    with TestClient(app) as client:
        response = client.post(f"/api/deadlines/{tid(path, 'Alpha Task')}/{verb}")
    assert response.status_code == 403
    assert response.json() == {"detail": {"message": "origin required", "error": "no origin"}}
    assert state(path) == before


@pytest.mark.parametrize("verb", ["complete", "uncomplete"])
@pytest.mark.parametrize("origin", ["http://evil.example", "null", "", "http://tauri.localhost/", "HTTP://TAURI.LOCALHOST"])
def test_a_bad_origin_is_403_and_nothing_is_written(tmp_path, verb, origin):
    app, path = routes_app(tmp_path)
    before = state(path)
    with TestClient(app) as client:
        response = client.post(f"/api/deadlines/{tid(path, 'Alpha Task')}/{verb}", headers={"Origin": origin})
    assert response.status_code == 403
    assert response.json()["detail"]["message"] == "origin not allowed"
    assert state(path) == before


def test_both_allowed_tauri_origins_work(tmp_path):
    app, path = routes_app(tmp_path)
    with TestClient(app) as client:
        for origin in sorted(server.DEFAULT_ALLOWED_ORIGINS):
            assert client.post(f"/api/deadlines/{tid(path, 'Alpha Task')}/complete", headers={"Origin": origin}).status_code == 200
            assert client.post(f"/api/deadlines/{tid(path, 'Alpha Task')}/uncomplete", headers={"Origin": origin}).status_code == 200


def test_a_dev_origin_works_only_when_the_app_was_given_it(tmp_path):
    app, path = routes_app(tmp_path, allowed_origins=server.DEFAULT_ALLOWED_ORIGINS | {"http://localhost:5175"})
    with TestClient(app) as client:
        assert client.post(f"/api/deadlines/{tid(path, 'Alpha Task')}/complete", headers={"Origin": "http://localhost:5175"}).status_code == 200


def _without_origin_guard(app):
    app.user_middleware = [m for m in app.user_middleware if m.cls is not server.OriginGuard]
    app.middleware_stack = None


@pytest.mark.parametrize("headers, message", [
    ([], "origin required"),
    ([("origin", "http://evil.example")], "origin not allowed"),
    ([("origin", TAURI), ("origin", TAURI)], "origin not allowed"),  # repeated
])
def test_the_routes_check_the_origin_themselves_even_without_the_middleware(tmp_path, headers, message):
    app, path = routes_app(tmp_path)
    _without_origin_guard(app)
    before = state(path)
    with TestClient(app) as client:
        response = client.post(f"/api/deadlines/{tid(path, 'Alpha Task')}/complete", headers=headers)
    assert response.status_code == 403 and response.json()["detail"]["message"] == message
    assert state(path) == before


def test_get_routes_still_need_no_origin(tmp_path):
    app, path = routes_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/deadlines").status_code == 200
        assert client.get("/api/deadlines/archive").status_code == 200
        assert client.post("/api/weather/refresh").status_code == 200  # the other POSTs are unchanged


def test_an_unknown_task_is_404_in_the_error_shape_and_the_id_is_not_echoed(tmp_path):
    app, path = routes_app(tmp_path)
    before = state(path)
    with TestClient(app) as client:
        response = client.post("/api/deadlines/zzz-secret-id/complete", headers={"Origin": TAURI})
    assert response.status_code == 404
    assert response.json() == {"detail": {"message": "unknown task", "error": None}}
    assert "zzz-secret-id" not in response.text and state(path) == before


def test_no_deadlines_file_is_404(tmp_path):
    app, _ = deadline_app(tmp_path)
    with TestClient(app) as client:
        assert client.post("/api/deadlines/abc/complete", headers={"Origin": TAURI}).status_code == 404
    assert not (tmp_path / "deadlines.txt").exists()


def test_already_complete_and_not_complete_are_200_with_no_write(tmp_path):
    app, path = routes_app(tmp_path, f"{A} | COMPLETED\n{B}\n")
    before = state(path)
    with TestClient(app) as client:
        done = client.post(f"/api/deadlines/{tid(path, 'Alpha Task')}/complete", headers={"Origin": TAURI})
        plain = client.post(f"/api/deadlines/{tid(path, 'Beta Task')}/uncomplete", headers={"Origin": TAURI})
    assert done.status_code == plain.status_code == 200 and state(path) == before


def test_get_is_not_allowed_on_the_new_routes(tmp_path):
    app, path = routes_app(tmp_path)
    with TestClient(app) as client:
        assert client.get(f"/api/deadlines/{tid(path, 'Alpha Task')}/complete").status_code == 405
        assert client.get("/api/deadlines/archive").status_code == 200  # a path that looks similar still works


def test_an_unreadable_file_is_503_unreadable(tmp_path, monkeypatch):
    app, path = routes_app(tmp_path)
    target = tid(path, "Alpha Task")
    real = dl._read_bytes

    def boom(p):
        raise dl.DeadlinesUnreadable("permission denied")

    monkeypatch.setattr(dl, "_read_bytes", boom)
    with TestClient(app) as client:
        response = client.post(f"/api/deadlines/{target}/complete", headers={"Origin": TAURI})
    monkeypatch.setattr(dl, "_read_bytes", real)
    assert response.status_code == 503
    assert response.json() == {"detail": {"message": "deadlines unreadable", "error": "permission denied"}}


def test_a_file_that_cannot_be_written_is_503_not_writable(tmp_path, monkeypatch):
    app, path = routes_app(tmp_path)
    target = tid(path, "Alpha Task")
    fresh_backup(path)
    monkeypatch.setattr(dl.tempfile, "mkstemp", lambda **kw: (_ for _ in ()).throw(OSError("ro")))
    with TestClient(app) as client:
        response = client.post(f"/api/deadlines/{target}/complete", headers={"Origin": TAURI})
    assert response.status_code == 503
    assert response.json() == {"detail": {"message": "deadlines not writable", "error": "OSError"}}


def test_a_busy_file_is_409(tmp_path, monkeypatch):
    app, path = routes_app(tmp_path)
    target = tid(path, "Alpha Task")

    def busy(*args, **kwargs):
        raise dl.DeadlinesBusy

    monkeypatch.setattr(server, "set_task_completed", busy)
    with TestClient(app) as client:
        response = client.post(f"/api/deadlines/{target}/complete", headers={"Origin": TAURI})
    assert response.status_code == 409
    assert response.json() == {"detail": {"message": "deadlines file busy", "error": "file changed"}}


def test_the_route_logs_no_name_and_no_id(tmp_path, caplog):
    app, path = routes_app(tmp_path)
    target = tid(path, "Alpha Task")
    with caplog.at_level(logging.DEBUG), TestClient(app) as client:
        client.post(f"/api/deadlines/{target}/complete", headers={"Origin": TAURI})
        client.post("/api/deadlines/unknown-id/complete", headers={"Origin": TAURI})
    ours = " / ".join(r.getMessage() for r in caplog.records if r.name.split(".")[0] in ("server", "core"))
    assert "marked complete" in ours  # the line exists, and says nothing about which task
    assert "Alpha" not in ours and target not in ours and "unknown-id" not in ours


def test_two_quick_clicks_over_http_end_with_one_flag(tmp_path):
    app, path = routes_app(tmp_path, f"{ALIVE}\n")
    target = ids(path)["Alive Task"]
    codes = []
    with TestClient(app) as client:
        threads = [threading.Thread(target=lambda: codes.append(
            client.post(f"/api/deadlines/{target}/complete", headers={"Origin": TAURI}).status_code)) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    assert codes == [200] * 6 and path.read_bytes() == f"{ALIVE} | COMPLETED\n".encode()


def test_the_route_answers_409_for_text_in_the_status_column(tmp_path):
    app, path = routes_app(tmp_path, f"{A} | my own note\n")
    with TestClient(app) as client:
        response = client.post(f"/api/deadlines/{tid(path, 'Alpha Task')}/complete", headers={"Origin": TAURI})
    assert response.status_code == 409
    assert response.json()["detail"]["message"] == "task has its own status text"
    assert path.read_bytes() == f"{A} | my own note\n".encode()
