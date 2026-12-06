"""core/pipeline_log.py and GET /api/pipeline-log. Every file here is a made-up one under tmp_path: the real log is
never read, printed or quoted (it holds real activity text)."""

import asyncio
import builtins
import json
import logging
import os
import re
import stat
import threading
import time
from pathlib import Path

import httpx2
import pytest
from fastapi.testclient import TestClient
from helpers import make_app, wait_until
from hypothesis import HealthCheck, example, find, given, settings
from hypothesis import strategies as st

import server
from core import pipeline_log
from core.pipeline_log import MAX_ENTRY_CHARS, read_log

BASE = "[10:00:01] [A] [B] hello\n[10:00:02] [C] world\n"


@pytest.fixture(autouse=True)
def _fresh_error_state():
    pipeline_log._last_error = None


def put(tmp_path, data, name="pipeline.log"):
    path = tmp_path / name
    path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
    return path


def shape(result):
    return [(e["time"], e["tags"], e["message"]) for e in result["entries"]]


# --- hostile input ---------------------------------------------------------------------------------------------------------

TWO = [("10:00:01", ["A", "B"], "hello"), ("10:00:02", ["C"], "world")]
ROWS = {
    "utf-8": (BASE.encode(), {}, TWO),
    "utf-16-le without BOM": (BASE.encode("utf-16-le"), {}, TWO),
    "utf-16-le with BOM": (("\ufeff" + BASE).encode("utf-16-le"), {}, TWO),
    "utf-16-be without BOM": (BASE.encode("utf-16-be"), {}, TWO),
    "utf-8 with BOM": (b"\xef\xbb\xbf" + BASE.encode(), {}, TWO),
    "CRLF": (BASE.replace("\n", "\r\n").encode(), {}, TWO),
    "LF only": (BASE.encode(), {}, TWO),
    "lone CR": (BASE.replace("\n", "\r").encode(), {}, TWO),
    "invalid UTF-8 bytes": (b"[10:00:01] bad \xff\xfe bytes\n", {}, [("10:00:01", [], "bad \ufffd\ufffd bytes")]),
    "a NUL in the middle of a line": (b"[10:00:01] he\x00llo\n", {}, [("10:00:01", [], "hello")]),
    "only blank lines": (b"\n  \n\t\r\n\n", {}, []),
    "empty": (b"", {}, []),
    "fragments before the first timestamp": (b"orphan\nmore\n[10:00:01] a\ncont\n", {},
                                             [(None, [], "orphan more"), ("10:00:01", [], "a cont")]),
    "[99:99:99] starts an entry but is not a time": (b"[99:99:99] [X] y\n[10:00:02] z\n", {},
                                                     [(None, [], "[99:99:99] [X] y"), ("10:00:02", [], "z")]),
    "unclosed brackets": (b"[10:00:01] [TAG no close\n", {}, [("10:00:01", [], "[TAG no close")]),
    "a 40-character tag ends the tags": (("[10:00:01] [" + "x" * 40 + "] msg\n").encode(), {},
                                         [("10:00:01", [], "[" + "x" * 40 + "] msg")]),
    "40 tags": (("[10:00:01] " + " ".join(f"[t{n}]" for n in range(40)) + " end\n").encode(), {},
                [("10:00:01", [f"t{n}" for n in range(16)], " ".join(f"[t{n}]" for n in range(16, 40)) + " end")]),
    "ANSI escapes are kept": (b"[10:00:01] \x1b[31mred\x1b[0m\ttab\n", {}, [("10:00:01", [], "\x1b[31mred\x1b[0m\ttab")]),
    "a 1 MB line with no newline": (b"[10:00:01] " + b"x" * 1_000_000, {"max_bytes": 2_000_000},
                                    [("10:00:01", [], "x" * MAX_ENTRY_CHARS + "…")]),
}


@pytest.mark.parametrize("name", list(ROWS))
def test_hostile_and_odd_files_parse_to_the_expected_entries_and_never_raise(tmp_path, name):
    data, kwargs, expected = ROWS[name]
    result = read_log(put(tmp_path, data), **kwargs)
    assert result["error"] is None and result["file_found"] is True
    assert shape(result) == expected and result["total"] == len(expected)
    for entry in result["entries"]:
        assert len(entry["raw"]) <= MAX_ENTRY_CHARS + 1 and len(entry["message"]) <= MAX_ENTRY_CHARS + 1
        assert len(entry["tags"]) <= 16 and all(len(tag) <= 32 for tag in entry["tags"])
    json.dumps(result, allow_nan=False).encode("utf-8")


