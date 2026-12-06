"""Adding, editing and removing deadlines (widgets brief wi-b): core.deadlines add_task / edit_task / remove_task, the
rolling deadlines.txt.bak backup, and the POST / PUT / DELETE routes.

Every file lives under tmp_path; nothing resolves the real deadlines.txt. These are writes to the user's own file, so
they are tested for byte preservation (line endings, BOM, other encodings, comments, blank lines, no final newline,
extra columns), V1 still reading the result (a copy of V1's parsing loop below), the backup window, the refusals
(naming the field, never the value), the concurrent-change retry, the Origin rule, and logs that never hold a name,
an alias or a date.
"""

import logging
import os
import pathlib
import re
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings, strategies as hst
from test_server_deadlines import LOCAL_NOW, deadline_app, state

import server
from core import deadlines as dl

NOW = LOCAL_NOW  # 2026-11-12 12:00, naive local time
TAURI = "http://tauri.localhost"
A = "Alpha Task | AL | 2026-11-12 09:00 | 2026-11-12 18:00"
B = "Beta Task | BE | 2026-11-12 10:00 | 2026-11-13 18:00"
NEW = {"name": "Zulu Secret", "alias": "ZS", "start": "2026-11-20T09:00", "deadline": "2031-07-19T17:30"}
NEW_LINE = "Zulu Secret | ZS | 2026-11-20 09:00 | 2031-07-19 17:30"
T0 = 1_800_000_000.0  # a fake epoch for the backup clock


def ids(path, now=NOW):
    return {t["name"]: t["id"] for t in dl.read_deadlines(path, now)["tasks"]}


def write(path, data: str | bytes):
    path.write_bytes(data if isinstance(data, bytes) else data.encode())
    return path


@pytest.fixture
def file(tmp_path):
    return tmp_path / "deadlines.txt"


def bak(path):
    return dl.backup_path(path)


def leftovers(folder):
    return [p.name for p in folder.iterdir() if p.name.startswith(".deadlines-")]


# --- V1 compatibility: a test-local COPY of V1's parsing loop -----------------------------------------------------
# Copied from modules/deadline_tracker_module.py (read_deadlines_file and _parse_datetime, the parsing part only; the
# pruning branch and the sort are left out). V1 is not imported: the test proves what V1's own loop reads.

def _v1_parse_datetime(dt_str):
    dt_str = dt_str.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(dt_str, fmt)
        except ValueError:
            continue
    return None


def v1_read(path):
    tasks = []
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        raw_lines = f.readlines()
    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = [p.strip() for p in stripped.split("|")]
        if len(parts) < 4:
            continue
        task_name, alias, start_str, deadline_str = parts[0], parts[1], parts[2], parts[3]
        status = parts[4].upper() if len(parts) >= 5 else ""
        is_completed = status in ("COMPLETED", "DONE", "FINISHED", "TRUE")
        start_dt = _v1_parse_datetime(start_str)
        deadline_dt = _v1_parse_datetime(deadline_str)
        if start_dt and deadline_dt:
            tasks.append((task_name.lstrip("\ufeff"), alias, start_dt, deadline_dt, is_completed))  # V1 reads utf-8, so
            # a BOM stays in its first name (a V1 quirk the comparison ignores)
    return tasks


# --- add ------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("before, after", [
    (f"{A}\n", f"{A}\n{NEW_LINE}\n"),
    (f"{A}\r\n{B}\r\n", f"{A}\r\n{B}\r\n{NEW_LINE}\r\n"),
    (f"{A}\r\n{B}\n", f"{A}\r\n{B}\n{NEW_LINE}\r\n"),  # mixed: the first line ending decides
    (f"{A}\n{B}\r\n", f"{A}\n{B}\r\n{NEW_LINE}\n"),
    (f"{A}", f"{A}\n{NEW_LINE}\n"),  # no final newline: one is added first
    (f"{A}\r\n{B}", f"{A}\r\n{B}\r\n{NEW_LINE}\r\n"),
    (f"# head\n\n{A}\n   \n# tail", f"# head\n\n{A}\n   \n# tail\n{NEW_LINE}\n"),
    ("", f"{NEW_LINE}\n"),  # an empty file gets the line alone
    ("\ufeff", f"\ufeff{NEW_LINE}\n"),  # a file holding only a BOM: no blank line before the task
])
def test_add_appends_one_line_in_the_files_own_line_ending_and_keeps_every_byte(file, before, after):
    write(file, before)
    dl.add_task(file, NEW, NOW, clock=lambda: T0)
    assert file.read_bytes() == after.encode()


def test_add_to_a_missing_file_creates_it_with_lf_and_makes_no_backup(file):
    new_id = dl.add_task(file, NEW, NOW)
    assert file.read_bytes() == f"{NEW_LINE}\n".encode()
    assert not bak(file).exists() and leftovers(file.parent) == []
    assert ids(file) == {"Zulu Secret": new_id}


def test_add_returns_the_id_read_deadlines_lists_and_a_duplicate_gets_its_suffix(file):
    write(file, f"{A}\n")
    first = dl.add_task(file, NEW, NOW)
    second = dl.add_task(file, NEW, NOW)
    listed = [t["id"] for t in dl.read_deadlines(file, NOW)["tasks"] if t["name"] == "Zulu Secret"]
    assert listed == [first, second] and second == f"{first}-2"


def test_add_keeps_other_encodings_and_unicode_elsewhere_byte_for_byte(file):
    original = "# caf\xe9 Ω\n".encode() + "Caf\xe9 | C | 2026-11-12 09:00 | 2026-11-12 18:00\n".encode("cp1252")
    write(file, original)
    dl.add_task(file, {**NEW, "name": "Ünïcødé ✓"}, NOW)
    assert file.read_bytes() == original + "Ünïcødé ✓ | ZS | 2026-11-20 09:00 | 2031-07-19 17:30\n".encode()


# --- edit -----------------------------------------------------------------------------------------------------------

CP1252_LINE = "Caf\xe9 | C | 2026-11-12 09:00 | 2026-11-12 18:00\n".encode("cp1252")  # not UTF-8


