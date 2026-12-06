"""Stage 4 HC-lag (docs/briefs/s4-hc-lag-report.md): the agents change notices' diagnostics and the stream fixes.

* The stream counts what it computes and writes and logs one `key=value` line a minute per connection, plus one when it
  opens and one when it ends (core/agents/stream_diag.py). Counts and durations only.
* POST /api/agents/diag takes the webview's counters (exactly CLIENT_FIELDS, bounded integers), signed like every agents
  route, and logs them as one line, at most one per CLIENT_MIN_GAP_S.
* A store poll that raises no longer ends the stream (it used to: the client then waited for its reconnect).
* The heartbeat is an `event: ping`, which an EventSource shows to the page (a `: ping` comment it never does), so the
  client's watchdog can tell a frozen connection from a quiet store.
"""

import json
import logging
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import test_agents_api as ta
from core.agents import stream_diag
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import agents_stream_diag as tool
from tools import demo_agents as da

GOOD = {name: 0 for name in stream_diag.CLIENT_FIELDS} | {"interval_s": 60, "notices": 14, "refetches": 70, "state": 1}


def diag_lines(caplog, prefix):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


def fields(line):
    return dict(part.split("=", 1) for part in line.split() if "=" in part)


# --- the client's report -----------------------------------------------------------------------------------------------
def test_client_line_takes_exactly_the_fields_as_bounded_integers_in_order():
    line = stream_diag.client_line(GOOD)
    assert line.startswith(stream_diag.CLIENT_PREFIX + " interval_s=60 notices=14 ")
    assert list(fields(line)) == list(stream_diag.CLIENT_FIELDS)
    for bad in ({**GOOD, "extra": 1}, {k: v for k, v in GOOD.items() if k != "pings"}, {**GOOD, "notices": -1},
                {**GOOD, "notices": True}, {**GOOD, "notices": 1.5}, {**GOOD, "notices": "1"},
                {**GOOD, "notices": stream_diag.CLIENT_MAX + 1}, {**GOOD, "state": stream_diag.CLIENT_STATES}, None, [1],
                "x"):
        assert stream_diag.client_line(bad) is None, bad
    assert stream_diag.client_line({**GOOD, "notices": stream_diag.CLIENT_MAX}) is not None


def test_the_diag_route_is_signed_logs_one_line_and_at_most_one_per_gap(store_path, caplog, monkeypatch):
    caplog.set_level(logging.INFO, logger="server")
    with TestClient(ta.agents_app(store_path)) as c:
        assert ta.is_generic_401(c.post("/api/agents/diag", json=GOOD))  # unsigned
        first = ta.signed(c, "POST", "/api/agents/diag", GOOD)
        assert first.status_code == 200 and first.verified and first.json() == {"ok": True, "logged": True}
        again = ta.signed(c, "POST", "/api/agents/diag", GOOD)
        assert again.status_code == 200 and again.json() == {"ok": True, "logged": False}  # within the gap
        bad = ta.signed(c, "POST", "/api/agents/diag", {**GOOD, "title": 1})
        assert bad.status_code == 400 and bad.verified and bad.json()["detail"]["error"] == "invalid body"
        monkeypatch.setattr(stream_diag, "CLIENT_MIN_GAP_S", 0.0)
        assert ta.signed(c, "POST", "/api/agents/diag", GOOD).json()["logged"] is True
    lines = diag_lines(caplog, stream_diag.CLIENT_PREFIX)
    assert lines == [stream_diag.client_line(GOOD)] * 2


# --- the stream --------------------------------------------------------------------------------------------------------
@pytest.fixture
def store_path(tmp_path):
    path = tmp_path / "agents" / "events.sqlite3"
    path.parent.mkdir()
    ta.make_store(path).close()
    return path


def append(store_path, n=1):
    store = Store(store_path, Salt.fixed())
    store.append([da.status(da.run_id("claude-code", 1), to_ts(ta.NOW), "idle") for _ in range(n)])
    store.close()


def data_events(text):
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


def test_a_poll_that_raises_is_counted_and_the_stream_goes_on_to_the_next_notice(store_path, caplog):
    """Without the fix the exception ended the stream (and TestClient raises it here)."""
    caplog.set_level(logging.INFO, logger="server")
    with TestClient(ta.agents_app(store_path)) as c:
        view = c.app.state.agents_view
        real, calls = view.refresh, [0]

        def flaky(**kw):
            calls[0] += 1
            if calls[0] in (2, 3):
                raise OSError("locked")  # (its text, which might hold a path, is never logged)
            return real(**kw)

        view.refresh = flaky
        t = ta.ticket(c)
        response = ta.run_stream(c, "/api/agents/stream?ticket=" + t, during=lambda: append(store_path),
                                 close_after=1.0)
    assert response.status_code == 200
    assert [e["version"] for e in data_events(response.text)][:2] == [1, 2]  # the open, then the append after the errors
    warnings = diag_lines(caplog, stream_diag.SERVER_PREFIX + " conn=")
    assert any("poll failed (OSError)" in w for w in warnings) and not any("locked" in w for w in warnings)
    end = [fields(line) for line in warnings if "phase=server_closing" in line]
    assert len(end) == 1 and end[0]["errors"] == "2"