def test_a_one_megabyte_line_in_the_default_window_is_a_partial_line_and_is_dropped(tmp_path):
    result = read_log(put(tmp_path, b"[10:00:01] " + b"x" * 1_000_000))
    assert result["entries"] == [] and result["truncated"] is True and result["error"] is None


def test_fragments_are_re_joined_exactly_as_v1_does_with_the_time_tags_and_message_split(tmp_path):
    text = "[11:22:33] [SRC] [LVL] first part\n   second part  \n\n\tthird\n[11:22:34] [SRC] next\n"
    (entry, nxt) = read_log(put(tmp_path, text))["entries"]
    assert entry == {"raw": "[11:22:33] [SRC] [LVL] first part second part third", "time": "11:22:33",
                     "tags": ["SRC", "LVL"], "message": "first part second part third"}
    assert nxt == {"raw": "[11:22:34] [SRC] next", "time": "11:22:34", "tags": ["SRC"], "message": "next"}
    odd = read_log(put(tmp_path, "[1:2:3] not a stamp\n[10:00:00] ok\n"))["entries"]  # one digit is not a stamp
    assert [(e["time"], e["raw"]) for e in odd] == [(None, "[1:2:3] not a stamp"), ("10:00:00", "[10:00:00] ok")]


@pytest.mark.parametrize("stamp, valid", [("00:00:00", True), ("23:59:59", True), ("24:00:00", False), ("12:60:00", False),
                                          ("12:00:60", False), ("99:99:99", False)])
def test_only_a_valid_clock_time_becomes_the_time_field_but_any_stamp_starts_an_entry(tmp_path, stamp, valid):
    (entry,) = read_log(put(tmp_path, f"[{stamp}] [T] m\n"))["entries"]
    assert entry["time"] == (stamp if valid else None)
    assert entry["tags"] == (["T"] if valid else []) and entry["raw"] == f"[{stamp}] [T] m"


# --- the tail window ---------------------------------------------------------------------------------------------------------

def lines_of(count):
    return [f"[10:{n // 60:02d}:{n % 60:02d}] [T] entry {n} é" for n in range(count)]


def test_a_file_bigger_than_the_window_is_truncated_drops_the_partial_first_line_and_counts_what_was_read(tmp_path):
    lines = lines_of(50)
    path = put(tmp_path, "\n".join(lines) + "\n")
    result = read_log(path, limit=1000, max_bytes=300)
    kept = [e["raw"] for e in result["entries"]]
    assert result["truncated"] is True and 0 < len(kept) < 50
    assert kept == lines[-len(kept):]  # only whole lines, the newest ones, oldest first
    assert result["total"] == len(kept)  # a lower bound on the file's real count
    assert read_log(path, limit=3, max_bytes=300)["entries"][-1]["raw"] == lines[-1]
    assert read_log(path, limit=3, max_bytes=300)["total"] == len(kept)  # total is before the limit
    whole = read_log(path, limit=1000, max_bytes=10**6)
    assert whole["truncated"] is False and whole["total"] == 50


def test_a_window_edge_that_splits_a_multibyte_character_never_shows_a_replacement_character(tmp_path):
    lines = lines_of(20)
    path = put(tmp_path, "\n".join(lines) + "\n")
    for max_bytes in range(1, len("\n".join(lines).encode()) + 5):  # every possible edge, including inside an é
        result = read_log(path, limit=500, max_bytes=max_bytes)
        assert all("\ufffd" not in entry["raw"] for entry in result["entries"]), max_bytes
        assert [e["raw"] for e in result["entries"]] == lines[len(lines) - len(result["entries"]):]


def test_a_window_that_starts_exactly_at_a_line_start_keeps_that_line(tmp_path):
    lines = lines_of(5)
    data = "\n".join(lines) + "\n"
    path = put(tmp_path, data)
    tail = "\n".join(lines[3:]) + "\n"
    result = read_log(path, max_bytes=len(tail.encode()))
    assert [e["raw"] for e in result["entries"]] == lines[3:] and result["truncated"] is True