def test_edit_refuses_a_line_that_is_not_utf_8_and_writes_nothing(file):
    write(file, f"{A}\n".encode() + CP1252_LINE)
    before = state(file)
    cafe = [t["id"] for t in dl.read_deadlines(file, NOW)["tasks"] if t["alias"] == "C"][0]
    with pytest.raises(dl.TaskNotEditable):
        dl.edit_task(file, cafe, {**NEW, "alias": "C2"}, NOW, clock=lambda: T0)
    assert state(file) == before and not bak(file).exists()
    dl.edit_task(file, ids(file)["Alpha Task"], NEW, NOW)  # a UTF-8 line in the same file is still editable
    assert file.read_bytes().endswith(CP1252_LINE)


@pytest.mark.parametrize("operation", ["remove", "complete"])
def test_remove_and_marking_still_work_on_a_line_that_is_not_utf_8(file, operation):
    write(file, f"{A}\n".encode() + CP1252_LINE)
    cafe = [t["id"] for t in dl.read_deadlines(file, NOW)["tasks"] if t["alias"] == "C"][0]
    if operation == "remove":
        dl.remove_task(file, cafe, NOW)
        assert file.read_bytes() == f"{A}\n".encode()
    else:
        dl.set_task_completed(file, cafe, True, NOW)
        assert file.read_bytes() == f"{A}\n".encode() + CP1252_LINE[:-1] + b" | COMPLETED\n"

@pytest.mark.parametrize("tail", ["", " | COMPLETED", " | COMPLETED | note", " |  | note", "| DONE", " | my own text |"])
def test_edit_replaces_the_first_four_columns_and_keeps_the_rest_byte_for_byte(file, tail):
    write(file, f"# c\n{A}{tail}\n{B}\n")
    new_id = dl.edit_task(file, ids(file)["Alpha Task"], NEW, NOW)
    rest = "" if not tail else " |" + tail.split("|", 1)[1]
    assert file.read_bytes() == f"# c\n{NEW_LINE}{rest}\n{B}\n".encode()
    assert new_id in [t["id"] for t in dl.read_deadlines(file, NOW)["tasks"]]


@pytest.mark.parametrize("eol_a, eol_b", [("\n", "\n"), ("\r\n", "\r\n"), ("\r\n", "\n"), ("\n", ""), ("\r\n", "")])
def test_edit_keeps_each_lines_ending_and_a_missing_final_newline(file, eol_a, eol_b):
    write(file, f"{A}{eol_a}\n{B}{eol_b}")
    dl.edit_task(file, ids(file)["Beta Task"], NEW, NOW)
    assert file.read_bytes() == f"{A}{eol_a}\n{NEW_LINE}{eol_b}".encode()


def test_editing_line_one_keeps_its_bom(file):
    write(file, f"\ufeff{A} | COMPLETED\r\n{B}\r\n")
    dl.edit_task(file, ids(file)["Alpha Task"], NEW, NOW)
    assert file.read_bytes() == f"\ufeff{NEW_LINE} | COMPLETED\r\n{B}\r\n".encode()
    assert ids(file).keys() == {"Zulu Secret", "Beta Task"}  # the BOM did not end up in the name


def test_edit_of_a_duplicate_changes_the_right_line_and_returns_the_new_id_with_its_suffix(file):
    write(file, f"{A}\n{A} | COMPLETED\n{B}\n")
    first, second = (t["id"] for t in dl.read_deadlines(file, NOW)["tasks"] if t["name"] == "Alpha Task")
    assert second == f"{first}-2"
    beta = ids(file)["Beta Task"]
    beta_fields = {"name": "Alpha Task", "alias": "AL", "start": "2026-11-12T09:00", "deadline": "2026-11-12T18:00"}
    # the second Alpha becomes Zulu; then Beta becomes a third copy of Alpha, which is now the second one again
    zulu = dl.edit_task(file, second, NEW, NOW)
    assert file.read_bytes() == f"{A}\n{NEW_LINE} | COMPLETED\n{B}\n".encode()
    renamed = dl.edit_task(file, beta, beta_fields, NOW)
    assert renamed == f"{first}-2" and zulu == ids(file)["Zulu Secret"]
    assert file.read_bytes() == f"{A}\n{NEW_LINE} | COMPLETED\n{A}\n".encode()


def test_an_edit_that_changes_nothing_writes_nothing_and_makes_no_backup(file):
    write(file, f"{A}\n")
    before = state(file)
    fields = {"name": " Alpha Task ", "alias": "AL", "start": "2026-11-12 09:00", "deadline": "2026-11-12T18:00"}
    assert dl.edit_task(file, ids(file)["Alpha Task"], fields, NOW) == ids(file)["Alpha Task"]
    assert state(file) == before and not bak(file).exists()


@pytest.mark.parametrize("operation", ["edit", "remove"])
@pytest.mark.parametrize("content", [None, f"{A}\n", f"# {A}\n"])
def test_an_unknown_id_or_a_missing_file_is_task_not_found_and_nothing_changes(file, operation, content):
    wanted = "0123456789ab"
    if content is not None:
        write(file, content)
        if content.startswith("#"):
            wanted = dl.task_id("Alpha Task", datetime(2026, 11, 12, 9), datetime(2026, 11, 12, 18))  # commented out
    before = state(file)
    with pytest.raises(dl.TaskNotFound):
        dl.edit_task(file, wanted, NEW, NOW) if operation == "edit" else dl.remove_task(file, wanted, NOW)
    assert state(file) == before and not bak(file).exists()


# --- remove ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("before, after", [
    (f"{A}\n{B}\n", f"{B}\n"),
    (f"# c\r\n\r\n{A}\r\n{B}\r\n", f"# c\r\n\r\n{B}\r\n"),
    (f"{B}\r\n{A}\n# end", f"{B}\r\n# end"),  # mixed endings: only that line and its own ending go
    (f"{B}\n{A}", f"{B}\n"),  # the last line, which had no ending
    (f"{A} | COMPLETED | note\n{B}", f"{B}"),
])
def test_remove_deletes_exactly_that_line_with_its_ending(file, before, after):
    write(file, before)
    dl.remove_task(file, ids(file)["Alpha Task"], NOW)
    assert file.read_bytes() == after.encode()


@pytest.mark.parametrize("before, after", [(f"\ufeff{A}\r\n{B}\r\n", f"{B}\r\n"), (f"\ufeff{A}\n", "")])
def test_removing_the_first_line_drops_the_bom_with_it(file, before, after):
    # A deliberate exception to "keep every byte": V1 reads utf-8 (not utf-8-sig), so a BOM moved onto the next line
    # would be read as part of it.
    write(file, before)
    dl.remove_task(file, ids(file)["Alpha Task"], NOW)
    assert file.read_bytes() == after.encode()