def test_a_bug_in_a_poll_still_ends_the_stream_and_says_why(store_path, caplog):
    """Review R8: only store errors are survived; anything else (a bug) ends the stream as before, named in its end line."""
    caplog.set_level(logging.INFO, logger="server")
    with TestClient(ta.agents_app(store_path)) as c:
        view = c.app.state.agents_view

        def broken(**kw):
            raise AttributeError("bug")

        view.refresh = broken
        t = ta.ticket(c)
        with pytest.raises(AttributeError):
            ta.run_stream(c, "/api/agents/stream?ticket=" + t, close_after=0.6)
    assert any("phase=error_AttributeError" in line for line in diag_lines(caplog, stream_diag.SERVER_PREFIX))


def test_the_heartbeat_keeps_time_when_polls_are_slow(store_path):
    """Review R5: the quiet time is measured, not counted in loop turns (a 0.2 s poll with poll_s 0.05 made the gap 5x)."""
    with TestClient(ta.agents_app(store_path, stream_heartbeat_s=0.4)) as c:
        view = c.app.state.agents_view
        real = view.refresh

        def slow(**kw):
            time.sleep(0.2)
            return real(**kw)

        view.refresh = slow
        t = ta.ticket(c)
        response = ta.run_stream(c, "/api/agents/stream?ticket=" + t, close_after=3.6)
    assert response.text.count("event: ping") >= 3  # by turns: one ping per 8 turns of about 0.25 s, so at most 1


def test_the_heartbeat_is_an_event_the_page_sees_not_a_comment(store_path, monkeypatch):
    with TestClient(ta.agents_app(store_path, stream_heartbeat_s=0.1)) as c:
        t = ta.ticket(c)
        response = ta.run_stream(c, "/api/agents/stream?ticket=" + t, close_after=0.6)
    assert "event: ping\ndata: {}\n\n" in response.text
    assert ": ping" not in response.text.splitlines()  # (no comment line)


def test_the_stream_logs_open_periodic_and_end_lines_whose_counts_add_up(store_path, caplog, monkeypatch):
    monkeypatch.setattr(stream_diag, "SUMMARY_EVERY_S", 0.3)
    caplog.set_level(logging.INFO, logger="server")
    with TestClient(ta.agents_app(store_path, stream_heartbeat_s=0.1)) as c:
        t = ta.ticket(c)

        def writes():
            for _ in range(3):
                append(store_path)
                time.sleep(0.15)

        response = ta.run_stream(c, "/api/agents/stream?ticket=" + t, during=writes, close_after=2.0)
    notices = len(data_events(response.text)) - response.text.count("event: ping")
    lines = diag_lines(caplog, stream_diag.SERVER_PREFIX)
    assert lines[0] == stream_diag.SERVER_PREFIX + " conn=1 phase=open"
    summaries = [fields(line) for line in lines if "phase=periodic" in line or "phase=server_closing" in line]
    assert len(summaries) >= 3 and summaries[-1]["phase"] == "server_closing"
    assert sum(int(s["computed"]) for s in summaries) == sum(int(s["written"]) for s in summaries) == notices >= 2
    assert summaries[-1]["total_written"] == str(notices)
    assert sum(int(s["pings"]) for s in summaries) == response.text.count("event: ping")
    assert all(float(s["poll_max_s"]) < 2 and s["errors"] == "0" and s["slow_writes"] == "0" for s in summaries)
    assert "DemoProject" not in " ".join(lines) and "run_id" not in " ".join(lines)


def test_a_client_that_goes_away_ends_its_streams_line(store_path, caplog):
    caplog.set_level(logging.INFO, logger="server")
    with TestClient(ta.agents_app(store_path)) as c:
        t = ta.ticket(c)
        with c.stream("GET", "/api/agents/stream?ticket=" + t) as held:
            assert held.status_code == 200
            next(held.iter_lines())
    ends = [fields(line) for line in diag_lines(caplog, stream_diag.SERVER_PREFIX) if "interval_s=" in line]
    assert len(ends) == 1 and ends[0]["phase"] in ("cancelled", "client_gone")