# --- limit -----------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("limit, expected", [(0, 1), (1, 1), (5, 5), (500, 500), (501, 500), (10**9, 500), (-3, 1),
                                             ("7", 7), ("abc", 100), (None, 100), (2.9, 2)])
def test_limit_is_clamped_to_1_500_and_the_newest_entries_come_back_oldest_first(tmp_path, limit, expected):
    lines = [f"[10:00:00] [T] n{n}" for n in range(600)]
    result = read_log(put(tmp_path, "\n".join(lines) + "\n"), limit)
    assert len(result["entries"]) == expected and result["total"] == 600
    assert [e["message"] for e in result["entries"]] == [f"n{n}" for n in range(600 - expected, 600)]


# --- missing file, read-only ----------------------------------------------------------------------------------------------------

def test_a_missing_file_is_a_normal_state_and_neither_the_file_nor_its_directory_is_created(tmp_path):
    path = tmp_path / "no-such-dir" / "pipeline.log"
    result = read_log(path)
    assert (result["file_found"], result["entries"], result["total"], result["error"], result["truncated"]) == (False, [], 0, None, False)
    assert result["max_buffer"] == 100 and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", result["read_at"])
    assert not path.exists() and not path.parent.exists()


def test_read_log_only_ever_opens_the_file_in_rb_mode_and_calls_nothing_that_changes_files(tmp_path, monkeypatch):
    path = put(tmp_path, BASE)
    opened, mutated = [], []
    real_open = builtins.open

    def spy_open(file, mode="r", *args, **kwargs):
        opened.append((str(file), mode))
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy_open)
    for owner, name in [(os, "replace"), (os, "remove"), (os, "unlink"), (os, "rename"), (os, "truncate"), (os, "makedirs"),
                        (os, "mkdir"), (Path, "write_text"), (Path, "write_bytes"), (Path, "unlink"), (Path, "touch"), (Path, "mkdir")]:
        monkeypatch.setattr(owner, name, lambda *a, _n=name, **k: mutated.append(_n))
    monkeypatch.setattr(Path, "open", lambda self, mode="r", *a, **k: (mutated.append("Path.open"), real_open(self, mode))[1])
    read_log(path)
    read_log(tmp_path / "missing.log")
    assert mutated == []
    assert opened and all(mode == "rb" for _, mode in opened)  # the only open is a binary read


def test_a_read_only_file_is_read_fine(tmp_path):
    path = put(tmp_path, BASE)
    path.chmod(stat.S_IREAD)
    try:
        assert shape(read_log(path)) == TWO
    finally:
        path.chmod(stat.S_IWRITE | stat.S_IREAD)  # so pytest can clean up the temp directory


# --- retry and errors ----------------------------------------------------------------------------------------------------------------

def test_an_empty_file_that_gains_content_between_the_two_attempts_is_read_on_the_retry(tmp_path, monkeypatch):
    path = put(tmp_path, b"")
    sleeps = []
    monkeypatch.setattr(pipeline_log.time, "sleep", lambda seconds: (sleeps.append(seconds), path.write_text(BASE))[0])
    result = read_log(path)
    assert shape(result) == TWO and result["error"] is None and sleeps == [pipeline_log.RETRY_DELAY_S]


def test_a_file_that_stays_empty_is_an_empty_result_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline_log.time, "sleep", lambda seconds: None)
    result = read_log(put(tmp_path, b""))
    assert (result["file_found"], result["entries"], result["error"]) == (True, [], None)


def raising_open(real_open, exc, times):
    state = {"left": times}

    def fake(file, mode="r", *args, **kwargs):
        if mode == "rb" and str(file).endswith("pipeline.log") and state["left"] > 0:
            state["left"] -= 1
            raise exc
        return real_open(file, mode, *args, **kwargs)

    return fake


def test_a_sharing_violation_once_is_retried_and_twice_is_an_error_without_the_path_or_the_message(tmp_path, monkeypatch):
    path = put(tmp_path, BASE)
    secret = PermissionError(13, "denied for C:\\Users\\someone\\private\\pipeline.log")
    sleeps = []
    monkeypatch.setattr(pipeline_log.time, "sleep", sleeps.append)
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", raising_open(real_open, secret, 1))
    assert shape(read_log(path)) == TWO and sleeps == [0.05]  # one failure, then success
    sleeps.clear()
    monkeypatch.setattr(builtins, "open", raising_open(real_open, secret, 2))
    result = read_log(path)
    assert result["error"] == "read failed: PermissionError" and result["entries"] == [] and result["file_found"] is True
    assert "private" not in json.dumps(result) and "denied" not in json.dumps(result) and sleeps == [0.05]


