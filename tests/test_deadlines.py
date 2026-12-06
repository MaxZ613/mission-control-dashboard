import ast
import collections
import logging
import math
import os
import sys
import tempfile
import types
from datetime import date, datetime, timedelta
from pathlib import Path

import children
import pytest
from _needs import needs_v1
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from core import deadlines as dl

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
V1_MODULE = ROOT / "modules" / "deadline_tracker_module.py"
NOW = datetime(2026, 11, 12, 12, 0, 0)  # naive local time, as in V1
HOUR = timedelta(hours=1)
LONG_AGO_NS = 10**9  # written files get this modified time, so "was it rewritten?" is not at the mercy of clock ticks


def iso(dt):
    return dt.astimezone().isoformat()


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M")


def write(tmp_path, content, name="deadlines.txt"):
    path = tmp_path / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    os.utime(path, ns=(LONG_AGO_NS, LONG_AGO_NS))
    return path


def snapshot(path):
    return path.read_bytes(), path.stat().st_mtime_ns


def line(name, start, deadline, alias="A", *extra):
    return " | ".join([name, alias, fmt(start), fmt(deadline), *extra])


def read(tmp_path, text, now=NOW):
    return dl.read_deadlines(write(tmp_path, text), now)


def names(result):
    return [t["name"] for t in result["tasks"]]


@pytest.fixture(autouse=True)
def _no_retry_delay(monkeypatch):
    monkeypatch.setattr(dl, "RETRY_DELAY_S", 0)


# --- V1 extraction via ast (the Tkinter module is never imported) ----------------------------------

def v1_functions(**namespace_extra):
    tree = ast.parse(V1_MODULE.read_text(encoding="utf-8"))
    wanted = {"_parse_datetime", "read_deadlines_file"}
    nodes = [n for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "DeadlineTrackerWidget"
             for n in c.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert {n.name for n in nodes} == wanted
    namespace = {"datetime": datetime, "timedelta": timedelta, "os": os, "sys": sys, **namespace_extra}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(V1_MODULE), "exec"), namespace)
    return namespace["_parse_datetime"], namespace["read_deadlines_file"]


# --- parse_datetime -----------------------------------------------------------------------------------

PARSE_GRID = [
    "2026-11-12 10:00", "2026-11-12 10:00:00", "2026-11-12", "  2026-11-12 10:00  ", "\t2026-11-12\n",
    "2026-11-12 9:05", "2026-1-2", "2026-1-2 3:04", "2026-11-12T10:00", "2026-11-12 10:00:00.5",
    "2026-02-30", "2026-02-29", "2024-02-29 23:59", "2026-13-01", "2026-00-10", "2026-11-31",
    "2026-11-12 24:00", "2026-11-12 23:60", "2026-11-12 10", "2026-11-12 10:00 PM", "2026/11/12",
    "12-11-2026", "11/12/2026", "", " ", "x", "not a date", "2026-11", "2026", "20261112",
    "2026-11-12  10:00", "2026-11-12 10:00:00:00", "٢٠٢٦-11-12", "2026-11-12 10:00 ", "0001-01-01",
    "9999-12-31 23:59:59", "10000-01-01", "-2026-11-12", "+2026-11-12",
]


@needs_v1
def test_parse_datetime_matches_v1_on_a_grid_and_pins_the_formats():
    assert dl.parse_datetime("2026-11-12 10:30") == datetime(2026, 11, 12, 10, 30)
    assert dl.parse_datetime("2026-11-12 10:30:45") == datetime(2026, 11, 12, 10, 30, 45)
    assert dl.parse_datetime("  2026-11-12 \n") == datetime(2026, 11, 12)
    assert dl.parse_datetime("nonsense") is None
    v1_parse, _ = v1_functions()
    assert len(PARSE_GRID) >= 30
    for text in PARSE_GRID:
        assert dl.parse_datetime(text) == v1_parse(None, text), repr(text)


# --- parsing and file access ---------------------------------------------------------------------------

def test_comments_and_blank_lines_are_ignored_and_not_counted(tmp_path):
    result = read(tmp_path, "# comment\n\n   \n#another\nA | a | 2026-11-12 13:00 | 2026-11-12 14:00\n")
    assert names(result) == ["A"] and result["skipped_lines"] == 0 and result["file_found"] is True


@pytest.mark.parametrize(
    "bad_line",
    ["only | three | fields", "no pipes at all", "A | a | 2026-11-12 13:00", "A | a | nope | 2026-11-12 14:00",
     "A | a | 2026-11-12 13:00 | nope", "A | a | | ", "|||"],
)
def test_unusable_lines_are_skipped_and_counted(tmp_path, bad_line):
    result = read(tmp_path, f"{bad_line}\nGood | g | 2026-11-12 13:00 | 2026-11-12 14:00\n")
    assert names(result) == ["Good"] and result["skipped_lines"] == 1


@pytest.mark.parametrize(
    "fifth, completed",
    [("COMPLETED", True), ("DONE", True), ("FINISHED", True), ("TRUE", True), ("completed", True),
     ("  done  ", True), ("tRuE", True), ("", False), ("maybe", False), ("FALSE", False), ("COMPLETE", False)],
)
def test_fifth_field_completed_flags(tmp_path, fifth, completed):
    result = read(tmp_path, f"A | a | 2026-11-12 13:00 | 2026-11-12 14:00 | {fifth}\n")
    assert result["tasks"][0]["completed"] is completed