@pytest.mark.parametrize("next_line, v1_names", [
    ("# Old | o | 2026-11-12 09:00 | 2026-11-13 18:00", []),  # with the BOM moved onto it, V1 would list this comment
    (B, ["Beta Task"]),
])
def test_after_removing_line_one_of_a_bom_file_v1_reads_the_next_line_as_it_is(file, next_line, v1_names):
    write(file, f"\ufeff{A}\n{next_line}\n")
    dl.remove_task(file, ids(file)["Alpha Task"], NOW)
    assert not file.read_bytes().startswith(dl._BOM) and file.read_bytes() == f"{next_line}\n".encode()
    assert [task[0] for task in v1_read(file)] == v1_names


@pytest.mark.parametrize("operation", ["edit", "complete"])
def test_editing_or_marking_line_one_still_keeps_the_bom(file, operation):
    write(file, f"\ufeff{A}\n{B}\n")
    alpha = ids(file)["Alpha Task"]
    if operation == "edit":
        dl.edit_task(file, alpha, NEW, NOW)
    else:
        dl.set_task_completed(file, alpha, True, NOW)
    assert file.read_bytes().startswith(dl._BOM)


def test_remove_of_a_duplicate_removes_the_right_one(file):
    write(file, f"{A} | first\n{B}\n{A} | second\n")
    second = [t["id"] for t in dl.read_deadlines(file, NOW)["tasks"] if t["name"] == "Alpha Task"][1]
    dl.remove_task(file, second, NOW)
    assert file.read_bytes() == f"{A} | first\n{B}\n".encode()


# --- validation -----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("change, field", [
    ({"name": ""}, "name"),
    ({"name": "   "}, "name"),
    ({"name": "x" * 201}, "name"),
    ({"name": "Pipe|Secret"}, "name"),
    ({"name": "Line\nSecret"}, "name"),
    ({"name": "Cr\rSecret"}, "name"),
    ({"name": "Tab\tSecret"}, "name"),
    ({"name": "Nul\x00Secret"}, "name"),
    ({"name": "Del\x7fSecret"}, "name"),
    ({"name": "Next\x85Secret"}, "name"),
    ({"name": "Sep\u2028Secret"}, "name"),
    ({"name": "Bom\ufeffSecret"}, "name"),
    ({"name": "Lone\ud800Secret"}, "name"),
    ({"name": "#HashSecret"}, "name"),
    ({"name": "  #HashSecret"}, "name"),  # leading after stripping
    ({"name": 42}, "name"),
    ({"name": None}, "name"),
    ({"alias": "y" * 61}, "alias"),
    ({"alias": "Al|Secret"}, "alias"),
    ({"alias": "#AliasSecret"}, "alias"),
    ({"alias": "Al\nSecret"}, "alias"),
    ({"alias": None}, "alias"),
    ({"start": "2026-11-20"}, "start"),
    ({"start": "2026-11-20T09:00:00"}, "start"),  # seconds are not what the form sends
    ({"start": "20-11-2026 09:00"}, "start"),
    ({"start": "2026-11-20T9:00"}, "start"),
    ({"start": "2026-11-20T09:00Z"}, "start"),
    ({"start": " 2026-11-20T09:00"}, "start"),
    ({"start": "2026-02-30T09:00"}, "start"),
    ({"start": "2026-11-20T24:00"}, "start"),
    ({"start": "1899-12-31T23:59"}, "start"),
    ({"start": "２０２６-11-20T09:00"}, "start"),  # full-width digits
    ({"start": 20261120}, "start"),
    ({"deadline": "10000-01-01T00:00"}, "deadline"),
    ({"deadline": "9999-12-31T23:30"}, "deadline"),  # + the grace hour overflows: the line could never be read back
    ({"deadline": "2026-11-20T09:00"}, "deadline"),  # equal to the start: not strictly after
    ({"deadline": "2026-11-19T09:00"}, "deadline"),  # before the start
    ({"start": "2026-11-01T09:00", "deadline": "2026-11-12T10:59"}, "deadline"),  # past its grace hour already
])
def test_a_refused_field_is_named_and_its_value_never_appears(file, change, field):
    write(file, f"{A}\n")
    fields = {**NEW, **change}
    before = state(file)
    for attempt in (lambda: dl.add_task(file, fields, NOW), lambda: dl.edit_task(file, ids(file)["Alpha Task"], fields, NOW)):
        with pytest.raises(dl.InvalidTask) as caught:
            attempt()
        assert caught.value.field == field and str(caught.value) == f"invalid {field}"
        assert "Secret" not in repr(caught.value) and "2026" not in repr(caught.value)
    assert state(file) == before and not bak(file).exists()


@pytest.mark.parametrize("fields, field", [
    (None, "body"), ([], "body"), ("text", "body"),
    ({k: v for k, v in NEW.items() if k != "alias"}, "alias"),  # a missing key names that field
    ({k: v for k, v in NEW.items() if k != "start"}, "start"),
    ({**NEW, "status": "COMPLETED"}, "body"),  # an unknown key
])
def test_a_body_that_is_not_the_four_fields_is_refused(file, fields, field):
    with pytest.raises(dl.InvalidTask) as caught:
        dl.add_task(file, fields, NOW)
    assert caught.value.field == field and not file.exists()


@pytest.mark.parametrize("change, stored", [
    ({"name": "x" * 200, "alias": "y" * 60}, f"{'x' * 200} | {'y' * 60}"),
    ({"name": "  Padded  ", "alias": "  a  "}, "Padded | a"),  # stored stripped
    ({"alias": ""}, "Zulu Secret | "),  # an empty alias is allowed
    ({"name": "Has # inside and ünïcode"}, "Has # inside and ünïcode | ZS"),
])
def test_edge_values_are_accepted_and_stored_stripped(file, change, stored):
    dl.add_task(file, {**NEW, **change}, NOW)
    assert file.read_bytes().decode().startswith(stored + " | 2026-11-20 09:00 | 2031-07-19 17:30")