def test_stats_log_a_slow_write_poll_and_late_wake_once_per_interval(caplog):
    caplog.set_level(logging.INFO, logger="server")
    clock = [0.0]
    stats = stream_diag.StreamStats(7, mono=lambda: clock[0], summary_every_s=60)
    for _ in range(3):
        stats.wrote(1.5, notice=True)
        stats.polled(2.5)
        stats.woke(1.2)
        stats.poll_failed(ValueError("C:\\Users\\someone\\victim"))
    stats.woke(-0.5)  # (an early wake is no lateness)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [f"{stream_diag.SERVER_PREFIX} conn=7 slow write 1.500 s",
                        f"{stream_diag.SERVER_PREFIX} conn=7 slow poll 2.500 s",
                        f"{stream_diag.SERVER_PREFIX} conn=7 loop woke 1.200 s late",
                        f"{stream_diag.SERVER_PREFIX} conn=7 poll failed (ValueError)"]
    clock[0] = 59.0
    assert not stats.maybe_summary()
    clock[0] = 61.0
    assert stats.maybe_summary()
    line = fields(diag_lines(caplog, stream_diag.SERVER_PREFIX + " conn=7 phase=periodic")[0])
    assert line == {"conn": "7", "phase": "periodic", "open_s": "61", "interval_s": "61", "polls": "3",
                    "poll_max_s": "2.500", "late_max_s": "1.200", "computed": "0", "written": "3",
                    "write_max_s": "1.500", "slow_writes": "3", "pings": "0", "errors": "3",
                    "last_write_ago_s": "61.000", "total_computed": "0", "total_written": "3"}
    stats.wrote(1.5, notice=False)  # a new interval: logged again
    assert sum("slow write" in r.getMessage() for r in caplog.records) == 2


# --- the summary tool --------------------------------------------------------------------------------------------------
def test_the_tool_sums_both_sides_and_names_the_hop_that_drops_notices(tmp_path):
    log = tmp_path / "backend.log"
    server_line = ("2026-11-18 10:00:{s:02d},000 INFO     server.agents.diag: " + stream_diag.SERVER_PREFIX +
                   " conn=1 phase=periodic open_s=60 interval_s=60 polls=60 poll_max_s=0.400 late_max_s=0.010 "
                   "computed=20 written=20 write_max_s=0.001 slow_writes=0 pings=0 errors=0 last_write_ago_s=1.000 "
                   "total_computed=20 total_written=20")
    client = {**GOOD, "notices": 20, "refetches": 2, "deferred": 18, "fetch_ok": 10, "fetch_aborted": 0,
              "fetch_max_ms": 1800, "fetch_slow": 3}
    log.write_text("\n".join([
        "INFO:     127.0.0.1:5000 - \"GET /api/agents/live?privacy=off HTTP/1.1\" 200 OK",  # ignored
        "2026-11-18 10:00:00,000 INFO     server.agents.diag: " + stream_diag.SERVER_PREFIX + " conn=1 phase=open",
        server_line.format(s=1), server_line.format(s=2),
        "2026-11-18 10:00:03,000 INFO     server.agents.diag: " + stream_diag.client_line(client),
        "2026-11-18 10:00:04,000 WARNING  server.agents.diag: " + stream_diag.SERVER_PREFIX + " conn=1 slow write 2.000 s",
        "garbage agents client diag: notices=x",
    ]), encoding="utf-8")
    summary = tool.summarise(log.read_text(encoding="utf-8").splitlines())
    assert summary["server"]["written"] == 40 and summary["server"]["connections"] == 1
    assert summary["client"]["notices"] == 20 and summary["client"]["reports"] == 1
    assert summary["warnings"] == {"slow write": 1}
    assert summary["client"]["fetch_max_ms"] == 1800
    text = tool.render(summary)
    assert "server wrote 40 notices" in text and "client received 20" in text
    assert "20 notices written by the server never reached the page" in text
    assert "3 agents fetches took over 1 s (the slowest 1800 ms)" in text and "aborted before" not in text
    healthy = tool.summarise([server_line.format(s=1),
                              "x " + stream_diag.client_line({**client, "fetch_max_ms": 10, "fetch_slow": 0})])
    assert tool.verdicts(healthy) == ["every hop looks healthy: notices written = received, nothing aborted, "
                                      "no slow writes"]
    assert "conn=" not in text and "127.0.0.1" not in text


def test_the_tool_reads_a_file_read_only_and_prints_counts_only(tmp_path, capsys):
    log = tmp_path / "backend.log"
    log.write_text("2026-11-18 10:00:03,000 INFO     server.agents.diag: " + stream_diag.client_line(GOOD) + "\n",
                   encoding="utf-8")
    before = log.stat().st_mtime_ns
    assert tool.main([str(log)]) == 0
    assert log.stat().st_mtime_ns == before
    out = capsys.readouterr().out
    assert "client received 14" in out
    assert tool.main([str(tmp_path / "missing.log")]) == 2


def test_the_client_fields_are_the_frontends_list_in_the_same_order():
    """The webview posts exactly frontend/src/api/agentsDiag.ts DIAG_FIELDS; a field on one side only makes every report
    a 400 (no client line at all in the hand check)."""
    text = (Path(__file__).resolve().parent.parent / "frontend" / "src" / "api" / "agentsDiag.ts").read_text(
        encoding="utf-8")
    block = re.search(r"export const DIAG_FIELDS = \[(.*?)\] as const;", text, re.S)
    assert block is not None
    assert tuple(re.findall(r'"([a-z_]+)"', block.group(1))) == stream_diag.CLIENT_FIELDS