def test_fields_are_stripped_and_extra_fields_are_ignored(tmp_path):
    result = read(tmp_path, "  Name  |  Al  |  2026-11-12 13:00  |  2026-11-12 14:00  | DONE | six | seven\n")
    task = result["tasks"][0]
    assert (task["name"], task["alias"], task["completed"], result["skipped_lines"]) == ("Name", "Al", True, 0)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
def test_bom_and_line_endings(tmp_path, bom, newline):
    body = newline.join(["First | f | 2026-11-12 13:00 | 2026-11-12 14:00", "Second | s | 2026-11-12 13:00 | 2026-11-12 15:00"])
    result = dl.read_deadlines(write(tmp_path, bom + body.encode() + newline.encode()), NOW)
    assert names(result) == ["First", "Second"]  # a BOM must not end up in the first name


def test_invalid_utf8_is_replaced_not_fatal(tmp_path):
    raw = b"Caf\xe9 | c | 2026-11-12 13:00 | 2026-11-12 14:00\nOK | o | 2026-11-12 13:00 | 2026-11-12 15:00\n"
    result = dl.read_deadlines(write(tmp_path, raw), NOW)
    assert len(result["tasks"]) == 2 and "�" in result["tasks"][0]["name"]


def test_missing_and_empty_files(tmp_path):
    assert dl.read_deadlines(tmp_path / "nope.txt", NOW) == {"tasks": [], "skipped_lines": 0, "file_found": False}
    assert dl.read_archive(tmp_path / "nope.txt") == {"entries": [], "file_found": False}
    assert read(tmp_path, "") == {"tasks": [], "skipped_lines": 0, "file_found": True}
    assert dl.read_archive(write(tmp_path, "", "a.txt")) == {"entries": [], "file_found": True}