@pytest.mark.parametrize("start, deadline, line_dates", [
    ("2026-11-20 09:00", "2026-11-21 09:00", "2026-11-20 09:00 | 2026-11-21 09:00"),  # a space instead of the T
    ("1900-01-01T00:00", "2026-11-12T11:00", "1900-01-01 00:00 | 2026-11-12 11:00"),  # oldest year; deadline in grace
])
def test_both_date_forms_and_the_oldest_year_are_accepted(file, start, deadline, line_dates):
    dl.add_task(file, {**NEW, "start": start, "deadline": deadline}, NOW)
    assert file.read_bytes() == f"Zulu Secret | ZS | {line_dates}\n".encode()


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(name=hst.text(min_size=1, max_size=40), alias=hst.text(max_size=12))
def test_any_accepted_name_reads_back_the_same_in_v2_and_v1(tmp_path, name, alias):
    path = tmp_path / "prop.txt"
    path.unlink(missing_ok=True)
    try:
        new_id = dl.add_task(path, {**NEW, "name": name, "alias": alias}, NOW)
    except dl.InvalidTask:
        return  # refused input never reaches the file
    listed = dl.read_deadlines(path, NOW)["tasks"]
    assert [(t["id"], t["name"], t["alias"]) for t in listed] == [(new_id, name.strip(), alias.strip())]
    assert [(n, a) for n, a, *_ in v1_read(path)] == [(name.strip(), alias.strip())]


# --- the backup -----------------------------------------------------------------------------------------------------

OPERATIONS = {
    "add": lambda path, clock: dl.add_task(path, NEW, NOW, clock=clock),
    "edit": lambda path, clock: dl.edit_task(path, ids(path)["Alpha Task"], NEW, NOW, clock=clock),
    "remove": lambda path, clock: dl.remove_task(path, ids(path)["Alpha Task"], NOW, clock=clock),
    "complete": lambda path, clock: dl.set_task_completed(path, ids(path)["Alpha Task"], True, NOW, clock=clock),
}


@pytest.mark.parametrize("operation", OPERATIONS)
def test_each_change_first_copies_the_current_file_to_the_backup(file, operation):
    original = f"\ufeff# keep\r\n{A}\r\n{B}".encode()
    write(file, original)
    OPERATIONS[operation](file, lambda: T0)
    assert bak(file).read_bytes() == original and file.read_bytes() != original
    assert leftovers(file.parent) == []


def test_uncomplete_takes_the_backup_too(file):
    write(file, f"{A} | COMPLETED\n")
    dl.set_task_completed(file, ids(file)["Alpha Task"], False, NOW, clock=lambda: T0)
    assert bak(file).read_bytes() == f"{A} | COMPLETED\n".encode()


def test_the_backup_is_kept_for_ten_minutes_then_refreshed_with_the_file_as_it_is_then(file):
    write(file, f"{A}\n")
    clock = [T0]
    dl.add_task(file, NEW, NOW, clock=lambda: clock[0])
    os.utime(bak(file), (T0, T0))  # the backup's mtime is the fake clock's "now"
    first_copy = f"{A}\n".encode()
    assert bak(file).read_bytes() == first_copy
    for seconds in (1, 300, 599, 600):  # within the window: not refreshed
        clock[0] = T0 + seconds
        dl.set_task_completed(file, ids(file)["Zulu Secret"], seconds % 2 == 1, NOW, clock=lambda: clock[0])
        assert bak(file).read_bytes() == first_copy
    before_refresh = file.read_bytes()
    clock[0] = T0 + 601
    dl.remove_task(file, ids(file)["Alpha Task"], NOW, clock=lambda: clock[0])
    assert bak(file).read_bytes() == before_refresh


def test_a_backup_dated_far_in_the_future_counts_as_stale(file):
    write(file, f"{A}\n")
    write(bak(file), b"old")
    os.utime(bak(file), (T0 + 3600, T0 + 3600))
    dl.add_task(file, NEW, NOW, clock=lambda: T0)
    assert bak(file).read_bytes() == f"{A}\n".encode()


def test_a_link_to_a_fresh_file_is_not_a_backup_so_a_real_copy_replaces_the_link(file):
    write(file, f"{A}\n")
    elsewhere = write(file.parent / "elsewhere.txt", b"someone else's file")
    os.utime(elsewhere, (T0, T0))  # "fresh" by the fake clock
    try:
        bak(file).symlink_to(elsewhere)
    except (OSError, NotImplementedError) as exc:  # Windows without Developer Mode or admin rights
        pytest.skip(f"this OS refused to create a symlink ({type(exc).__name__})")
    dl.add_task(file, NEW, NOW, clock=lambda: T0)
    assert not bak(file).is_symlink() and bak(file).read_bytes() == f"{A}\n".encode()
    assert elsewhere.read_bytes() == b"someone else's file"


def test_the_backup_is_judged_without_following_a_link(file, monkeypatch):
    # Portable twin of the symlink test (Windows often refuses to make one): a fresh regular file sits at the backup's
    # path, but lstat says the entry itself is a link, so it must not count as a backup and a real copy is made.
    import stat as stat_module

    write(file, f"{A}\n")
    write(bak(file), b"old")
    os.utime(bak(file), (T0, T0))
    real_lstat = os.lstat

    def lstat(target, *args, **kwargs):
        info = real_lstat(target, *args, **kwargs)
        if not str(target).endswith(".bak"):
            return info
        fields = list(info)
        fields[0] = stat_module.S_IFLNK | 0o777
        return os.stat_result(fields)

    monkeypatch.setattr(dl.os, "lstat", lstat)
    dl.add_task(file, NEW, NOW, clock=lambda: T0)
    assert bak(file).read_bytes() == f"{A}\n".encode()


@pytest.mark.parametrize("operation", OPERATIONS)
def test_a_folder_in_the_backups_place_is_not_a_fresh_backup_so_the_change_is_refused(file, monkeypatch, operation):
    write(file, f"{A}\n{B}\n")
    before = state(file)
    bak(file).mkdir()
    os.utime(bak(file), (T0, T0))  # "fresh" by its mtime: still not a backup
    monkeypatch.setattr(dl, "RETRY_DELAY_S", 0)
    with pytest.raises(dl.DeadlinesUnwritable, match="^backup failed$"):
        OPERATIONS[operation](file, lambda: T0)
    assert state(file) == before and bak(file).is_dir() and leftovers(file.parent) == []


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize("failure", ["mkstemp", "replace", "stat"])
def test_a_backup_that_cannot_be_made_refuses_the_change_and_nothing_changes(file, monkeypatch, operation, failure):
    write(file, f"{A}\n{B}\n")
    before = state(file)
    if failure == "mkstemp":
        real_mkstemp = dl.tempfile.mkstemp
        monkeypatch.setattr(dl.tempfile, "mkstemp", lambda **kw: (_ for _ in ()).throw(OSError("full"))
                            if kw.get("prefix") == ".deadlines-bak-" else real_mkstemp(**kw))
    elif failure == "replace":
        real_replace = os.replace
        monkeypatch.setattr(dl.os, "replace", lambda src, dst: (_ for _ in ()).throw(PermissionError("locked"))
                            if str(dst).endswith(".bak") else real_replace(src, dst))
        monkeypatch.setattr(dl, "RETRY_DELAY_S", 0)
    else:
        write(bak(file), b"old")
        real_lstat = os.lstat
        monkeypatch.setattr(dl.os, "lstat", lambda target, *a, **kw: (_ for _ in ()).throw(PermissionError("denied"))
                            if str(target).endswith(".bak") else real_lstat(target, *a, **kw))
    with pytest.raises(dl.DeadlinesUnwritable, match="^backup failed$"):
        OPERATIONS[operation](file, lambda: T0)
    assert state(file) == before and leftovers(file.parent) == []