def test_any_other_os_error_is_reported_by_type_only_with_no_retry(tmp_path, monkeypatch):
    path = put(tmp_path, BASE)
    sleeps = []
    monkeypatch.setattr(pipeline_log.time, "sleep", sleeps.append)
    monkeypatch.setattr(builtins, "open", raising_open(builtins.open, OSError(5, "boom at C:\\secret\\pipeline.log"), 5))
    result = read_log(path)
    assert result["error"] == "read failed: OSError" and "secret" not in json.dumps(result) and sleeps == []


def test_a_repeated_read_error_logs_one_warning_until_the_reason_changes_and_then_clears(tmp_path, monkeypatch, caplog):
    path = put(tmp_path, BASE)
    monkeypatch.setattr(pipeline_log.time, "sleep", lambda seconds: None)
    real = builtins.open
    with caplog.at_level(logging.INFO, logger="core.pipeline_log"):
        monkeypatch.setattr(builtins, "open", raising_open(real, OSError(5, "x"), 100))
        for _ in range(4):
            read_log(path)
        monkeypatch.setattr(builtins, "open", raising_open(real, PermissionError(13, "y"), 100))
        read_log(path)
        read_log(path)
        monkeypatch.setattr(builtins, "open", real)
        read_log(path)  # a success logs nothing and resets the state
        monkeypatch.setattr(builtins, "open", raising_open(real, OSError(5, "x"), 100))
        read_log(path)
    assert [r.levelno for r in caplog.records if r.name == "core.pipeline_log"] == [logging.WARNING] * 3
    assert "x" not in " ".join(r.getMessage() for r in caplog.records).replace("OSError", "")  # type only, never the text


def test_a_writer_rewriting_the_file_v1_style_never_makes_a_read_fail_or_raise(tmp_path):
    path = put(tmp_path, BASE)
    stop = threading.Event()
    lines = "".join(f"[10:00:{n % 60:02d}] [T] line {n}\n" for n in range(100))

    def writer():
        while not stop.is_set():
            try:
                with open(path, "w", encoding="utf-8") as handle:  # truncates first: a reader can see it empty
                    handle.write(lines)
            except OSError:
                pass  # (Windows: the reader had it open)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        for _ in range(200):
            assert time.monotonic() < deadline
            result = read_log(path)
            assert isinstance(result["entries"], list) and isinstance(result["total"], int) and result["file_found"] is True
            assert result["error"] in (None, "read failed: PermissionError")  # a sharing violation twice in a row is allowed
            assert all(isinstance(e["raw"], str) and isinstance(e["tags"], list) for e in result["entries"])
    finally:
        stop.set()
        thread.join(5)


# --- the route -----------------------------------------------------------------------------------------------------------------------

def test_the_route_returns_the_documented_body_with_200_for_a_present_a_missing_and_an_empty_file(tmp_path):
    present = put(tmp_path, BASE)
    with TestClient(make_app(pipeline_log_path=present)) as client:
        response = client.get("/api/pipeline-log")
        body = response.json()
        limited = client.get("/api/pipeline-log?limit=1").json()
    assert response.status_code == 200 and set(body) == {"entries", "total", "max_buffer", "file_found", "truncated", "read_at", "error"}
    assert shape(body) == TWO and body["total"] == 2 and body["file_found"] is True and body["truncated"] is False
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", body["read_at"])
    assert [e["message"] for e in limited["entries"]] == ["world"] and limited["total"] == 2
    with TestClient(make_app(pipeline_log_path=tmp_path / "nope.log")) as client:
        missing = client.get("/api/pipeline-log")
    assert missing.status_code == 200 and missing.json()["file_found"] is False and not (tmp_path / "nope.log").exists()


@pytest.mark.parametrize("query, count", [("limit=0", 1), ("limit=2", 2), ("limit=500", 500), ("limit=501", 500), ("limit=-4", 1), ("", 100)])
def test_the_route_clamps_limit_and_a_non_integer_limit_is_the_frameworks_422(tmp_path, query, count):
    path = put(tmp_path, "".join(f"[10:00:00] [T] n{n}\n" for n in range(600)))
    with TestClient(make_app(pipeline_log_path=path)) as client:
        assert len(client.get(f"/api/pipeline-log?{query}").json()["entries"]) == count
        assert client.get("/api/pipeline-log?limit=abc").status_code == 422