def flaky_open(real_open, failures, exc):
    calls = {"n": 0}

    def opener(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise exc
        return real_open(*args, **kwargs)

    return opener, calls


def test_a_permission_error_is_retried_and_a_later_success_is_used(tmp_path, monkeypatch):
    path = write(tmp_path, "A | a | 2026-11-12 13:00 | 2026-11-12 14:00\n")
    opener, calls = flaky_open(open, 2, PermissionError("locked"))
    monkeypatch.setattr(dl, "open", opener, raising=False)
    assert names(dl.read_deadlines(path, NOW)) == ["A"] and calls["n"] == 3


@pytest.mark.parametrize(
    "exc, message, attempts",
    [(PermissionError("locked"), "permission denied", dl.RETRY_ATTEMPTS),  # retried, then given up on
     (IsADirectoryError("dir"), "IsADirectoryError", 1), (OSError("io"), "OSError", 1),
     (NotADirectoryError("x"), "NotADirectoryError", 1)],  # anything else is not retried
)
def test_read_errors_are_unreadable_and_only_permission_errors_are_retried(tmp_path, monkeypatch, exc, message, attempts):
    path = write(tmp_path, "x")
    opener, calls = flaky_open(open, 99, exc)
    monkeypatch.setattr(dl, "open", opener, raising=False)
    with pytest.raises(dl.DeadlinesUnreadable, match=message):
        dl.read_deadlines(path, NOW)
    assert calls["n"] == attempts


# --- sorting and ids -----------------------------------------------------------------------------------------

def test_sorted_by_deadline_nearest_first_and_ties_keep_file_order(tmp_path):
    d = NOW + HOUR
    text = "\n".join([line("Late", NOW, d + 3 * HOUR), line("TieB", NOW, d), line("Soon", NOW, d - HOUR / 2),
                      line("TieA", NOW, d), line("TieC", NOW, d)])
    assert names(read(tmp_path, text)) == ["Soon", "TieB", "TieA", "TieC", "Late"]


def test_the_id_depends_only_on_name_start_and_deadline_and_is_pinned():
    s, d = datetime(2026, 11, 1, 9, 0, 0), datetime(2026, 11, 2, 9, 0, 30)
    base = dl.task_id("Task", s, d)
    assert base == "4e2667ab5396"  # sha1("Task|2026-11-01 09:00:00|2026-11-02 09:00:30")[:12], computed independently
    assert dl.task_id("Task2", s, d) != base and dl.task_id("Task", s, d + timedelta(seconds=1)) != base
    assert dl.task_id("Task", s + timedelta(seconds=1), d) != base  # seconds matter
    assert dl.task_id("Task", s.replace(microsecond=5), d) == base  # sub-second noise does not


def test_marking_completed_or_changing_the_alias_keeps_the_id(tmp_path):
    base = line("Task", NOW, NOW + 5 * HOUR, "x")
    open_id = read(tmp_path, base)["tasks"][0]["id"]
    done = read(tmp_path, base + " | COMPLETED")["tasks"][0]
    renamed_alias = read(tmp_path, line("Task", NOW, NOW + 5 * HOUR, "other"))["tasks"][0]
    assert done["completed"] is True and done["id"] == open_id == renamed_alias["id"]


def test_duplicate_ids_get_suffixes_in_file_order_and_expired_duplicates_do_not_count(tmp_path):
    same = line("Dup", NOW, NOW + 5 * HOUR)
    tasks = read(tmp_path, "\n".join([same, line("Other", NOW, NOW + 6 * HOUR), same, same]))["tasks"]
    base = dl.task_id("Dup", NOW, NOW + 5 * HOUR)
    assert [t["id"] for t in tasks if t["name"] == "Dup"] == [base, base + "-2", base + "-3"]
    assert len({t["id"] for t in tasks}) == 4
    solo = read(tmp_path, line("Dup", NOW, NOW + 5 * HOUR))["tasks"][0]["id"]
    assert solo == base  # a single task never gets a suffix


# --- states, thresholds, seconds -------------------------------------------------------------------------------

def task(start, deadline, now, completed=False):
    return dl.compute_task("T", "t", start, deadline, completed, now)


S = datetime(2026, 11, 12, 10, 0, 0)
D = S + timedelta(hours=4)


@pytest.mark.parametrize(
    "now, state, progress, status",
    [
        (S - timedelta(hours=1), "pending", 1.0, "green"),
        (S, "pending", 1.0, "green"),  # now == start is still pending
        (S + timedelta(seconds=1), "active", 0.9999, "green"),
        (D - timedelta(seconds=1), "active", 0.0001, "red"),
        (D, "grace", 0.0, "red"),  # now == deadline is grace, not active
        (D + timedelta(minutes=59), "grace", 0.0, "red"),
        (D + HOUR, "grace", 0.0, "red"),
    ],
)
def test_state_boundaries(now, state, progress, status):
    result = task(S, D, now)
    assert (result["state"], result["progress"], result["status"]) == (state, progress, status)


@pytest.mark.parametrize("now", [S - HOUR, S, S + HOUR, D, D + timedelta(minutes=30)])
@pytest.mark.parametrize("deadline, completed, expected", [
    (S, False, ("invalid_range", 0.0, "red")), (S - HOUR, False, ("invalid_range", 0.0, "red")),  # invalid range beats the rest
    (D, True, ("completed", 0.0, "completed")), (S, True, ("completed", 0.0, "completed")),  # completed beats everything
    (S - HOUR, True, ("completed", 0.0, "completed")),
])
def test_invalid_range_and_completed_win_over_the_time_based_states(now, deadline, completed, expected):
    result = task(S, deadline, now, completed)
    assert (result["state"], result["progress"], result["status"]) == expected


@pytest.mark.parametrize(
    "remaining_s, status",
    [(7201, "green"), (7200, "yellow"), (1441, "yellow"), (1440, "yellow"), (1439, "red")],  # 0.5 and 0.1 are yellow
)
def test_status_thresholds_by_remaining_seconds(remaining_s, status):
    result = task(S, D, D - timedelta(seconds=remaining_s))
    assert result["state"] == "active" and result["status"] == status


def test_the_seconds_fields_and_the_output_shape():
    before = task(S, D, D - timedelta(seconds=90))
    assert before["remaining_seconds"] == 90.0 and before["grace_remaining_seconds"] == 3690.0
    after = task(S, D, D + timedelta(minutes=10))
    assert after["remaining_seconds"] == -600.0 and after["grace_remaining_seconds"] == 3000.0
    gone = task(S, D, D + HOUR + timedelta(seconds=30))
    assert gone["remaining_seconds"] < 0 and gone["grace_remaining_seconds"] == 0.0  # floored at 0
    result = task(S, D, S + timedelta(seconds=4800, microseconds=123456))
    assert set(result) == {"id", "name", "alias", "start", "deadline", "completed", "state", "progress", "status",
                           "remaining_seconds", "grace_remaining_seconds"}
    assert result["start"] == iso(S) and result["deadline"] == iso(D)
    assert result["progress"] == round(result["progress"], 4) and result["remaining_seconds"] == round(result["remaining_seconds"], 1)


def test_the_grace_boundary_hides_a_task_only_after_the_hour_and_reading_never_writes(tmp_path):
    text = line("OnBoundary", NOW - 5 * HOUR, NOW - HOUR)  # now == deadline + GRACE: still shown
    path = write(tmp_path, text + "\n")
    before = snapshot(path)
    assert names(dl.read_deadlines(path, NOW)) == ["OnBoundary"]
    later = dl.read_deadlines(path, NOW + timedelta(seconds=1))  # one second later: hidden, not "skipped"
    assert later["tasks"] == [] and later["skipped_lines"] == 0
    assert snapshot(path) == before


# --- differential tests against V1 ------------------------------------------------------------------------------

def v1_tasks(path, now):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    parse, read_file = v1_functions(datetime=Frozen)
    pruned = []
    fake = types.SimpleNamespace()
    fake._resolve_filepath = lambda: str(path)
    fake._parse_datetime = lambda text: parse(fake, text)
    fake._prune_expired_from_file = lambda *a: pruned.append(a)  # records only; writes nothing
    return read_file(fake), pruned


@needs_v1
@pytest.mark.parametrize("now_shift", [timedelta(0), timedelta(hours=-48), timedelta(hours=30), timedelta(days=9)])
def test_task_list_matches_v1_on_the_mixed_fixture(tmp_path, now_shift):
    path = write(tmp_path, (FIXTURES / "deadlines_mixed.txt").read_bytes())
    now = NOW + now_shift
    v1, _ = v1_tasks(path, now)
    v2 = dl.read_deadlines(path, now)
    expected = [(t["task_name"], t["alias"], iso(t["start_dt"]), iso(t["deadline_dt"]), t["is_completed"]) for t in v1]
    assert [(t["name"], t["alias"], t["start"], t["deadline"], t["completed"]) for t in v2["tasks"]] == expected


@needs_v1
def test_v1_and_v2_agree_on_what_expired(tmp_path):
    path = write(tmp_path, (FIXTURES / "deadlines_mixed.txt").read_bytes())
    _, pruned = v1_tasks(path, NOW)
    (_, retained, expired) = pruned[0]
    result = dl.prune_expired(path, tmp_path / "archive.txt", NOW)
    assert result["pruned"] == len(expired) == 2  # "Zeta Expired" and "Eta Invalid" (3 h past its deadline)
    assert path.read_bytes() == b"".join(r.encode() for r in retained)  # the same remaining lines V1 would write


# --- the archive -------------------------------------------------------------------------------------------------------

ENTRY_KEYS = {"archived_at", "label", "name", "alias", "start", "deadline", "raw"}


def test_archive_parses_both_real_formats_newest_first_and_every_entry_has_every_key():
    result = dl.read_archive(FIXTURES / "deadlines_archive_sample.txt")
    entries = result["entries"]
    assert result["file_found"] is True and len(entries) == 5 and all(set(e) == ENTRY_KEYS for e in entries)
    # newest first by archived_at; the ones that cannot be dated (no or invalid timestamp) go last, in file order
    assert [e["label"] for e in entries[:3]] == [
        "COMPLETED / PRUNED (>1H POST-DEADLINE)", "COMPLETED (100% Score)", "COMPLETED / PRUNED (>1H POST-DEADLINE)",
    ]
    assert entries[0]["archived_at"] == iso(datetime(2026, 11, 12, 7, 0))
    assert (entries[0]["name"], entries[0]["alias"], entries[0]["start"], entries[0]["deadline"]) == (None,) * 4
    assert entries[1]["archived_at"] == iso(datetime(2026, 11, 11, 9, 30))
    assert (entries[1]["name"], entries[1]["alias"]) == ("Old Beta", "OB")
    assert entries[1]["start"] == iso(datetime(2026, 11, 10, 8)) and entries[1]["deadline"] == iso(datetime(2026, 11, 11, 9))
    assert entries[2]["archived_at"] == iso(datetime(2026, 11, 10, 8)) and entries[2]["name"] == "Old Alpha"
    assert entries[3] == {"archived_at": None, "label": None, "name": None, "alias": None, "start": None,
                          "deadline": None, "raw": "this line is not an archive entry"}
    assert entries[4]["archived_at"] is None and entries[4]["name"] == "Old Gamma"  # matched, but its timestamp is bad


def test_archive_blank_lines_bom_and_unconvertible_dates(tmp_path):
    path = write(tmp_path, b"\xef\xbb\xbf\n[2026-11-01 08:00:00] COMPLETED (100% Score): N | A | 2026-10-31 | 2026-11-01\r\n\r\n")
    entries = dl.read_archive(path)["entries"]
    assert len(entries) == 1 and entries[0]["name"] == "N" and entries[0]["deadline"] == iso(datetime(2026, 11, 1))
    far = write(tmp_path, "[0001-01-01 00:00:00] L: n | a | 0001-01-01 | 9999-12-31 23:59:59\n", "far.txt")
    (entry,) = dl.read_archive(far)["entries"]
    assert (entry["name"], entry["alias"]) == ("n", "a") and entry["archived_at"] is None and entry["start"] is None


V2_LABEL = "COMPLETED / PRUNED (>1H POST-DEADLINE)"
TASK_TAIL = "Meeting | m | 2026-11-10 08:00 | 2026-11-11 09:00"


@pytest.mark.parametrize(
    "text, label, name, alias",
    [
        (f"{V2_LABEL}: Meeting: prep | m | 2026-11-10 08:00 | 2026-11-11 09:00", V2_LABEL, "Meeting: prep", "m"),
        (f"{V2_LABEL}: a: b: c | x | 2026-11-10 08:00 | 2026-11-11 09:00", V2_LABEL, "a: b: c", "x"),
        (f"{V2_LABEL}: {TASK_TAIL}", V2_LABEL, "Meeting", "m"),
        (f"COMPLETED (100% Score): {TASK_TAIL}", "COMPLETED (100% Score)", "Meeting", "m"),
        (f"COMPLETED (Score: 100%): {TASK_TAIL}", "COMPLETED (Score: 100%)", "Meeting", "m"),
        (f"A: B: {TASK_TAIL}", "A: B", "Meeting", "m"),
        (f": {TASK_TAIL}", None, "Meeting", "m"),  # an empty label is null, not ""
    ],
    ids=["v2-name-with-colon", "v2-name-with-colons", "v2", "hand-written", "hand-written-colon", "last-colon", "empty-label"],
)
def test_the_archive_label_split(tmp_path, text, label, name, alias):
    (entry,) = dl.read_archive(write(tmp_path, f"[2026-11-11 09:30:00] {text}\n"))["entries"]
    assert (entry["label"], entry["name"], entry["alias"]) == (label, name, alias)
    assert entry["deadline"] == iso(datetime(2026, 11, 11, 9, 0))


def test_archive_entries_without_a_label_or_with_a_short_task_part(tmp_path):
    path = write(tmp_path, "junk line\n[no colon here] nothing\n[2026-11-11 09:30:00] LABEL: just a name\n"
                           "[2026-11-11 09:30:00] LABEL: a | b\n[bad ts] LABEL: x | y | 2026-01-01 | 2026-01-02\n")
    by_raw = {e["raw"]: e for e in dl.read_archive(path)["entries"]}
    assert by_raw["junk line"]["label"] is None and by_raw["[no colon here] nothing"]["archived_at"] is None
    short = by_raw["[2026-11-11 09:30:00] LABEL: just a name"]
    assert (short["label"], short["name"], short["alias"], short["start"]) == ("LABEL", None, None, None)
    two = by_raw["[2026-11-11 09:30:00] LABEL: a | b"]
    assert (two["name"], two["alias"], two["start"], two["deadline"]) == ("a", "b", None, None)
    assert by_raw["[bad ts] LABEL: x | y | 2026-01-01 | 2026-01-02"]["archived_at"] is None


# --- prune_expired -----------------------------------------------------------------------------------------------------

FIXED_STAMP = "[2026-11-12 12:00:00]"
OLD = line("Old One", NOW - 9 * HOUR, NOW - 3 * HOUR, "o1")
OLD_TWO = line("Old Two", NOW - 9 * HOUR, NOW - 2 * HOUR, "o2")
LIVE = line("Live", NOW - HOUR, NOW + 3 * HOUR, "l")


def prune(tmp_path, content, now=NOW):
    path = write(tmp_path, content)
    archive = tmp_path / "deadlines_archive.txt"
    return path, archive, dl.prune_expired(path, archive, now)


def archive_lines(archive):
    return archive.read_text().splitlines() if archive.exists() else []


def test_nothing_to_prune_touches_nothing_and_a_missing_file_is_fine(tmp_path):
    path = write(tmp_path, LIVE + "\n# c\n")
    archive = tmp_path / "deadlines_archive.txt"
    before = snapshot(path)
    assert dl.prune_expired(path, archive, NOW) == {"pruned": 0}
    assert snapshot(path) == before and not archive.exists() and not list(tmp_path.glob(".deadlines-*"))
    assert dl.prune_expired(tmp_path / "none.txt", tmp_path / "a.txt", NOW) == {"pruned": 0}


def test_expired_lines_are_removed_and_appended_to_the_archive_in_the_v1_format(tmp_path):
    archive = write(tmp_path, "[2020-01-01 00:00:00] COMPLETED (100% Score): Earlier | E | 2020-01-01 | 2020-01-02\n", "deadlines_archive.txt")
    path = write(tmp_path, f"{OLD}\n{LIVE}\n{OLD_TWO} | DONE\n")  # completed tasks expire like any other
    assert dl.prune_expired(path, archive, NOW) == {"pruned": 2}
    assert path.read_bytes() == f"{LIVE}\n".encode()
    assert archive.read_text().splitlines()[1:] == [
        f"{FIXED_STAMP} COMPLETED / PRUNED (>1H POST-DEADLINE): {OLD}",
        f"{FIXED_STAMP} COMPLETED / PRUNED (>1H POST-DEADLINE): {OLD_TWO} | DONE",
    ]
    assert archive.read_text().startswith("[2020-01-01")  # appended, not overwritten


@pytest.mark.parametrize("shift_s, pruned", [(0, 0), (1, 1)])
def test_a_task_is_pruned_only_after_the_grace_hour_has_fully_passed(tmp_path, shift_s, pruned):
    boundary = line("Edge", NOW - 5 * HOUR, NOW - HOUR)
    _, _, result = prune(tmp_path, boundary + "\n", NOW + timedelta(seconds=shift_s))
    assert result == {"pruned": pruned}


def test_other_lines_are_kept_byte_for_byte_and_the_pruned_line_is_archived_as_the_original_bytes(tmp_path):
    keep = [b"# header\r\n", b"\r\n", b"  # indented comment\r\n", b"too | few\r\n", b"Bad | b | nope | 2020-01-01\r\n",
            b"Caf\xe9 | invalid utf8 | 2026-11-12 13:00 | 2026-11-12 15:00\r\n", LIVE.encode() + b"\r\n", b"no newline at end"]
    expired = b"Caf\xe9 | c | 2026-11-12 08:00 | 2026-11-12 09:00 | extra \xff\xfe"
    content = b"\xef\xbb\xbf" + expired + b"\r\n" + b"".join(keep)  # an expired first line carrying a BOM
    path = write(tmp_path, content)
    archive = tmp_path / "a.txt"
    assert dl.prune_expired(path, archive, NOW) == {"pruned": 1}
    assert path.read_bytes() == b"".join(keep)  # CRLF, comments, invalid lines and the missing final newline survive
    assert archive.read_bytes() == f"{FIXED_STAMP} COMPLETED / PRUNED (>1H POST-DEADLINE): ".encode() + expired + b"\n"


@pytest.mark.parametrize(
    "existing, eol",
    [(b"", b"\n"), (b"[2020-01-01 00:00:00] COMPLETED (100% Score): a | b | 2020-01-01 | 2020-01-02\n", b"\n"),
     (b"[2020-01-01 00:00:00] COMPLETED (100% Score): a | b | 2020-01-01 | 2020-01-02\r\n", b"\r\n"),
     (b"[2020-01-01 00:00:00] COMPLETED (100% Score): a | b | 2020-01-01 | 2020-01-02\r\nsecond\n", b"\r\n"),
     (b"no ending at all", b"\n"), (b"crlf first\r\nno ending", b"\r\n")],
)
def test_new_archive_entries_match_the_archives_line_ending_and_never_glue_onto_the_last_line(tmp_path, existing, eol):
    archive = write(tmp_path, existing, "deadlines_archive.txt") if existing else tmp_path / "deadlines_archive.txt"
    path = write(tmp_path, f"{OLD}\n{OLD_TWO}\n")
    dl.prune_expired(path, archive, NOW)
    data = archive.read_bytes()
    new_part = data[len(existing):]
    assert data.startswith(existing) and new_part.endswith(eol) and new_part.count(eol) >= 2
    assert new_part.replace(eol, b"").count(b"\n") == 0 and new_part.replace(eol, b"").count(b"\r") == 0
    if existing and not existing.endswith(b"\n"):
        assert new_part.startswith(eol)  # a separating line break first


def test_an_archived_line_is_not_archived_again_whatever_its_timestamp(tmp_path):
    # already archived under an older timestamp; identical lines within one run; a different label is not a duplicate
    old_stamp = f"[2020-01-01 00:00:00] COMPLETED / PRUNED (>1H POST-DEADLINE): {OLD}\n"
    first = tmp_path / "a"
    first.mkdir()
    archive = write(first, old_stamp, "deadlines_archive.txt")
    assert dl.prune_expired(write(first, f"{OLD}\n{LIVE}\n"), archive, NOW) == {"pruned": 1}
    assert len(archive_lines(archive)) == 1
    second = tmp_path / "b"
    second.mkdir()
    path, archive, result = prune(second, f"{OLD}\n{OLD}\n{LIVE}\n")
    assert result == {"pruned": 2} and len(archive_lines(archive)) == 1 and path.read_bytes() == f"{LIVE}\n".encode()
    third = tmp_path / "c"
    third.mkdir()
    archive = write(third, f"[2020-01-01 00:00:00] COMPLETED (100% Score): {OLD}\n", "deadlines_archive.txt")
    dl.prune_expired(write(third, f"{OLD}\n"), archive, NOW)
    assert len(archive_lines(archive)) == 2


def test_five_aborted_prunes_leave_one_archive_line_and_a_later_success_still_one(tmp_path, monkeypatch):
    path = write(tmp_path, f"{OLD}\n{LIVE}\n")
    archive = tmp_path / "deadlines_archive.txt"
    with monkeypatch.context() as patched:
        patched.setattr(dl.os, "replace", lambda src, dst: (_ for _ in ()).throw(PermissionError("locked")))
        for _ in range(5):
            assert dl.prune_expired(path, archive, NOW) == {"pruned": 0, "aborted": "replace failed"}
    assert len(archive_lines(archive)) == 1
    assert dl.prune_expired(path, archive, NOW + timedelta(minutes=5)) == {"pruned": 1}  # a new timestamp does not matter
    assert len(archive_lines(archive)) == 1 and path.read_bytes() == f"{LIVE}\n".encode()


@pytest.mark.parametrize("scenario", ["edited", "vanished", "locked"])
def test_a_change_or_loss_of_the_file_after_the_archive_write_aborts_the_prune(tmp_path, monkeypatch, scenario):
    path = write(tmp_path, f"{OLD}\n{LIVE}\n")
    archive = tmp_path / "deadlines_archive.txt"
    real_open, real_read = open, Path.read_bytes

    def opener(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if "a" in mode and Path(file) == archive:  # right after we archive, V1 saves / the file goes away
            if scenario == "edited":
                with real_open(path, "ab") as other:
                    other.write(b"# edited meanwhile\n")
            elif scenario == "vanished":
                path.unlink()
        return handle

    reads = {"n": 0}

    def flaky_read(self):
        if scenario == "locked" and self == path:
            reads["n"] += 1
            if reads["n"] >= 2:  # the re-read just before the swap
                raise PermissionError("locked")
        return real_read(self)

    monkeypatch.setattr(dl, "open", opener, raising=False)
    monkeypatch.setattr(Path, "read_bytes", flaky_read)
    assert dl.prune_expired(path, archive, NOW) == {"pruned": 0, "aborted": "file changed"}
    monkeypatch.undo()
    assert OLD in archive.read_text()  # the archived duplicate is accepted; losing a task never is
    assert not list(tmp_path.glob(".deadlines-*"))
    expected = {"edited": f"{OLD}\n{LIVE}\n# edited meanwhile\n".encode(), "locked": f"{OLD}\n{LIVE}\n".encode()}
    assert (path.read_bytes() if path.exists() else None) == expected.get(scenario)


def test_a_change_after_the_temp_file_is_written_still_aborts_the_swap(tmp_path, monkeypatch):
    path = write(tmp_path, f"{OLD}\n{LIVE}\n")
    real_chmod = os.chmod

    def chmod_then_edit(target, mode):  # runs after the temp file is written and closed
        real_chmod(target, mode)
        with open(path, "ab") as other:
            other.write(b"# v1 saved this just now\n")

    monkeypatch.setattr(dl.os, "chmod", chmod_then_edit)
    assert dl.prune_expired(path, tmp_path / "a.txt", NOW) == {"pruned": 0, "aborted": "file changed"}
    assert path.read_bytes() == f"{OLD}\n{LIVE}\n# v1 saved this just now\n".encode() and not list(tmp_path.glob(".deadlines-*"))


def test_the_archive_is_written_first_and_the_temp_file_never_has_v1s_name(tmp_path, monkeypatch):
    path = write(tmp_path, f"{OLD}\n{LIVE}\n")
    archive = tmp_path / "a.txt"
    real_replace, swaps, reads = os.replace, [], []
    real_read = Path.read_bytes

    def spy_replace(src, dst):
        swaps.append((Path(src), Path(dst), archive.read_text() if archive.exists() else None))
        return real_replace(src, dst)

    def spy_read(self):
        if self == path:
            reads.append(sorted(p.name for p in tmp_path.glob(".deadlines-*")))  # temp files at the time of each read
        return real_read(self)

    monkeypatch.setattr(dl.os, "replace", spy_replace)
    monkeypatch.setattr(Path, "read_bytes", spy_read)
    dl.prune_expired(path, archive, NOW)
    (src, dst, archive_at_swap), = swaps
    assert src.name != "deadlines.txt.tmp" and src.name.startswith(".deadlines-") and src.name.endswith(".tmp")
    assert src.parent == path.parent and dst == path and OLD in archive_at_swap  # archived before the swap
    assert reads[0] == [] and reads[-1] != []  # the last check is made after the temp file exists


@pytest.mark.parametrize("denied, aborted", [(99, True), (2, False)])
def test_the_replace_is_retried_on_permission_errors_then_aborts_cleanly_or_succeeds(tmp_path, monkeypatch, denied, aborted):
    path = write(tmp_path, f"{OLD}\n{LIVE}\n")
    before = snapshot(path)
    real_replace, calls = os.replace, []

    def flaky(src, dst):
        calls.append(1)
        if len(calls) <= denied:
            raise PermissionError("locked")
        return real_replace(src, dst)

    monkeypatch.setattr(dl.os, "replace", flaky)
    result = dl.prune_expired(path, tmp_path / "a.txt", NOW)
    if aborted:
        assert result == {"pruned": 0, "aborted": "replace failed"} and len(calls) == dl.RETRY_ATTEMPTS
        assert snapshot(path) == before and not list(tmp_path.glob(".deadlines-*"))  # the temp file is cleaned up
    else:
        assert result == {"pruned": 1} and len(calls) == 3 and path.read_bytes() == f"{LIVE}\n".encode()


def test_a_crash_or_an_unwritable_archive_never_costs_a_task(tmp_path, monkeypatch):
    path = write(tmp_path, f"{OLD}\n{LIVE}\n")
    before = path.read_bytes()
    assert dl.prune_expired(path, tmp_path / "no-such-dir" / "a.txt", NOW) == {"pruned": 0, "aborted": "archive failed"}
    assert path.read_bytes() == before
    archive = tmp_path / "a.txt"
    monkeypatch.setattr(dl.tempfile, "mkstemp", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("power cut")))
    with pytest.raises(RuntimeError):
        dl.prune_expired(path, archive, NOW)
    assert path.read_bytes() == before and OLD in archive.read_text()  # nothing lost; a duplicate would be acceptable


def test_a_chmod_failure_is_ignored(tmp_path, monkeypatch):
    path = write(tmp_path, f"{OLD}\n{LIVE}\n")
    monkeypatch.setattr(dl.os, "chmod", lambda *a, **k: (_ for _ in ()).throw(OSError("no chmod")))
    assert dl.prune_expired(path, tmp_path / "a.txt", NOW) == {"pruned": 1}


@pytest.mark.parametrize("exc, message", [(PermissionError("locked"), "permission denied"), (OSError("io"), "OSError")])
def test_an_unreadable_file_makes_prune_raise_unreadable(tmp_path, monkeypatch, exc, message):
    path = write(tmp_path, "x")
    monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(exc))
    with pytest.raises(dl.DeadlinesUnreadable, match=message):
        dl.prune_expired(path, tmp_path / "a.txt", NOW)