# --- the test-run guard (tests/conftest.py): no writer may be aimed at a real deadlines file --------------------------

GUARDED_WRITES = {
    "add": lambda f, archive: dl.add_task(f, NEW, NOW, clock=lambda: T0),
    "edit": lambda f, archive: dl.edit_task(f, "x", NEW, NOW, clock=lambda: T0),
    "remove": lambda f, archive: dl.remove_task(f, "x", NOW, clock=lambda: T0),
    "complete": lambda f, archive: dl.set_task_completed(f, "x", True, NOW, clock=lambda: T0),
    "backup": lambda f, archive: dl._ensure_backup(f, b"x", lambda: T0),
    "swap": lambda f, archive: dl._replace_if_unchanged(f, b"x", None),
    "prune": lambda f, archive: dl.prune_expired(f, archive, NOW),
}


GUARD_CASES = ([(operation, "deadlines.txt") for operation in GUARDED_WRITES]
               + [("prune", "deadlines_archive.txt")]  # only pruning writes the archive
               + [(operation, "deadlines.txt.bak") for operation in ("add", "edit", "remove", "complete", "backup")])


@pytest.mark.parametrize("operation, target", GUARD_CASES)
def test_the_guard_stops_a_writer_aimed_at_a_real_file_before_it_writes(tmp_path, monkeypatch, operation, target):
    monkeypatch.setattr(server, "ROOT", tmp_path)  # "the real project" is a tmp folder here
    real = tmp_path / "deadlines.txt"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if target == "deadlines.txt":
        path, archive = real, elsewhere / "archive.txt"
    elif target == "deadlines_archive.txt":
        path, archive = elsewhere / "deadlines.txt", tmp_path / "deadlines_archive.txt"
    else:  # the file itself is elsewhere; only its backup would land on <ROOT>/deadlines.txt.bak
        path, archive = elsewhere / "deadlines.txt", elsewhere / "archive.txt"
        monkeypatch.setattr(dl, "backup_path", lambda _path: tmp_path / "deadlines.txt.bak")
    if path != real:
        write(path, f"{A}\n")
    with pytest.raises(pytest.fail.Exception, match="aimed at the real"):
        GUARDED_WRITES[operation](path, archive)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["elsewhere"]  # nothing was written in "the project"


def test_the_guard_lets_a_tmp_file_with_the_same_name_through(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path / "project")
    file = write(tmp_path / "deadlines.txt", f"{A}\n")
    dl.add_task(file, NEW, NOW, clock=lambda: T0)
    assert bak(file).exists() and "Zulu Secret" in file.read_text()


def test_the_guard_covers_server_root_and_the_main_checkout_by_path_only(tmp_path, monkeypatch):
    import conftest

    main = tmp_path / "main checkout"
    monkeypatch.setattr(conftest, "_main_checkout_cache", [main])
    real = conftest.real_deadline_paths()
    names = ("deadlines.txt", "deadlines.txt.bak", "deadlines_archive.txt")
    assert {(pathlib.Path(server.ROOT).resolve() / name) for name in names} <= real
    assert {(main / name).resolve() for name in names} <= real
    with pytest.raises(pytest.fail.Exception, match="aimed at the real"):
        dl.add_task(main / "deadlines.txt", NEW, NOW, clock=lambda: T0)
    assert not main.exists()


@pytest.mark.skipif(not (pathlib.Path(__file__).resolve().parent.parent / ".git").exists(),
                    reason="not a git checkout (e.g. a mutation-test copy): the guard falls back to server.ROOT")
def test_in_a_git_checkout_git_names_the_main_checkout():
    from conftest import main_checkout_root

    main = main_checkout_root()
    assert main is not None and (main / ".git").is_dir()  # a worktree's .git is a file; the main checkout's is the folder


# --- concurrency, read-only and locked files ------------------------------------------------------------------------

@pytest.mark.parametrize("operation", ["add", "edit", "remove"])
def test_a_change_between_read_and_swap_starts_again_and_keeps_the_other_edit(file, monkeypatch, operation):
    write(file, f"{A}\n{B}\n")
    target = ids(file)["Alpha Task"]
    real, calls = dl._replace_if_unchanged, []

    def meddle(path, content, original_hash):
        calls.append(1)
        if len(calls) == 1:  # someone (V1) appends a line just before our swap
            with open(path, "ab") as handle:
                handle.write(b"Other | O | 2026-11-12 09:00 | 2026-11-14 09:00\n")
        return real(path, content, original_hash)

    monkeypatch.setattr(dl, "_replace_if_unchanged", meddle)
    if operation == "add":
        dl.add_task(file, NEW, NOW)
    elif operation == "edit":
        dl.edit_task(file, target, NEW, NOW)
    else:
        dl.remove_task(file, target, NOW)
    names = set(ids(file))
    assert len(calls) == 2 and "Other" in names and "Beta Task" in names
    assert ("Zulu Secret" in names) == (operation != "remove") and ("Alpha Task" in names) == (operation == "add")


@pytest.mark.parametrize("operation", ["add", "edit", "remove"])
def test_a_file_that_keeps_changing_is_busy_after_the_retries_and_nothing_is_written(file, monkeypatch, operation):
    write(file, f"{A}\n")
    before = file.read_bytes()
    calls = []
    monkeypatch.setattr(dl, "_replace_if_unchanged", lambda *args: calls.append(1) or False)
    with pytest.raises(dl.DeadlinesBusy):
        OPERATIONS[operation](file, lambda: T0)
    assert len(calls) == dl.RETRY_ATTEMPTS and file.read_bytes() == before