def test_the_path_is_never_taken_from_the_request(tmp_path):
    decoy = put(tmp_path, BASE, "decoy.log")
    with TestClient(make_app(pipeline_log_path=tmp_path / "configured.log")) as client:
        for query in (f"path={decoy}", f"pipeline_log_path={decoy}", f"file={decoy}"):
            body = client.get(f"/api/pipeline-log?{query}").json()
            assert body["file_found"] is False and body["entries"] == []


def test_a_slow_log_read_does_not_block_the_event_loop(tmp_path, monkeypatch):
    def slow_read(path, limit):
        time.sleep(0.4)  # stands in for a locked file and the retry
        return {"entries": [], "total": 0, "max_buffer": 100, "file_found": False, "truncated": False, "read_at": "x", "error": None}

    monkeypatch.setattr(server, "read_log", slow_read)
    app = make_app()

    async def scenario():
        gaps, stop = [], asyncio.Event()

        async def ticker():
            last = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        watcher = asyncio.ensure_future(ticker())
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test") as client:
            slow, health = await asyncio.gather(client.get("/api/pipeline-log"), client.get("/api/health"))
        stop.set()
        await watcher
        assert slow.status_code == 200 and health.status_code == 200
        assert max(gaps) < 0.25, f"the loop stalled for {max(gaps):.2f}s"

    asyncio.run(asyncio.wait_for(scenario(), 20))


# --- property ---------------------------------------------------------------------------------------------------------------------------

PIECES = [b"\x00", b"[12:34:56]", b"\n", b"\r", b"\r\n", b" [TAG]", b"[", b"]", b"x" * 40, b"\xff", "é".encode(), b"[99:99:99]", b"\x1b[0m", b" "]
DATA = st.one_of(st.binary(max_size=300), st.lists(st.sampled_from(PIECES), max_size=80).map(b"".join))


@settings(max_examples=250, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(data=DATA, limit=st.integers(-5, 700), window=st.sampled_from([TAIL_WINDOW := 10**6, 16, 64]))
@example(data=b"[12:34:56] [A] x\n\x00[12:34:56]\r\n junk [", limit=3, window=10**6)
@example(data=b"\x00\x00[12:34:56] [" + b"y" * 40 + b"]\n" * 3, limit=500, window=16)
def test_arbitrary_bytes_give_a_valid_bounded_json_serializable_result(tmp_path, data, limit, window):
    result = read_log(put(tmp_path, data), limit, max_bytes=window)
    assert result["error"] is None and result["file_found"] is True
    assert len(result["entries"]) <= max(1, min(500, limit)) and result["total"] >= len(result["entries"])
    for entry in result["entries"]:
        assert len(entry["raw"]) <= MAX_ENTRY_CHARS + 1 and len(entry["message"]) <= MAX_ENTRY_CHARS + 1
        assert len(entry["tags"]) <= 16 and all(0 < len(tag) <= 32 for tag in entry["tags"])
        assert entry["time"] is None or re.fullmatch(r"\d\d:\d\d:\d\d", entry["time"])
    json.dumps(result, allow_nan=False).encode("utf-8")


def test_the_generator_produces_nuls_timestamps_newlines_and_fragments():
    # The step 4 lesson: the property is only as good as its generator.
    for needle in (b"\x00", b"[12:34:56]", b"\n", b"[99:99:99]", b"\xff"):
        find(DATA, lambda data, n=needle: n in data, settings=settings(max_examples=2000, database=None))
    find(DATA, lambda d: b"\x00" in d and b"[12:34:56]" in d and b"\n" in d, settings=settings(max_examples=3000, database=None))


def test_the_log_path_is_built_from_the_home_folder_not_a_fixed_account():
    # portability (2026-11-25): the path follows whoever runs it; no user name is written into the module
    assert pipeline_log.PIPELINE_LOG_PATH == Path.home() / ".gemini" / "antigravity" / "scratch" / "pipeline.log"
    source = Path(pipeline_log.__file__).read_text(encoding="utf-8")
    assert not re.search(r"Users[\/]+\w", source)