EXTREME_LINES = [
    "Far Future | f | 2026-11-12 | 9999-12-31 23:30",  # deadline + grace overflows
    "Far Past | p | 0001-01-01 | 0001-01-01 10:00",  # astimezone() cannot convert it on Windows
    "Far Start | s | 0001-01-01 | 2026-11-13 10:00",
    "Both Far | b | 9999-12-31 | 9999-12-31 23:59:59",
]


@pytest.mark.parametrize("extreme", EXTREME_LINES)
def test_out_of_range_dates_are_skipped_lines_and_prune_leaves_them_alone(tmp_path, extreme):
    result = read(tmp_path, f"{extreme}\n{LIVE}\n")
    assert names(result) == ["Live"] and result["skipped_lines"] == 1
    path, _, pruned = prune(tmp_path, f"{extreme}\n{OLD}\n{LIVE}\n")
    assert pruned == {"pruned": 1} and path.read_bytes() == f"{extreme}\n{LIVE}\n".encode()


# --- property tests ------------------------------------------------------------------------------------------------------

property_settings = settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])

# every year from 1 to 9999, including the ones that overflow when a grace hour or a UTC offset is applied
EXTREME_DATES = st.dates(min_value=date.min, max_value=date.max).flatmap(
    lambda d: st.sampled_from([f"{d.year:04d}-{d.month:02d}-{d.day:02d}", f"{d.year:04d}-{d.month:02d}-{d.day:02d} 23:30"])
)
LINE_PARTS = st.one_of(
    EXTREME_DATES, st.just("2026-11-12 10:00"), st.just("2026-11-12"), st.just("2026-11-12 10:00:00"), st.just("bad"),
    st.just(""), st.text(max_size=8), st.sampled_from(["DONE", "TRUE", "COMPLETED", "no"]),
)
FILE_TEXT = st.lists(
    st.one_of(st.text(max_size=40), st.lists(LINE_PARTS, min_size=0, max_size=7).map(" | ".join),
              st.sampled_from(["# c", "", "  ", "﻿"])),
    max_size=15,
).map("\n".join)