def test_adding_to_a_file_that_appears_meanwhile_starts_again_and_appends_to_it(file, monkeypatch):
    real, calls = dl._replace_if_unchanged, []

    def appear(path, content, original_hash):
        calls.append(original_hash)
        if len(calls) == 1:
            write(path, f"{B}\n")
        return real(path, content, original_hash)

    monkeypatch.setattr(dl, "_replace_if_unchanged", appear)
    dl.add_task(file, NEW, NOW)
    assert calls[0] is None and file.read_bytes() == f"{B}\n{NEW_LINE}\n".encode()


@pytest.mark.parametrize("operation", ["add", "edit", "remove"])
def test_a_read_only_file_is_unwritable_and_unchanged(file, monkeypatch, operation):
    write(file, f"{A}\n")
    write(bak(file), b"fresh")  # a fresh backup: the refusal comes from the file itself
    os.utime(bak(file), (T0, T0))
    monkeypatch.setattr(dl, "RETRY_DELAY_S", 0)
    os.chmod(file, 0o444)
    try:
        before = file.read_bytes()
        if os.name == "nt":  # Windows refuses os.replace onto a read-only file
            with pytest.raises(dl.DeadlinesUnwritable):
                OPERATIONS[operation](file, lambda: T0)
            assert file.read_bytes() == before
        assert leftovers(file.parent) == []
    finally:
        os.chmod(file, 0o644)


@pytest.mark.parametrize("operation", ["add", "edit", "remove"])
def test_a_locked_file_is_unreadable_and_nothing_is_written(file, monkeypatch, operation):
    write(file, f"{A}\n")
    target = ids(file)["Alpha Task"]
    real_read = pathlib.Path.read_bytes
    monkeypatch.setattr(pathlib.Path, "read_bytes", lambda self: (_ for _ in ()).throw(PermissionError("locked"))
                        if self.name == "deadlines.txt" else real_read(self))
    monkeypatch.setattr(dl, "RETRY_DELAY_S", 0)
    calls = {"add": lambda: dl.add_task(file, NEW, NOW), "edit": lambda: dl.edit_task(file, target, NEW, NOW),
             "remove": lambda: dl.remove_task(file, target, NOW)}
    with pytest.raises(dl.DeadlinesUnreadable):
        calls[operation]()
    monkeypatch.undo()
    assert file.read_bytes() == f"{A}\n".encode() and not bak(file).exists()


# --- V1 reads every file these functions write --------------------------------------------------------------------

def test_v1_reads_every_written_file_and_gets_the_expected_tasks(file):
    write(file, f"\ufeff# V1 file\r\n{A} | COMPLETED\r\n\r\n{B}\r\nnot a task\r\n{A}")
    expected = [("Alpha Task", "AL", datetime(2026, 11, 12, 9), datetime(2026, 11, 12, 18), True),
                ("Beta Task", "BE", datetime(2026, 11, 12, 10), datetime(2026, 11, 13, 18), False),
                ("Alpha Task", "AL", datetime(2026, 11, 12, 9), datetime(2026, 11, 12, 18), False)]
    assert v1_read(file) == expected
    zulu = ("Zulu Secret", "ZS", datetime(2026, 11, 20, 9), datetime(2031, 7, 19, 17, 30), False)
    dl.add_task(file, NEW, NOW)
    assert v1_read(file) == [*expected, zulu]
    first_alpha = [t["id"] for t in dl.read_deadlines(file, NOW)["tasks"] if t["name"] == "Alpha Task"][0]
    dl.edit_task(file, first_alpha, {**NEW, "name": "Yankee", "alias": ""}, NOW)
    yankee = ("Yankee", "", datetime(2026, 11, 20, 9), datetime(2031, 7, 19, 17, 30), True)  # the flag stayed
    assert v1_read(file) == [yankee, *expected[1:], zulu]
    dl.remove_task(file, ids(file)["Beta Task"], NOW)
    assert v1_read(file) == [yankee, expected[2], zulu]
    assert file.read_bytes().startswith(b"\xef\xbb\xbf# V1 file\r\n") and b"not a task\r\n" in file.read_bytes()


# --- the routes -----------------------------------------------------------------------------------------------------

def routes_app(tmp_path, content=f"{A}\n{B}\n", **kwargs):
    app, (path, _) = deadline_app(tmp_path, content, **kwargs)
    return app, path


ORIGIN = {"Origin": TAURI}


def send(client, method, path, body=None, headers=ORIGIN, **kwargs):
    return client.request(method, path, json=body, headers=headers, **kwargs)


def test_post_adds_a_task_and_answers_201_with_the_get_body_and_the_new_id(tmp_path):
    app, path = routes_app(tmp_path)
    with TestClient(app) as client:
        response = send(client, "POST", "/api/deadlines", NEW)
        assert response.status_code == 201
        body = response.json()
        assert {k: v for k, v in body.items() if k != "id"} == client.get("/api/deadlines").json()
    assert set(body) == {"tasks", "skipped_lines", "file_found", "generated_at", "id"}
    assert body["id"] == ids(path)["Zulu Secret"] and path.read_bytes() == f"{A}\n{B}\n{NEW_LINE}\n".encode()


def test_put_edits_a_task_and_answers_with_the_body_and_the_new_id(tmp_path):
    app, path = routes_app(tmp_path, f"{A} | COMPLETED\n{B}\n")
    with TestClient(app) as client:
        response = send(client, "PUT", f"/api/deadlines/{ids(path)['Alpha Task']}", NEW)
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == ids(path)["Zulu Secret"] and body["id"] in [t["id"] for t in body["tasks"]]
    assert path.read_bytes() == f"{NEW_LINE} | COMPLETED\n{B}\n".encode()


def test_delete_removes_a_task_and_answers_with_the_body_without_an_id(tmp_path):
    app, path = routes_app(tmp_path)
    with TestClient(app) as client:
        response = send(client, "DELETE", f"/api/deadlines/{ids(path)['Alpha Task']}")
        assert response.status_code == 200 and response.json() == client.get("/api/deadlines").json()
    assert "id" not in response.json() and path.read_bytes() == f"{B}\n".encode()


def route_calls(path):
    target = ids(path)["Alpha Task"]
    return [("POST", "/api/deadlines", NEW), ("PUT", f"/api/deadlines/{target}", NEW), ("DELETE", f"/api/deadlines/{target}", None)]


@pytest.mark.parametrize("which", [0, 1, 2])
@pytest.mark.parametrize("headers, message", [
    ({}, "origin required"),
    ({"Origin": "http://evil.example"}, "origin not allowed"),
    ({"Origin": "null"}, "origin not allowed"),
    ({"Origin": "HTTP://TAURI.LOCALHOST"}, "origin not allowed"),
])
def test_every_route_needs_an_allowed_origin_and_writes_nothing_without_one(tmp_path, which, headers, message):
    app, path = routes_app(tmp_path)
    method, url, body = route_calls(path)[which]
    before = state(path)
    with TestClient(app) as client:
        response = send(client, method, url, body, headers=headers)
    assert response.status_code == 403 and response.json()["detail"]["message"] == message
    assert state(path) == before and not bak(path).exists()


@pytest.mark.parametrize("which", [0, 1, 2])
@pytest.mark.parametrize("headers, error", [([], "no origin"), ([("origin", TAURI), ("origin", TAURI)], "bad origin")])
def test_the_routes_check_the_origin_themselves_even_without_the_middleware(tmp_path, which, headers, error):
    app, path = routes_app(tmp_path)
    app.user_middleware = [m for m in app.user_middleware if m.cls is not server.OriginGuard]
    app.middleware_stack = None
    method, url, body = route_calls(path)[which]
    before = state(path)
    with TestClient(app) as client:
        response = client.request(method, url, json=body, headers=headers)
    assert response.status_code == 403 and response.json()["detail"]["error"] == error and state(path) == before


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_a_body_over_4_kb_is_422_too_large_declared_or_not(tmp_path, method):
    app, path = routes_app(tmp_path)
    url = "/api/deadlines" if method == "POST" else f"/api/deadlines/{ids(path)['Alpha Task']}"
    before = state(path)
    big = ('{"name": "' + "x" * 4100 + '"}').encode()
    with TestClient(app) as client:
        declared = client.request(method, url, content=big, headers={**ORIGIN, "Content-Type": "application/json"})

        def chunks():  # no Content-Length: the size is checked after reading
            yield big

        streamed = client.request(method, url, content=chunks(), headers={**ORIGIN, "Content-Type": "application/json"})
        exact = client.request(method, url, content=b" " * (server.DEADLINES_MAX_BODY - 2) + b"{}",
                               headers={**ORIGIN, "Content-Type": "application/json"})
    for response in (declared, streamed):
        assert response.status_code == 422 and response.json() == {"detail": {"message": "invalid task", "error": "too large"}}
    assert exact.status_code == 422 and exact.json()["detail"]["error"] == "invalid name"  # 4096 bytes is read
    assert state(path) == before


def test_an_endless_chunked_body_is_cut_off_just_past_4_kb_not_read_to_the_end(tmp_path):
    # Straight through ASGI (TestClient reads a request body whole before sending it): the server pulls 1 KB pieces of a
    # body that never ends, and must answer 422 "too large" after the fifth, not keep reading.
    import asyncio

    app, path = routes_app(tmp_path)
    before = state(path)
    pulled, sent = [0], []
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/api/deadlines", "raw_path": b"/api/deadlines", "root_path": "", "query_string": b"",
             "headers": [(b"host", b"127.0.0.1:8000"), (b"origin", TAURI.encode()),
                         (b"content-type", b"application/json")],
             "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8000)}

    async def receive():
        pulled[0] += 1
        if pulled[0] > 50:
            raise AssertionError("the server kept reading")
        return {"type": "http.request", "body": b" " * 1024, "more_body": True}

    async def send(message):
        sent.append(message)

    asyncio.run(asyncio.wait_for(app(scope, receive, send), 30))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert status == 422 and b"too large" in body
    assert pulled[0] == server.DEADLINES_MAX_BODY // 1024 + 1 and state(path) == before


@pytest.mark.parametrize("content, content_type, error", [
    (b"not json", "application/json", "invalid body"),
    (b"\xff\xfe", "application/json", "invalid body"),
    (b"[" * 2000 + b"]" * 2000, "application/json", "invalid body"),  # nested too deeply (under 4 KB)
    (b'["a"]', "application/json", "invalid body"),
    (b'"text"', "application/json", "invalid body"),
    (b"{}", "text/plain", "invalid body"),  # JSON only
    (b"{}", "", "invalid body"),
    (b"{}", "application/json; charset=utf-8", "invalid name"),
    (b'{"name": "Zulu Secret"}', "Application/JSON", "invalid alias"),
])
def test_a_body_that_is_not_a_json_object_is_422_and_names_no_value(tmp_path, content, content_type, error):
    app, path = routes_app(tmp_path)
    before = state(path)
    headers = {**ORIGIN, **({"Content-Type": content_type} if content_type else {})}
    with TestClient(app) as client:
        response = client.post("/api/deadlines", content=content, headers=headers)
    assert response.status_code == 422 and response.json() == {"detail": {"message": "invalid task", "error": error}}
    assert state(path) == before


@pytest.mark.parametrize("change, error", [({"name": "Pipe|Secret"}, "invalid name"), ({"alias": "#Secret"}, "invalid alias"),
                                           ({"start": "2026-11-20"}, "invalid start"),
                                           ({"deadline": "2026-11-19T09:00"}, "invalid deadline")])
def test_a_refused_field_over_http_is_422_naming_the_field_only(tmp_path, change, error):
    app, path = routes_app(tmp_path)
    before = state(path)
    with TestClient(app) as client:
        responses = [send(client, "POST", "/api/deadlines", {**NEW, **change}),
                     send(client, "PUT", f"/api/deadlines/{ids(path)['Alpha Task']}", {**NEW, **change})]
    for response in responses:
        assert response.status_code == 422 and response.json() == {"detail": {"message": "invalid task", "error": error}}
        assert "Secret" not in response.text and "2026" not in response.text
    assert state(path) == before


@pytest.mark.parametrize("task_id", ["zzz-secret-id", "archive"])  # "archive" is the GET route's name, not a task
@pytest.mark.parametrize("method", ["PUT", "DELETE"])
def test_an_unknown_id_is_404_and_is_not_echoed(tmp_path, method, task_id):
    app, path = routes_app(tmp_path)
    before = state(path)
    with TestClient(app) as client:
        response = send(client, method, f"/api/deadlines/{task_id}", NEW if method == "PUT" else None)
    assert response.status_code == 404 and response.json() == {"detail": {"message": "unknown task", "error": None}}
    assert task_id not in response.text and state(path) == before