@property_settings
@given(content=st.one_of(FILE_TEXT, st.binary(max_size=200)))
def test_property_arbitrary_files_never_raise_and_results_are_well_formed(content):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "deadlines.txt"
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        result = dl.read_deadlines(path, NOW)
    assert set(result) == {"tasks", "skipped_lines", "file_found"} and result["skipped_lines"] >= 0
    deadlines = [t["deadline"] for t in result["tasks"]]
    assert [datetime.fromisoformat(d) for d in deadlines] == sorted(datetime.fromisoformat(d) for d in deadlines)
    pairs = {"completed": {"completed"}, "invalid_range": {"red"}, "pending": {"green"}, "grace": {"red"},
             "active": {"green", "yellow", "red"}}
    ids = [t["id"] for t in result["tasks"]]
    assert len(ids) == len(set(ids))
    for t in result["tasks"]:
        assert 0.0 <= t["progress"] <= 1.0 and math.isfinite(t["remaining_seconds"])
        assert t["status"] in pairs[t["state"]] and t["grace_remaining_seconds"] >= 0
        assert datetime.fromisoformat(t["deadline"]).replace(tzinfo=None) + HOUR >= NOW


TASK_LINES = st.builds(
    lambda name, a, offset_min, length_min, flag: (
        f"{name} | {a} | {fmt(NOW + timedelta(minutes=offset_min - length_min))} | {fmt(NOW + timedelta(minutes=offset_min))}"
        + (f" | {flag}" if flag else "")
    ),
    st.text(alphabet="abcXYZ 01", min_size=1, max_size=8).map(str.strip).filter(bool),
    st.sampled_from(["a", "b", ""]), st.integers(-300, 300), st.integers(1, 600), st.sampled_from(["", "DONE", "x"]),
)
EXTREME_TASK_LINES = st.builds(
    lambda name, start, deadline: f"{name} | n | {start} | {deadline}",
    st.sampled_from(["x1", "x2", "x3"]), EXTREME_DATES, EXTREME_DATES,
)