@pytest.mark.parametrize("raised, status, detail", [
    (dl.DeadlinesBusy, 409, {"message": "deadlines file busy", "error": "file changed"}),
    (dl.TaskNotEditable, 409, {"message": "task line is not UTF-8", "error": "encoding"}),
    (dl.DeadlinesUnwritable("backup failed"), 503, {"message": "deadlines not writable", "error": "backup failed"}),
    (dl.DeadlinesUnwritable("PermissionError"), 503, {"message": "deadlines not writable", "error": "PermissionError"}),
    (dl.DeadlinesUnreadable("permission denied"), 503, {"message": "deadlines unreadable", "error": "permission denied"}),
])
@pytest.mark.parametrize("which", [0, 1, 2])
def test_busy_unwritable_and_unreadable_map_to_409_and_503(tmp_path, monkeypatch, raised, status, detail, which):
    app, path = routes_app(tmp_path)
    method, url, body = route_calls(path)[which]

    def fail(*args, **kwargs):
        raise raised

    for name in ("add_task", "edit_task", "remove_task"):
        monkeypatch.setattr(server, name, fail)
    with TestClient(app) as client:
        response = send(client, method, url, body)
    assert response.status_code == status and response.json() == {"detail": detail}


def test_a_real_backup_failure_over_http_is_503_backup_failed_and_nothing_changes(tmp_path, monkeypatch):
    app, path = routes_app(tmp_path)
    before = state(path)
    real_replace = os.replace
    monkeypatch.setattr(dl.os, "replace", lambda src, dst: (_ for _ in ()).throw(PermissionError("locked"))
                        if str(dst).endswith(".bak") else real_replace(src, dst))
    monkeypatch.setattr(dl, "RETRY_DELAY_S", 0)
    with TestClient(app) as client:
        response = send(client, "POST", "/api/deadlines", NEW)
    assert response.status_code == 503 and response.json()["detail"] == {"message": "deadlines not writable", "error": "backup failed"}
    assert state(path) == before


def test_a_cors_preflight_for_delete_and_put_is_allowed_and_patch_is_not(tmp_path):
    app, path = routes_app(tmp_path)
    url = f"/api/deadlines/{ids(path)['Alpha Task']}"
    with TestClient(app) as client:
        for method in ("DELETE", "PUT", "POST"):
            ok = client.options(url, headers={"Origin": TAURI, "Access-Control-Request-Method": method,
                                              "Access-Control-Request-Headers": "content-type"})
            assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == TAURI
            assert method in ok.headers["access-control-allow-methods"]
        refused = client.options(url, headers={"Origin": TAURI, "Access-Control-Request-Method": "PATCH"})
        assert refused.status_code == 400
    assert state(path)[0] == f"{A}\n{B}\n".encode()


def test_no_log_line_holds_a_name_an_alias_or_a_date_on_success_or_on_any_error(tmp_path, monkeypatch, caplog):
    # Distinctive values: "Kilo" / "KQ" and the year 2033 appear nowhere else in the app's logs.
    secret = {"name": "Kilo Secret Name", "alias": "KQ-alias", "start": "2033-03-03T03:03", "deadline": "2033-04-04T04:04"}
    edited = {**secret, "name": "Lima Secret Name", "alias": "LQ-alias", "deadline": "2033-05-05T05:05"}
    forbidden = ["Kilo", "Lima", "KQ-alias", "LQ-alias", "2033", "Alpha", "Beta", " AL ", "2026-11-12 09:00", "Secret"]
    app, path = routes_app(tmp_path)
    caplog.set_level(logging.DEBUG)  # the root logger: every logger propagates here (server, core, httpx, uvicorn, ...)
    for name in ("", "server", "core", "core.deadlines", "httpx", "uvicorn", "uvicorn.access", "uvicorn.error", "fastapi"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    urls = []
    with TestClient(app) as client:
        def call(method, url, body=None, **kwargs):
            urls.append(url)
            return send(client, method, url, body, **kwargs)

        added = call("POST", "/api/deadlines", secret).json()["id"]
        new_id = call("PUT", f"/api/deadlines/{added}", edited).json()["id"]
        call("DELETE", f"/api/deadlines/{new_id}")
        call("POST", "/api/deadlines", {**secret, "name": "Kilo|Secret"})  # 422
        call("POST", "/api/deadlines", {**secret, "start": "2033-04-04T04:04"}, headers={})  # 403
        call("PUT", "/api/deadlines/000000000000", edited)  # 404
        call("POST", "/api/deadlines", content=b"x" * 5000)  # 422 too large
        monkeypatch.setattr(dl, "_replace_if_unchanged", lambda *args: False)
        call("POST", "/api/deadlines", secret)  # 409
        monkeypatch.undo()
        monkeypatch.setattr(dl.tempfile, "mkstemp", lambda **kw: (_ for _ in ()).throw(OSError("ro")))
        os.utime(bak(path), None)  # fresh: the failure is the main write's
        call("POST", "/api/deadlines", secret)  # 503
    text = "\n".join(f"{r.name} {r.getMessage()} {r.args!r}" for r in caplog.records)
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("deadlines: a task")] == [
        "deadlines: a task added", "deadlines: a task edited", "deadlines: a task removed"]
    assert [needle for needle in forbidden if needle in text] == []
    assert all(re.fullmatch(r"/api/deadlines(/[0-9a-f]{12}(-[0-9]+)?)?", url) for url in urls)  # no data in a path


def test_get_still_needs_no_origin_and_get_on_a_task_path_is_405(tmp_path):
    app, path = routes_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/deadlines").status_code == 200
        assert client.get(f"/api/deadlines/{ids(path)['Alpha Task']}").status_code == 405


def test_a_change_made_at_the_injected_local_time_hides_nothing_listed(tmp_path):
    """The route numbers and validates with the app's local clock (not the machine's): a deadline in the past of the
    real clock but in the future of the injected one is accepted."""
    app, path = routes_app(tmp_path, local_clock=lambda: NOW)
    fields = {**NEW, "start": "2026-11-12T13:00", "deadline": "2026-11-12T14:00"}
    with TestClient(app) as client:
        response = send(client, "POST", "/api/deadlines", fields)
    assert response.status_code == 201 and response.json()["id"] in ids(path).values()