@property_settings
@given(
    lines=st.lists(st.one_of(TASK_LINES, EXTREME_TASK_LINES), max_size=12),
    extras=st.lists(st.sampled_from(["# note", "", "junk | x"]), max_size=4),
)
def test_property_prune_never_loses_a_line(lines, extras):
    original = [*lines, *extras]
    with tempfile.TemporaryDirectory() as tmp:
        path, archive = Path(tmp) / "deadlines.txt", Path(tmp) / "archive.txt"
        path.write_text("\n".join(original) + ("\n" if original else ""), encoding="utf-8", newline="")
        result = dl.prune_expired(path, archive, NOW)
        kept = path.read_text(encoding="utf-8").splitlines()
        archived = set()
        if archive.exists():
            archived = {a.split(": ", 1)[1] for a in archive.read_text(encoding="utf-8").splitlines()}
        again = dl.prune_expired(path, archive, NOW)  # nothing expired is left behind
    removed = collections.Counter(original) - collections.Counter(kept)
    assert "aborted" not in result and result["pruned"] == sum(removed.values()) and again == {"pruned": 0}
    assert not collections.Counter(kept) - collections.Counter(original)  # nothing is invented
    assert set(removed) == archived  # every removed line is archived (identical lines once)
    for text in archived:  # only tasks past their grace hour are ever removed
        assert NOW > dl.parse_datetime(text.split("|")[3]) + HOUR


@property_settings
@given(
    entries=st.lists(
        st.builds(
            lambda ts, label, name, a, b: f"[{ts}] {label}: {name} | x | {a} | {b}",
            st.one_of(EXTREME_DATES, st.just("2026-11-12 10:00:00"), st.text(max_size=6)),
            st.sampled_from(["COMPLETED (100% Score)", "COMPLETED (Score: 100%)", "L"]),
            st.text(max_size=5), EXTREME_DATES, EXTREME_DATES,
        ),
        max_size=8,
    )
)
def test_property_archive_entries_always_have_every_key(entries):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "archive.txt"
        path.write_text("\n".join(entries) + "\n", encoding="utf-8")
        result = dl.read_archive(path)
    assert all(set(e) == ENTRY_KEYS for e in result["entries"])


# --- logging and isolation -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("scenario", ["retry", "prune-file-changed", "prune-replace-failed"])
def test_retries_and_prune_aborts_log_a_warning_and_never_a_task_name(tmp_path, monkeypatch, caplog, scenario):
    secret = "SecretTaskName"
    path = write(tmp_path, f"{secret} | s | 2026-11-12 08:00 | 2026-11-12 09:00\n{LIVE}\n")
    if scenario == "retry":
        opener, _ = flaky_open(open, 1, PermissionError("locked"))
        monkeypatch.setattr(dl, "open", opener, raising=False)
    elif scenario == "prune-replace-failed":
        monkeypatch.setattr(dl.os, "replace", lambda s, d: (_ for _ in ()).throw(PermissionError("locked")))
    else:
        real_chmod = os.chmod
        monkeypatch.setattr(dl.os, "chmod", lambda t, m: (real_chmod(t, m), path.write_bytes(path.read_bytes() + b"#\n")))
    with caplog.at_level(logging.DEBUG, logger="core.deadlines"):
        dl.read_deadlines(path, NOW) if scenario == "retry" else dl.prune_expired(path, tmp_path / "a.txt", NOW)
    assert any(r.name == "core.deadlines" and r.levelno == logging.WARNING for r in caplog.records)
    assert secret not in caplog.text


def test_core_deadlines_imports_only_the_stdlib():
    code = (
        "import core.deadlines, sys; "
        "bad = [m for m in ('fastapi', 'starlette', 'yfinance', 'requests', 'customtkinter') if m in sys.modules]; "
        "assert not bad, bad; assert not any(m == 'modules' or m.startswith('modules.') for m in sys.modules)"
    )
    result = children.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_a_temp_file_that_cannot_be_created_is_an_abort_not_an_exception(tmp_path, monkeypatch):
    path = write(tmp_path, f"{OLD}\n{LIVE}\n")
    before = path.read_bytes()
    monkeypatch.setattr(dl.tempfile, "mkstemp", lambda *a, **k: (_ for _ in ()).throw(PermissionError("read-only folder")))
    assert dl.prune_expired(path, tmp_path / "a.txt", NOW) == {"pruned": 0, "aborted": "temp failed"}
    assert path.read_bytes() == before and not list(tmp_path.glob(".deadlines-*"))
