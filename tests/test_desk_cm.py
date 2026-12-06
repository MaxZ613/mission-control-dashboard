"""Stage 5.2 CM: the desk's command tool (docs/briefs/s5-2-cm-desk-command-tool.md).

Under test: core/agents/desk.py (the key, the row tokens, the five commands through the collector's own settings route,
undo, the command log), the route on the collector's channel with its own principal, bucket and pool, the status
answer's `token`, `oldest` and `capabilities`, tools/agents_command.py (strict arguments, exit codes, the proof), the
pairing through the settings route, the app's `desk` answer, and the demo stand-in. Synthetic ids, temp folders and
in-process collectors only: never the real store, key or any of the user's files.
"""

import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agents_a5_fixtures as a5
import pytest
from as_hello import demo_hello  # 5.2 AS
import test_agents_a3b as a3b

from core.agents import agents_settings as st
from core.agents import api, channel, collector, desk, eta, quiet, status_route as sr
from core.agents.store import to_ts
from tools import agents_command as tool
from tools import agents_status
from tools import demo_agents as da

ASKS = da.run_id("claude-code", 0xC1)  # waiting for approval
INPUT = da.run_id("claude-code", 0xC2)  # waiting for input
FAILED = da.run_id("claude-code", 0xC3)  # failed a minute ago
DONE = da.run_id("claude-code", 0xC4)  # your turn
STUCK = da.run_id("claude-code", 0xC5)  # may be stuck
WORKING = da.run_id("claude-code", 0xC6)
IDLE = da.run_id("claude-code", 0xC7)
LOOP = da.run_id("claude-code", 0xC8)  # a loop's decision card waiting
LATER = da.run_id("claude-code", 0xC9)  # your turn too, a newer turn end (the next oldest)
REQ = "0a1b2c3d-0000-4000-8000-0000000000cc"  # an open launch request
LABEL = "CANARYdesk"
VEGA = da.DEMO_HASHES[1]


def at(now, seconds):
    return to_ts(now - timedelta(seconds=seconds))


def events(now):
    """The tracker's rows for every run (the snooze route needs the run to have a row)."""
    out = []
    for run in (ASKS, INPUT, FAILED, DONE, STUCK, WORKING, IDLE, LOOP, LATER):
        out.append(da.started(run, at(now, 3600), project=VEGA))
    out += [da.status(ASKS, at(now, 300), "waiting_approval", "permission prompt"),
            da.status(INPUT, at(now, 200), "waiting_input", "input needed"),
            da.ended(FAILED, at(now, 60), "fail"), da.status(DONE, at(now, 119), "idle"),
            da.status(STUCK, at(now, 1800), "working"), da.status(WORKING, at(now, 30), "working"),
            da.status(IDLE, at(now, 30), "idle"), da.status(LOOP, at(now, 30), "idle"),
            da.status(LATER, at(now, 59), "idle")]
    return out


def cand(run, status, reason, seconds, now, began_s=None, label=LABEL):
    return sr.Candidate(run, label, "claude", status, reason, float(seconds),
                        began=at(now, seconds if began_s is None else began_s))


def board(now, *, done_end_s=120, asks_s=300, only=None, later_s=60):
    rows = {"asks": cand(ASKS, "needs_you", "approval", asks_s, now),
            "input": cand(INPUT, "needs_you", "input", 200, now),
            "failed": cand(FAILED, "needs_you", "failure", 60, now),
            "decision": cand(LOOP, "needs_you", "decision", 30, now),
            "done": cand(DONE, "your_turn", None, done_end_s, now),
            "later": cand(LATER, "your_turn", None, later_s, now),
            "stuck": cand(STUCK, "stuck", None, 1800, now),
            "working": cand(WORKING, "working", None, 30, now),
            "idle": cand(IDLE, "idle", None, 30, now)}
    return {"agents": tuple(v for k, v in rows.items() if only is None or k in only)}


class FakeLauncher:
    def __init__(self, requests=()):
        self.requests = list(requests)

    def snapshot(self):
        return {"ok": True, "launches": [], "requests": [dict(r) for r in self.requests]}


def ask(age=90.0):
    return {"request_id": REQ, "template_id": "implementer", "age_s": age}


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def host(tmp_path):
    """A real collector (its settings route and writers, a settings folder in tmp) with hand-made candidates: the
    status list the desk reads."""
    now = datetime.now(timezone.utc)
    c, path = a3b.a_collector(tmp_path)
    c.tracker.feed(events(now))
    c.status_counts = board(now)
    c.launcher = FakeLauncher([ask()])
    c.clock_mono = Clock()
    c.desk = desk.DeskState(None, path, mono=c.clock_mono, wall=lambda: datetime.now(timezone.utc))
    c.desk._paired_flag = True
    c.desk.heard_app()
    c.now = now
    with c.store:
        yield c


def body(command, target="oldest", minutes=None, undo_of=None, expect=None, cid=None, source="voice"):
    return {"id": cid or "d" + os.urandom(8).hex(), "command": command, "source": source, "target": target,
            "minutes": minutes, "undo_of": undo_of, "expect": expect}


def run(c, command, **kw):
    parsed = desk.parse_body(body(command, **kw))
    assert parsed is not None
    status, payload = desk.run(c, parsed)
    return status, payload


def targets(c):
    return desk._targets(c, datetime.now(timezone.utc))[0]


def ref_of(c, key):
    return next(t.ref for t in targets(c) if t.key == key)


def token_of(c, key):
    return next(t.token for t in targets(c) if t.key == key)


# --- the body -------------------------------------------------------------------------------------------------------------
GOOD_BODIES = [body("seen"), body("snooze", minutes=15), body("snooze", 3, minutes=60, expect="abc_-9"),
               body("focus"), body("focus", minutes=0), body("focus", minutes=30), body("focus", minutes=60),
               body("open", 29), body("undo", undo_of="d1234"), body("seen", source="gesture")]


@pytest.mark.parametrize("raw", GOOD_BODIES)
def test_the_route_takes_exactly_the_tools_bodies(raw):
    assert desk.parse_body(raw) == raw


BAD_BODIES = [
    {**body("seen"), "extra": 1}, {k: v for k, v in body("seen").items() if k != "expect"},
    body("approve"), body("seen", source="agent"), body("seen", target=30), body("seen", target=-1),
    body("seen", target="1"), body("seen", target=True), body("seen", target="newest"),
    body("snooze"), body("snooze", minutes=30), body("snooze", minutes=15.0), body("snooze", minutes=True),
    body("focus", minutes=15), body("focus", minutes=False), body("seen", minutes=15), body("open", minutes=0),
    body("undo"), body("seen", undo_of="d1"), body("undo", undo_of="-flag"), body("undo", undo_of="a" * 65),
    body("focus", expect="abc"), body("undo", undo_of="d1", expect="abc"), body("seen", expect="a b"),
    body("seen", expect="x" * 41), body("seen", cid="-x"), body("seen", cid="x\n"), {**body("seen"), "id": ""},
    None, [], "seen"]


@pytest.mark.parametrize("raw", BAD_BODIES)
def test_anything_else_is_a_bad_request(raw):
    assert desk.parse_body(raw) is None


# --- row tokens -----------------------------------------------------------------------------------------------------------
def test_a_token_is_short_opaque_and_never_holds_or_reveals_the_run_id():
    salt = b"s" * 32
    token = desk.row_token(salt, ASKS, "needs_you", "approval", "2026-12-01T09:00:00.000Z")
    assert desk.TOKEN_RX.fullmatch(token) and len(token) == desk.TOKEN_HEX and not token.startswith("-")
    hexed = ASKS.replace("-", "")
    assert all(hexed[i:i + 8] not in token for i in range(0, len(hexed) - 8))
    # another salt (another collector process) gives another token for the same row: no one can match it to a run
    assert desk.row_token(b"t" * 32, ASKS, "needs_you", "approval", "2026-12-01T09:00:00.000Z") != token


def test_a_token_changes_with_the_state_or_its_start_and_two_runs_never_share_one():
    salt, ts = b"s" * 32, "2026-12-01T09:00:00.000Z"
    base = desk.row_token(salt, DONE, "your_turn", None, ts)
    assert desk.row_token(salt, DONE, "your_turn", None, ts) == base  # stable while nothing changes
    assert desk.row_token(salt, DONE, "idle", None, ts) != base  # the state changed
    assert desk.row_token(salt, DONE, "your_turn", None, "2026-12-01T09:01:00.000Z") != base  # the turn end moved
    assert desk.row_token(salt, ASKS, "your_turn", None, ts) != base  # another run
    many = {desk.row_token(salt, da.run_id("claude-code", n), "needs_you", "approval", ts) for n in range(500)}
    assert len(many) == 500


def test_the_status_answer_serves_token_oldest_and_capabilities_with_list_only(host):
    service = sr.StatusService(store_path=None, launcher=lambda: host.launcher, counts=lambda: host.status_counts,
                               salt=lambda: desk.salt_of(host), quiet_state=lambda: host.settings.quiet)
    plain = service.answer([])
    assert not {"agents", "oldest", "capabilities"} & set(plain)
    listed = service.answer([], listing=True)
    assert listed["capabilities"] == ["seen", "snooze", "focus", "open", "undo", "reply"]  # (5.2 RP: + reply)
    rows = listed["agents"]
    assert all(desk.TOKEN_RX.fullmatch(r["token"]) for r in rows) and len({r["token"] for r in rows}) == len(rows)
    # the oldest your-turn row (never a needs-you one, however long it waits: the user's choice)
    assert rows[listed["oldest"]]["status"] == "your_turn"
    assert targets(host)[listed["oldest"]].key == DONE
    assert [r["token"] for r in rows] == [t.token for t in targets(host)]  # the command route hashes the same rows
    text = json.dumps(listed)
    assert all(run_id not in text for run_id in (ASKS, DONE, REQ)) and LABEL in text  # the label is the row's, as before


def test_oldest_is_the_oldest_your_turn_row_never_needs_you_and_skips_a_row_snoozed_in_force(host):
    now = datetime.now(timezone.utc)
    assert desk.oldest(targets(host), quiet.EMPTY, now).key == DONE  # not the approval waiting 300 s
    snoozed = quiet.QuietState(((DONE, at(now, -5), to_ts(now + timedelta(minutes=15))),))
    assert desk.oldest(targets(host), snoozed, now).key == LATER  # the next one: a second "snooze" never hits the first
    both = quiet.QuietState(snoozed.snoozes + ((LATER, at(now, -5), to_ts(now + timedelta(minutes=15))),))
    assert desk.oldest(targets(host), both, now) is None  # only needs-you rows are left: never one of them
    host.status_counts = board(now, only=("asks", "input", "failed", "decision", "stuck", "working", "idle"))
    assert desk.oldest(targets(host), quiet.EMPTY, now) is None
    host.status_counts = {}  # (the writer has no list yet)
    assert desk.oldest(desk._targets(host, now)[0], quiet.EMPTY, now) is None


def test_a_launch_request_is_never_the_oldest_however_long_it_waits(host):
    host.launcher = FakeLauncher([ask(age=9000.0)])
    found = desk.oldest(targets(host), quiet.EMPTY, datetime.now(timezone.utc))
    assert not found.request and found.key == DONE
    host.status_counts = board(host.now, only=("working",))
    assert desk.oldest(targets(host), quiet.EMPTY, datetime.now(timezone.utc)) is None  # only the request waits


def test_an_abandoned_command_never_acts_and_is_logged(host):
    """The route stopped waiting (the tool said "not done"): when the writer reaches it later, nothing happens."""
    gone = threading.Event()
    gone.set()
    parsed = desk.parse_body(body("focus", minutes=30))
    assert desk.run(host, parsed, abandoned=gone) == (503, {"error": "busy"})
    assert host.settings.quiet.focus is None and host.desk.last is None
    assert (host.desk.log[-1]["result"], host.desk.log[-1]["reason"]) == ("refused", "timed_out")


def test_the_route_abandons_a_command_the_writer_did_not_reach_in_time(monkeypatch, tmp_path):
    from concurrent.futures import Future
    monkeypatch.setattr(desk, "COMMAND_WAIT_S", 0.3)
    submitted = []

    class Slow:
        stop, done = threading.Event(), threading.Event()
        desk = desk.DeskState(None, None)

        def submit(self, name, **args):
            submitted.append(args)
            return Future()  # the writer is busy: never answers in time

    route = desk.desk_route(Slow(), desk.DeskPrincipal(tmp_path))
    request = type("R", (), {"json": body("focus", minutes=30), "body": b"", "rate_limited": False})()
    assert route.handler(request) == (503, {"error": "busy"})
    assert submitted[0]["abandoned"].is_set()  # so desk.run refuses it when the writer gets there


def test_a_new_pairing_ends_undo_and_unpairing_ends_the_open_request(host):
    done = run(host, "focus", minutes=30)[1]
    host.desk.pair()
    assert run(host, "undo", undo_of=done["id"])[1]["reason"] == "not_newest" and host.settings.quiet.focus
    run(host, "open")
    assert host.desk.open_req is not None
    host.desk.unpair()
    assert host.desk.open_req is None and host.desk.last is None


def test_undo_never_writes_over_a_settings_file_it_cannot_read(host):
    done = run(host, "seen", target=ref_of(host, DONE))[1]
    import dataclasses
    host.settings = dataclasses.replace(host.settings, status="invalid")
    assert run(host, "undo", undo_of=done["id"])[1]["reason"] == "not_saved"


# --- every command on every row ---------------------------------------------------------------------------------------------
ROWS = {"approval": ASKS, "input": INPUT, "failure": FAILED, "decision": LOOP, "your_turn": DONE, "stuck": STUCK,
        "working": WORKING, "idle": IDLE, "request": REQ}
# the user's choice (2026-12-01): seen, snooze and open act on a your-turn row only; every other row is refused
REFUSED = ("refused", "not_allowed")
ALLOWED = {"your_turn": ("done", "done")}


@pytest.mark.parametrize("command, extra", [("seen", {}), ("snooze", {"minutes": 15}), ("snooze", {"minutes": 60}),
                                            ("open", {})])
@pytest.mark.parametrize("name", list(ROWS))
def test_every_row_command_acts_on_a_your_turn_row_only(host, name, command, extra):
    before_settings, before_file = host.settings, Path(host.settings_path).parent
    status, payload = run(host, command, target=ref_of(host, ROWS[name]), **extra)
    result, reason = ALLOWED.get(name, REFUSED)
    assert status == 200 and (payload["result"], payload["reason"]) == (result, reason)
    assert payload["ok"] is (result != "refused")
    if result == "refused":
        assert host.settings == before_settings and host.desk.open_req is None and payload["undo"] is False
        assert st.load(host.settings_path).seen == () and quiet.load(quiet.quiet_path(host.settings_path)).snoozes == ()
        assert (host.desk.log[-1]["command"], host.desk.log[-1]["reason"]) == (command, "not_allowed")  # logged
    assert before_file.is_dir()


@pytest.mark.parametrize("name", ["your_turn"])
def test_seen_marks_a_your_turn_row_at_its_turn_end(host, name):
    status, payload = run(host, "seen", target=ref_of(host, ROWS[name]))
    result, reason = ALLOWED[name]
    assert status == 200 and (payload["result"], payload["reason"]) == (result, reason)
    target = next(t for t in targets(host) if t.key == DONE)
    assert host.settings.seen_map() == {DONE: target.began}  # B4's mark at the row's current turn end
    assert st.load(host.settings_path).seen_map() == {DONE: target.began}  # through the settings writer


@pytest.mark.parametrize("minutes", [15, 60])
def test_snooze_goes_through_the_apps_own_rule_on_a_your_turn_row(host, minutes):
    status, payload = run(host, "snooze", target=ref_of(host, DONE), minutes=minutes)
    assert status == 200 and (payload["result"], payload["reason"], payload["undo"]) == ("done", "done", True)
    ((run_id, mark, until),) = host.settings.quiet.snoozes
    assert run_id == DONE and quiet.parse_ts(until) - quiet.parse_ts(mark) <= timedelta(minutes=minutes)
    assert quiet.load(quiet.quiet_path(host.settings_path)) == host.settings.quiet  # the one store, its file


def test_a_snooze_of_a_row_the_collector_no_longer_holds_is_nothing(host, tmp_path):
    host.tracker = type(host.tracker)(turns=False)  # the rows are gone from the tracker (the list is older)
    status, payload = run(host, "snooze", target=ref_of(host, DONE), minutes=15)
    assert (payload["result"], payload["reason"]) == ("nothing", "gone") and host.settings.quiet.snoozes == ()


def test_open_asks_the_app_to_select_a_your_turn_row(host):
    status, payload = run(host, "open", target=ref_of(host, DONE))
    assert (payload["result"], payload["reason"], payload["undo"]) == ("done", "done", False)
    assert host.desk.open_req["run_id"] == DONE and host.desk.open_req["id"] == payload["id"]
    until = quiet.parse_ts(host.desk.open_req["until"])
    assert timedelta(seconds=desk.OPEN_TTL_S - 2) <= until - datetime.now(timezone.utc) <= \
        timedelta(seconds=desk.OPEN_TTL_S)
    assert host.settings.quiet == quiet.EMPTY and host.settings.seen == ()  # it never presses anything


def test_focus_never_holds_needs_you_the_desk_never_turns_it_on_while_hold_everything_is_set(host):
    assert host._settings_command({"focus_hold_all": True})[0] == 200  # the user's own switch, in the app
    for minutes in (30, 60, None):
        payload = run(host, "focus", minutes=minutes)[1]
        assert (payload["result"], payload["reason"]) == ("refused", "not_allowed") and host.settings.quiet.focus is None
    assert run(host, "focus", minutes=0)[1]["reason"] == "no_change"  # off is always allowed (already off here)
    host._settings_command({"focus": "on", "minutes": 30})  # the app turned it on; the desk may turn it off
    done = run(host, "focus", minutes=0)[1]
    assert done["result"] == "done" and host.settings.quiet.focus is None and host.settings.quiet.hold_all is True
    payload = run(host, "undo", undo_of=done["id"])[1]  # undo would turn it back on, holding needs-you: refused
    assert (payload["result"], payload["reason"]) == ("refused", "not_allowed") and host.settings.quiet.focus is None


def test_the_desk_has_no_way_to_change_hold_everything():
    assert all("hold" not in c for c in desk.COMMANDS) and "hold_all" not in desk.BODY_KEYS


def test_open_is_nothing_when_the_app_is_not_listening(host):
    host.desk.app_seen = None
    assert run(host, "open")[1]["reason"] == "app_closed"
    host.desk.heard_app()
    host.clock_mono.t += desk.APP_LISTEN_S + 1  # the app's health poll stopped half a minute ago
    assert run(host, "open")[1]["reason"] == "app_closed" and host.desk.open_req is None
    host.desk.heard_app()
    assert run(host, "open")[1]["result"] == "done"


def test_focus_off_on_for_a_time_and_on_until_turned_off(host):
    assert run(host, "focus", minutes=0)[1]["result"] == "nothing"  # already off
    status, payload = run(host, "focus", minutes=30)
    since, until = host.settings.quiet.focus
    assert payload["result"] == "done" and payload["undo"] is True and until is not None
    assert quiet.parse_ts(until) - quiet.parse_ts(since) <= timedelta(minutes=30)
    run(host, "focus")  # no minutes: on until turned off, the same period (its start kept)
    assert host.settings.quiet.focus == (since, None)
    assert run(host, "focus", minutes=0)[1]["result"] == "done" and host.settings.quiet.focus is None
    assert run(host, "focus", minutes=60, target=5)[1]["result"] == "done"  # (the target is ignored)


def test_a_row_command_on_nothing_waiting_is_nothing_and_a_ref_off_the_list_is_refused(host):
    now = datetime.now(timezone.utc)
    host.status_counts = board(now, only=("working",))
    host.launcher = FakeLauncher()
    for command, extra in (("seen", {}), ("snooze", {"minutes": 15}), ("open", {})):
        assert (run(host, command, **extra)[1]["result"], run(host, command, **extra)[1]["reason"]) == \
            ("nothing", "nothing_waiting")
        payload = run(host, command, target=5, **extra)[1]
        assert (payload["result"], payload["reason"], payload["ok"]) == ("refused", "not_listed", False)
    assert host.settings.quiet == quiet.EMPTY


# --- --expect -------------------------------------------------------------------------------------------------------------
def test_expect_matching_the_target_acts(host):
    payload = run(host, "snooze", minutes=15, expect=token_of(host, DONE))[1]
    assert payload["result"] == "done" and host.settings.quiet.snoozes[0][0] == DONE


def test_expect_refuses_when_the_rows_state_changed(host):
    token = token_of(host, DONE)
    now = datetime.now(timezone.utc)
    rows = board(now)["agents"]
    host.status_counts = {"agents": tuple(sr.Candidate(DONE, LABEL, "claude", "working", None, 10.0,
                                                       began=at(now, 10)) if c.run_id == DONE else c for c in rows)}
    payload = run(host, "snooze", target=ref_of(host, DONE), minutes=15, expect=token)[1]
    assert (payload["result"], payload["reason"]) == ("refused", "changed") and host.settings.quiet == quiet.EMPTY


def test_expect_refuses_when_the_turn_end_moved(host):
    token = token_of(host, DONE)
    host.status_counts = board(host.now, done_end_s=20)  # the session finished another turn meanwhile
    payload = run(host, "seen", target=ref_of(host, DONE), expect=token)[1]
    assert (payload["result"], payload["reason"]) == ("refused", "changed") and host.settings.seen == ()


def test_expect_refuses_when_another_row_is_now_the_oldest(host):
    token = token_of(host, DONE)
    host.status_counts = board(host.now, done_end_s=10)  # a new turn end of the same run: LATER is the oldest now
    payload = run(host, "open", expect=token)[1]
    assert (payload["result"], payload["reason"]) == ("refused", "changed") and host.desk.open_req is None


def test_expect_with_nothing_waiting_any_more_is_refused_not_nothing(host):
    token = token_of(host, DONE)
    host.status_counts = board(host.now, only=("working",))
    host.launcher = FakeLauncher()
    assert run(host, "seen", expect=token)[1]["reason"] == "changed"


# --- undo -----------------------------------------------------------------------------------------------------------------
def test_undo_reverses_the_newest_snooze_within_two_minutes(host):
    done = run(host, "snooze", minutes=15)[1]
    host.clock_mono.t += desk.UNDO_WINDOW_S - 1
    payload = run(host, "undo", undo_of=done["id"])[1]
    assert (payload["result"], payload["undo"]) == ("done", False) and host.settings.quiet.snoozes == ()
    assert quiet.load(quiet.quiet_path(host.settings_path)).snoozes == ()


def test_undo_after_two_minutes_is_refused(host):
    done = run(host, "snooze", minutes=15)[1]
    host.clock_mono.t += desk.UNDO_WINDOW_S + 0.5
    payload = run(host, "undo", undo_of=done["id"])[1]
    assert (payload["result"], payload["reason"]) == ("refused", "too_late") and host.settings.quiet.snoozes


def test_undo_takes_the_newest_command_only(host):
    first = run(host, "snooze", minutes=15)[1]
    run(host, "focus", minutes=30)
    payload = run(host, "undo", undo_of=first["id"])[1]
    assert (payload["result"], payload["reason"]) == ("refused", "not_newest") and host.settings.quiet.snoozes
    refused = run(host, "snooze", target=29, minutes=15)[1]  # a refused call is the newest command too
    assert run(host, "undo", undo_of=refused["id"])[1]["reason"] == "nothing_to_undo"


def test_undo_of_an_undo_is_refused_and_open_has_nothing_to_undo(host):
    done = run(host, "focus", minutes=30)[1]
    undone = run(host, "undo", undo_of=done["id"])[1]
    assert undone["result"] == "done" and host.settings.quiet.focus is None
    assert run(host, "undo", undo_of=undone["id"])[1]["reason"] == "undo_of_undo"
    assert run(host, "undo", undo_of=done["id"])[1]["reason"] == "not_newest"  # (and the first can't come back)
    opened = run(host, "open")[1]
    assert run(host, "undo", undo_of=opened["id"])[1]["reason"] == "nothing_to_undo"


def test_undo_is_nothing_when_the_app_changed_the_slot_since(host):
    done = run(host, "snooze", minutes=15)[1]
    assert host._settings_command({"snooze": DONE, "minutes": 60})[0] == 200  # the app snoozed it again meanwhile
    kept = host.settings.quiet.snoozes
    assert run(host, "undo", undo_of=done["id"])[1]["reason"] == "moved" and host.settings.quiet.snoozes == kept
    done = run(host, "focus", minutes=30)[1]
    host._settings_command({"focus": "off"})  # the app turned focus off
    assert run(host, "undo", undo_of=done["id"])[1]["reason"] == "moved" and host.settings.quiet.focus is None
    done = run(host, "seen", target=ref_of(host, DONE))[1]
    later = at(host.now, 5)
    host._settings_command({"run_id": DONE, "turn_ended_at": later})  # the app marked a later turn end seen
    assert run(host, "undo", undo_of=done["id"])[1]["reason"] == "moved" and host.settings.seen_map() == {DONE: later}


def test_a_done_command_is_answered_before_the_status_list_refreshes_and_a_refused_one_refreshes_nothing(host):
    """A slow refresh never makes a done command read "not done": the answer is handed back first, and the refresh runs
    before the next command reads the list (the planner's fix round, finding 4)."""
    seen_at_refresh = []
    first = host.submit("desk", body=desk.parse_body(body("focus", minutes=30)))
    second = host.submit("desk", body=desk.parse_body(body("seen", target=ref_of(host, WORKING))))

    def slow_refresh():
        seen_at_refresh.append((first.done(), second.done()))
        time.sleep(0.2)

    host._refresh_snapshot = slow_refresh
    host._run_commands()
    assert first.result()[1]["result"] == "done" and second.result()[1]["reason"] == "not_allowed"
    assert seen_at_refresh == [(True, False)]  # once, after the done answer, before the next command ran
    assert host.desk_refresh is False


def test_undo_of_seen_puts_back_the_previous_mark_or_none(host):
    done = run(host, "seen", target=ref_of(host, DONE))[1]
    assert run(host, "undo", undo_of=done["id"])[1]["result"] == "done"
    assert host.settings.seen == () and st.load(host.settings_path).seen == ()
    older = at(host.now, 900)
    host._settings_command({"run_id": DONE, "turn_ended_at": older})  # an older mark from the app
    done = run(host, "seen", target=ref_of(host, DONE))[1]
    assert run(host, "undo", undo_of=done["id"])[1]["result"] == "done"
    assert host.settings.seen_map() == {DONE: older}


def test_undo_of_a_snooze_that_replaced_one_puts_the_earlier_one_back(host):
    host._settings_command({"snooze": DONE, "minutes": 60})
    earlier = host.settings.quiet.snoozes
    done = run(host, "snooze", target=ref_of(host, DONE), minutes=15)[1]
    assert host.settings.quiet.snoozes != earlier
    run(host, "undo", undo_of=done["id"])
    assert host.settings.quiet.snoozes == earlier


def test_undo_of_focus_puts_back_the_timed_period_it_replaced(host):
    run(host, "focus", minutes=60)
    before = host.settings.quiet.focus
    done = run(host, "focus", minutes=0)[1]
    run(host, "undo", undo_of=done["id"])
    assert host.settings.quiet.focus == before


# --- the log --------------------------------------------------------------------------------------------------------------
def test_every_call_is_logged_with_fixed_words_and_never_a_label_or_run_id(host):
    run(host, "seen", target=ref_of(host, DONE))
    run(host, "snooze", target=ref_of(host, REQ), minutes=15)
    run(host, "open", target=29)
    desk.refuse_unread(host.desk, {"command": "seen", "source": "voice", "id": "x y"}, "bad_request")
    desk.refuse_unread(host.desk, {"command": "snooze", "minutes": 15, "source": "gesture"}, "rate_limited")
    log = host.desk.log
    assert [(e["command"], e["result"], e["reason"], e["status"], e["kind"]) for e in log] == [
        ("seen", "done", "done", "your_turn", "claude"), ("snooze", "refused", "not_allowed", "needs_you", "launch"),
        ("open", "refused", "not_listed", None, None), ("seen", "refused", "bad_request", None, None),
        ("snooze", "refused", "rate_limited", None, None)]
    assert log[3]["id"] is None and log[4]["minutes"] == 15 and log[4]["source"] == "gesture"
    text = (Path(host.settings_path).with_name(desk.DESK_FILE)).read_text(encoding="utf-8")
    assert all(x not in text for x in (LABEL, DONE, REQ, token_of(host, DONE))) and json.loads(text)["log"] == log
    assert all(set(e) == {"at", "id", "source", "command", "minutes", "status", "kind", "result", "reason",
                                "count", "length"} for e in log)  # (5.2 RP: + length, null but for a reply)


def test_a_collector_restart_keeps_the_log_and_its_repeat_id_guard(host):
    ids = [run(host, "focus", minutes=m)[1]["id"] for m in (30, 0, 60, 0, 30)]
    restarted = desk.DeskState(None, host.settings_path, mono=host.clock_mono)  # a new process: the file is read
    restarted._paired_flag = True
    assert [e["id"] for e in restarted.log] == ids
    assert restarted.last is None  # (undo does not survive a restart: memory only)
    host.desk = restarted
    assert run(host, "focus", minutes=0)[0] == 200
    assert len(host.desk.log) == 6 and [e["id"] for e in host.desk.log][:5] == ids  # nothing overwritten
    on_disk = desk.load_log(Path(host.settings_path).with_name(desk.DESK_FILE))
    assert [e["id"] for e in on_disk][:5] == ids and len(on_disk) == 6
    old = desk.parse_body({**body("focus", minutes=30), "id": ids[0]})
    assert desk.run(host, old) == (400, {"error": "bad request"})  # an id from before the restart is a repeat
    assert host.desk.log[-1]["reason"] == "repeat_id"


def test_refused_calls_fold_and_never_push_real_history_out_of_the_log(host):
    kept = [run(host, "focus", minutes=m)[1]["id"] for m in (30, 0)]
    for n in range(300):
        reason = "rate_limited" if n < 150 else "bad_request"
        desk.refuse_unread(host.desk, {"command": "snooze", "minutes": 15, "source": "voice"}, reason)
    log = host.desk.log
    assert [e["id"] for e in log[:2]] == kept  # the accepted history is still there
    assert [(e["reason"], e["count"]) for e in log[2:]] == [("rate_limited", 150), ("bad_request", 150)]
    run(host, "focus", minutes=30)
    desk.refuse_unread(host.desk, {"command": "seen", "source": "voice"}, "rate_limited")
    assert [(e["reason"], e["count"]) for e in host.desk.log[-2:]] == [("done", 1), ("rate_limited", 1)]  # a new run
    view = desk.load_view(Path(host.settings_path).with_name(desk.DESK_FILE), datetime.now(timezone.utc))
    assert view["recent"][2]["count"] == 150 and api.desk_served(view, datetime.now(timezone.utc)) == view


@pytest.mark.parametrize("count", [0, -1, True, 1.5, desk.MAX_FOLDED + 1])
def test_a_planted_count_drops_the_entry(count):
    good = desk.log_entry(datetime.now(timezone.utc), "d1", "voice", "seen", None, None, "refused", "rate_limited")
    assert desk.valid_entry(good) == good and desk.valid_entry({**good, "count": count}) is None


def test_the_status_list_carries_when_each_row_began_from_the_real_tracker(tmp_path):
    """Through the collector's own path (tracker -> _refresh_snapshot -> collector_counts -> desk._targets), not a
    hand-built board: a your-turn row began at its turn end, a needs-you row at its wait's start; seen acts on it, and
    a new turn end changes the row's token."""
    now = datetime.now(timezone.utc)
    turn = [da.started(DONE, at(now, 1800), project=VEGA), da.status(DONE, at(now, 1200), "working"),
            da.usage(DONE, at(now, 900), 1), da.usage(DONE, at(now, 40), 2), da.turn_ended(DONE, at(now, 30)),
            da.status(DONE, at(now, 29), "idle"), da.started(ASKS, at(now, 1800), project=VEGA),
            da.status(ASKS, at(now, 200), "waiting_approval", "permission prompt")]
    c, path = a3b.a_collector(tmp_path)
    c.desk = desk.DeskState(None, path)
    c.desk._paired_flag = True
    with c.store:
        c.store.append(turn)
        c.tracker.feed(turn)
        c._refresh_snapshot()
        found = {t.key: t for t in desk._targets(c, now)[0]}
        assert (found[DONE].row["status"], found[DONE].began) == ("your_turn", at(now, 30))  # its turn end
        assert (found[ASKS].row["status"], found[ASKS].began) == ("needs_you", at(now, 200))  # its wait's start
        token = found[DONE].token
        assert desk.run(c, desk.parse_body(body("seen", expect=token)))[1]["result"] == "done"
        assert c.settings.seen_map() == {DONE: at(now, 30)}
        again = [da.status(DONE, at(now, 20), "working"), da.usage(DONE, at(now, 8), 3),
                 da.turn_ended(DONE, at(now, 5)), da.status(DONE, at(now, 4), "idle")]
        c.store.append(again)
        c.tracker.feed(again)
        c._refresh_snapshot()
        moved = {t.key: t for t in desk._targets(c, now)[0]}
        # the newest turn end by the tracker's own rule (an observed idle right after a working status counts too)
        assert moved[DONE].began == at(now, 4) and moved[DONE].token != token  # a new turn end: a new token
        payload = desk.run(c, desk.parse_body(body("seen", expect=token)))[1]
        assert (payload["result"], payload["reason"]) == ("refused", "changed")


def test_the_log_is_bounded_newest_kept(host, monkeypatch):
    monkeypatch.setattr(desk, "LOG_MAX", 5)
    ids = [run(host, "focus", minutes=30)[1]["id"] for _ in range(8)]
    assert [e["id"] for e in host.desk.log] == ids[-5:]


def test_a_repeated_command_id_is_refused_and_logged(host):
    first = body("focus", minutes=30, cid="dsame")
    assert desk.run(host, desk.parse_body(first))[0] == 200
    assert desk.run(host, desk.parse_body(first)) == (400, {"error": "bad request"})
    assert host.desk.log[-1]["reason"] == "repeat_id"


def test_the_apps_view_of_the_desk_file_newest_twenty_first_and_the_open_request_while_it_lasts(host):
    for _ in range(25):
        run(host, "focus", minutes=30)
    opened = run(host, "open", target=ref_of(host, DONE))[1]
    path = Path(host.settings_path).with_name(desk.DESK_FILE)
    view = desk.load_view(path, datetime.now(timezone.utc))
    assert view["paired"] is True and len(view["recent"]) == desk.LOG_SERVED
    assert view["recent"][0]["id"] == opened["id"]  # newest first
    assert view["open"] == {"id": opened["id"], "run_id": DONE, "until": host.desk.open_req["until"]}
    later = desk.load_view(path, datetime.now(timezone.utc) + timedelta(seconds=desk.OPEN_TTL_S + 1))
    assert later["open"] is None  # expired: the app never acts on it
    served = api.desk_served(view, datetime.now(timezone.utc))
    assert served == view


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b'{"version": 2}', b'{"version": true, "log": []}'])
def test_a_broken_desk_file_is_not_paired_and_nothing_logged(tmp_path, content):
    path = tmp_path / desk.DESK_FILE
    path.write_bytes(content)
    assert desk.load_view(path, datetime.now(timezone.utc), check=lambda _p: None) == \
        {"paired": False, "recent": [], "open": None, "reply": None}  # (5.2 RP: + the reply marker)


def test_a_planted_entry_is_dropped_on_its_own(tmp_path):
    good = desk.log_entry(datetime.now(timezone.utc), "d1", "voice", "seen", None, None, "nothing", "no_change")
    bad = [{**good, "reason": "approved"}, {**good, "label": LABEL}, {**good, "id": "-x"}, {**good, "minutes": 999}]
    path = tmp_path / desk.DESK_FILE
    path.write_text(json.dumps({"version": 1, "paired": True, "log": bad + [good],
                                "open": {"id": "d1", "run_id": "nope", "until": good["at"]}}), encoding="utf-8")
    view = desk.load_view(path, datetime.now(timezone.utc), check=lambda _p: None)
    assert view["recent"] == [good] and view["open"] is None


# --- pairing ---------------------------------------------------------------------------------------------------------------
def test_pairing_makes_a_hardened_key_a_new_pairing_ends_the_old_and_unpair_removes_it(tmp_path):
    hardened, checked = [], []
    state = desk.DeskState(tmp_path / "mc", tmp_path / "agents" / st.SETTINGS_FILE, harden=hardened.append,
                           check=checked.append)
    (tmp_path / "mc").mkdir()
    (tmp_path / "agents").mkdir()
    assert desk.pairing_command(state, {"desk": "pair"}) == (200, {"ok": True, "paired": True})
    key_file = tmp_path / "mc" / desk.KEY_FILE
    first = key_file.read_text(encoding="ascii")
    assert re.fullmatch(r"[0-9a-f]{64}\n", first) and any(Path(p).name.startswith(desk.KEY_FILE) for p in hardened)
    assert key_file in [Path(p) for p in checked]
    desk.pairing_command(state, {"desk": "pair"})
    assert key_file.read_text(encoding="ascii") != first  # a new pairing: the old key no longer signs anything
    assert not list((tmp_path / "mc").glob("*.tmp"))
    assert desk.pairing_command(state, {"desk": "unpair"}) == (200, {"ok": True, "paired": False})
    assert not key_file.exists()
    assert desk.pairing_command(state, {"desk": "pair", "x": 1})[0] == 400
    assert desk.pairing_command(state, {"desk": "approve"})[0] == 400
    assert desk.pairing_command(None, {"desk": "pair"})[0] == 503


def test_the_collector_pairs_through_its_settings_route_whatever_the_settings_file(tmp_path):
    c, path = a3b.a_collector(tmp_path)
    (tmp_path / "mc").mkdir()
    c.desk = desk.DeskState(tmp_path / "mc", path)
    with c.store:
        c.settings = st.AgentsSettings(status="invalid")  # an unreadable settings file: pairing still works
        assert c._settings_command({"desk": "pair"}) == (200, {"ok": True, "paired": True})
        assert (tmp_path / "mc" / desk.KEY_FILE).is_file()
        assert desk.load_view(path.with_name(desk.DESK_FILE), datetime.now(timezone.utc))["paired"] is True
        assert c._settings_command({"desk": "unpair"})[0] == 200
        assert desk.load_view(path.with_name(desk.DESK_FILE), datetime.now(timezone.utc))["paired"] is False


def test_server_forwards_only_the_pairing_shape():
    import server
    assert server.agents_desk.normalize_pairing({"desk": "pair"}) == {"desk": "pair"}
    assert server.agents_desk.normalize_pairing({"desk": "unpair"}) == {"desk": "unpair"}
    for bad in ({"desk": "approve"}, {"desk": True}, {"desk": "pair", "key": "x"}, {}):
        assert server.agents_desk.normalize_pairing(bad) is None


# --- the route and the tool on a real channel ------------------------------------------------------------------------------
class Desk:
    """A collector with the app routes, the ingest routes and the desk route on a channel; a background thread plays
    the writer (the route waits for it)."""

    def __init__(self, tmp: Path, *, bucket=None):
        self.made = a5.Harness(tmp)
        c = self.made.collector
        self.now = datetime.now(timezone.utc)
        c.settings_path = tmp / "agents" / st.SETTINGS_FILE
        c.settings_path.parent.mkdir()
        c.settings = st.AgentsSettings()
        c.tracker.feed(events(self.now))
        c.desk = desk.DeskState(self.made.secret_dir, c.settings_path)
        c.desk.heard_app()
        self.principal = desk.DeskPrincipal(self.made.secret_dir, forbidden=(a5.APP_KEY, a5.INGEST_KEY),
                                            check=a5.ok_check, bucket=bucket)
        route = desk.desk_route(c, self.principal)
        self.made.server.routes_by_path.setdefault(route.path, {})[route.method] = route
        c._refresh_snapshot = lambda: None  # (the hand-made list stays: the tracker's own list is tested elsewhere)
        c.status_counts = board(self.now)
        c.launcher = FakeLauncher([ask()])
        self.collector = c
        self._stop = threading.Event()
        self._writer = threading.Thread(target=self._pump, daemon=True)
        self._writer.start()

    def _pump(self):
        while not self._stop.is_set():
            self.collector._run_commands()
            time.sleep(0.005)

    def pair(self):
        assert desk.pairing_command(self.collector.desk, {"desk": "pair"})[0] == 200

    def env(self, key_file=None):
        return {"MC_DESK_KEY_FILE": str(key_file or self.made.secret_dir / desk.KEY_FILE),
                "MC_COLLECTOR_PORT": str(self.made.port)}

    def tool(self, *argv, env=None):
        lines = []
        code = tool.main(list(argv), self.env() if env is None else env, out=lines.append)
        assert len(lines) == 1
        return code, json.loads(lines[0])

    def close(self):
        self._stop.set()
        self._writer.join(timeout=5)
        self.made.close()


@pytest.fixture
def ch(tmp_path):
    made = Desk(tmp_path)
    yield made
    made.close()


SNOOZE_ARGS = ("--command", "snooze", "--source", "voice", "--target", "oldest", "--minutes", "15", "--json")


def test_the_tool_snoozes_the_oldest_through_the_channel_and_undoes_it(ch):
    ch.pair()
    code, line = ch.tool(*SNOOZE_ARGS)
    assert code == 0 and set(line) == {"ok", "id", "result", "undo", "reason"} and line["result"] == "done" \
        and line["undo"] and line["reason"] == "done"  # (5.2 RP: + the verified reason word)
    assert desk.ID_RX.fullmatch(line["id"]) and ch.collector.settings.quiet.snoozes[0][0] == DONE
    code, undone = ch.tool("--command", "undo", "--source", "voice", "--target", "oldest", "--undo-of", line["id"],
                           "--json")
    assert code == 0 and undone["result"] == "done" and ch.collector.settings.quiet.snoozes == ()
    assert [e["id"] for e in ch.collector.desk.log] == [line["id"], undone["id"]]


def test_the_tool_with_expect_from_the_status_list(ch):
    ch.pair()
    service = ch.collector.status_service
    listed = service.answer([], listing=True)
    token = listed["agents"][listed["oldest"]]["token"]
    assert ch.tool(*SNOOZE_ARGS[:-1], "--expect", token, "--json")[0] == 0
    ch.collector.status_counts = board(ch.now, asks_s=5)  # the approval was answered and asked again: a new row
    code, line = ch.tool("--command", "open", "--source", "voice", "--target", "oldest", "--expect", token, "--json")
    assert code == 2 and line["result"] == "refused" and line["ok"] is False


def test_no_key_is_4_and_nothing_is_sent_or_logged(ch):
    sent = []
    lines = []
    code = tool.main(list(SNOOZE_ARGS), ch.env(), out=lines.append, send=lambda *a: sent.append(a))
    assert code == 4 and not sent and json.loads(lines[0])["result"] == "refused" and ch.collector.desk.log == []
    assert tool.main(list(SNOOZE_ARGS), {}, out=lines.append) == 4  # no LOCALAPPDATA, no key file named


@pytest.mark.parametrize("which", ["wrong", "ingest", "app"])
def test_a_wrong_key_the_ingest_token_or_the_app_secret_is_never_verified(ch, tmp_path, which):
    ch.pair()
    key = {"wrong": os.urandom(32), "ingest": a5.INGEST_KEY, "app": a5.APP_KEY}[which]
    other = tmp_path / "other-key"
    other.write_text(key.hex() + "\n", encoding="ascii")
    code, line = ch.tool(*SNOOZE_ARGS, env=ch.env(other))
    assert code == 3 and line["result"] == "refused"
    assert ch.collector.settings.quiet == quiet.EMPTY and ch.collector.desk.log == []  # refused before the key check


def test_a_planted_desk_key_equal_to_the_app_secret_or_ingest_token_signs_nothing(ch):
    for planted in (a5.APP_KEY, a5.INGEST_KEY):
        (ch.made.secret_dir / desk.KEY_FILE).write_text(planted.hex() + "\n", encoding="ascii")
        time.sleep(0.02)
        assert ch.tool(*SNOOZE_ARGS)[0] == 3 and ch.collector.desk.log == []


def test_unpair_ends_the_key_at_once(ch):
    ch.pair()
    old = (ch.made.secret_dir / desk.KEY_FILE).read_text(encoding="ascii")
    assert ch.tool(*SNOOZE_ARGS)[0] == 0
    desk.pairing_command(ch.collector.desk, {"desk": "pair"})  # a new pairing: the old key is refused
    stale = ch.made.tmp / "old-key"
    stale.write_text(old, encoding="ascii")
    assert ch.tool(*SNOOZE_ARGS, env=ch.env(stale))[0] == 3
    desk.pairing_command(ch.collector.desk, {"desk": "unpair"})
    assert ch.tool(*SNOOZE_ARGS)[0] == 4  # the key file is gone
    assert ch.tool(*SNOOZE_ARGS, env=ch.env(stale))[0] == 3  # and a copy signs nothing


def test_a_rate_limit_is_5_only_when_verified(tmp_path):
    made = Desk(tmp_path, bucket=sr.RateBucket(desk.RATE_BURST, desk.RATE_PER_S, clock=lambda: 0.0))
    try:
        made.pair()
        codes = [made.tool("--command", "focus", "--source", "voice", "--target", "oldest", "--json")[0]
                 for _ in range(desk.RATE_BURST + 2)]
        assert codes == [0] * desk.RATE_BURST + [5, 5]
        assert [(e["reason"], e["count"]) for e in made.collector.desk.log][-1:] == [("rate_limited", 2)]  # folded
    finally:
        made.close()


def test_a_forged_429_from_a_port_squatter_is_3(tmp_path):
    import http.server

    class Squatter(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers["Content-Length"]))
            payload = b'{"error":"rate limited"}'
            self.send_response(429)
            self.send_header("X-MC-Auth-Response", "0" * 64)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Squatter)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        key = tmp_path / desk.KEY_FILE
        key.write_text(os.urandom(32).hex() + "\n", encoding="ascii")
        lines = []
        code = tool.main(list(SNOOZE_ARGS), {"MC_DESK_KEY_FILE": str(key), "MC_COLLECTOR_PORT": str(server.server_port)},
                         out=lines.append)
        assert code == 3 and json.loads(lines[0])["result"] == "refused"
    finally:
        server.shutdown()
        server.server_close()


def test_an_unreachable_collector_is_3(tmp_path):
    key = tmp_path / desk.KEY_FILE
    key.write_text(os.urandom(32).hex() + "\n", encoding="ascii")
    lines = []
    assert tool.main(list(SNOOZE_ARGS), {"MC_DESK_KEY_FILE": str(key), "MC_COLLECTOR_PORT": "1"}, out=lines.append) == 3


def test_a_body_the_route_refuses_is_logged_and_the_tool_calls_it_usage(ch):
    ch.pair()
    status, _h, answer, auth = a5.signed(ch.made.port, bytes.fromhex(
        (ch.made.secret_dir / desk.KEY_FILE).read_text(encoding="ascii").strip()), "POST", desk.ROUTE,
        {**body("approve"), "command": "approve"})
    assert status == 400 and ch.collector.desk.log[-1]["reason"] == "bad_request"
    assert ch.collector.desk.log[-1]["command"] is None
    assert tool.outcome("d1", "ok", 400, {"error": "bad request"})[0] == 64


def test_the_route_is_on_its_own_principal_and_pool():
    assert channel.POOL_CAPS[desk.POOL] == 1
    route = desk.desk_route(type("C", (), {"stop": threading.Event(), "desk": None})(), desk.DeskPrincipal(Path(".")))
    assert route.pool == desk.POOL and route.max_body == desk.MAX_BODY and isinstance(route.principal,
                                                                                       desk.DeskPrincipal)


def test_the_tools_proof_is_the_channels():
    header = channel.sign_request(b"k" * 32, "POST", desk.ROUTE, b"{}")
    assert tool._proof(b"k" * 32, header, 200, b"{}") == channel.sign_response(b"k" * 32, header, 200, b"{}")


# --- the tool's answers ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("state, status, answer, code, result", [
    ("ok", 200, {"ok": True, "id": "d1", "result": "done", "undo": True, "reason": "done"}, 0, "done"),
    ("ok", 200, {"ok": True, "id": "d1", "result": "nothing", "undo": False, "reason": "no_change"}, 0, "nothing"),
    ("ok", 200, {"ok": False, "id": "d1", "result": "refused", "undo": False, "reason": "changed"}, 2, "refused"),
    ("ok", 200, {"ok": True, "id": "d2", "result": "done", "undo": True}, 3, "refused"),  # another command's answer
    ("ok", 200, {"ok": True, "id": "d1", "result": "approved", "undo": True}, 3, "refused"),
    ("ok", 200, {"ok": False, "id": "d1", "result": "done", "undo": True}, 3, "refused"),
    ("ok", 429, {"error": "rate limited"}, 5, "refused"),
    ("ok", 503, {"error": "busy"}, 3, "refused"),
    ("unverified", 429, None, 3, "refused"), ("down", None, None, 3, "refused")])
def test_only_a_verified_answer_is_done_refused_or_rate_limited(state, status, answer, code, result):
    got, line = tool.outcome("d1", state, status, answer)
    assert (got, line["result"]) == (code, result) and line["id"] == "d1"
    # (5.2 RP: + `reason`, only from a verified answer that carried a known word; never on 3, 5 or 64)
    carried = code in (0, 2) and isinstance(answer, dict) and "reason" in answer
    assert set(line) == {"ok", "id", "result", "undo"} | ({"reason"} if carried else set())
    if carried:
        assert line["reason"] == answer["reason"]


def test_the_line_never_carries_more_than_the_five_fields():
    line = tool.outcome("d1", "ok", 200, {"ok": True, "id": "d1", "result": "done", "undo": True, "reason": "done",
                                          "label": LABEL})[1]
    assert line == {"ok": True, "id": "d1", "result": "done", "undo": True, "reason": "done"}


@pytest.mark.parametrize("reason", ["approved", "", None, 5, ["done"], "not_allowed ", LABEL])
def test_an_unknown_reason_from_the_route_is_dropped(reason):
    for result, ok in (("done", True), ("refused", False)):
        line = tool.outcome("d1", "ok", 200, {"ok": ok, "id": "d1", "result": result, "undo": False,
                                              "reason": reason})[1]
        assert "reason" not in line and line["result"] == result


def test_not_allowed_reaches_the_desk_as_its_reason():
    code, line = tool.outcome("d1", "ok", 200, {"ok": False, "id": "d1", "result": "refused", "undo": False,
                                                "reason": "not_allowed"})
    assert code == 2 and line == {"ok": False, "id": "d1", "result": "refused", "undo": False, "reason": "not_allowed"}


USAGE = [
    [], ["--command", "seen", "--source", "voice"],  # no target
    ["--command", "approve", "--source", "voice", "--target", "oldest"],
    ["--command", "seen", "--source", "agent", "--target", "oldest"],
    ["--command", "seen", "--source", "voice", "--target", "30"],
    ["--command", "seen", "--source", "voice", "--target", "-1"],
    ["--command", "seen", "--source", "voice", "--target", "01"],
    ["--command", "seen", "--source", "voice", "--target", "newest"],
    ["--command", "snooze", "--source", "voice", "--target", "oldest"],
    ["--command", "snooze", "--source", "voice", "--target", "oldest", "--minutes", "30"],
    ["--command", "snooze", "--source", "voice", "--target", "oldest", "--minutes", "15.0"],
    ["--command", "snooze", "--source", "voice", "--target", "oldest", "--minutes", "015"],
    ["--command", "focus", "--source", "voice", "--target", "oldest", "--minutes", "99"],
    ["--command", "focus", "--source", "voice", "--target", "oldest", "--minutes", "-0"],
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--minutes", "15"],
    ["--command", "open", "--source", "voice", "--target", "oldest", "--minutes", "0"],
    ["--command", "undo", "--source", "voice", "--target", "oldest"],
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--undo-of", "d1"],
    ["--command", "undo", "--source", "voice", "--target", "oldest", "--undo-of", "-x"],
    ["--command", "undo", "--source", "voice", "--target", "oldest", "--undo-of", "x" * 65],
    ["--command", "undo", "--source", "voice", "--target", "oldest", "--undo-of", "d1", "--expect", "abc"],
    ["--command", "focus", "--source", "voice", "--target", "oldest", "--expect", "abc"],
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--expect", "a b"],
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--expect", "x" * 41],
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--expect", "-abc"],
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--json", "--json"],
    ["--command", "seen", "--command", "open", "--source", "voice", "--target", "oldest"],
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--port", "1"],
    ["--command", "seen", "--source", "voice", "--targ", "oldest"],  # an abbreviation
    ["--command", "seen", "--source", "voice", "--target", "oldest", "extra"],
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--help"],
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--text-stdin"],  # RP's flag: not yet
]


@pytest.mark.parametrize("argv", USAGE)
def test_every_usage_error_is_64_never_2(argv, tmp_path):
    sent, lines = [], []
    key = tmp_path / desk.KEY_FILE
    key.write_text(os.urandom(32).hex() + "\n", encoding="ascii")
    code = tool.main(argv, {"MC_DESK_KEY_FILE": str(key)}, out=lines.append, send=lambda *a: sent.append(a))
    assert code == 64 and not sent
    line = json.loads(lines[0])
    assert line["result"] == "refused" and line["ok"] is False and desk.ID_RX.fullmatch(line["id"])


@pytest.mark.parametrize("argv", [
    ["--command", "seen", "--source", "voice", "--target", "oldest", "--json"],
    ["--command", "seen", "--source", "gesture", "--target", "0", "--expect", "abc_-9"],
    ["--command", "snooze", "--source", "voice", "--target", "29", "--minutes", "60"],
    ["--command", "focus", "--source", "voice", "--target", "oldest"],
    ["--command", "focus", "--source", "voice", "--target", "oldest", "--minutes=0"],
    ["--command", "open", "--source", "voice", "--target", "oldest", "--expect", "Z"],
    ["--command", "undo", "--source", "voice", "--target", "oldest", "--undo-of", "d0123:a.b-c_"]])
def test_good_arguments_are_sent_as_the_routes_body(argv, tmp_path):
    sent, lines = [], []
    key = tmp_path / desk.KEY_FILE
    key.write_text(os.urandom(32).hex() + "\n", encoding="ascii")

    def send(k, port, raw):
        sent.append(json.loads(raw))
        return "down", None, None

    assert tool.main(argv, {"MC_DESK_KEY_FILE": str(key)}, out=lines.append, send=send) == 3
    assert desk.parse_body(sent[0]) == sent[0]  # exactly what the route takes


def test_the_done_when_line_exits_64():
    import children
    import sys
    done = children.run([sys.executable, str(Path(tool.__file__)), "--command", "focus", "--minutes", "99",
                           "--source", "voice", "--target", "oldest", "--json"], capture_output=True, timeout=60,
                          env={**os.environ, "MC_DESK_KEY_FILE": "nope"})
    assert done.returncode == 64 and json.loads(done.stdout)["result"] == "refused"


def test_the_tool_never_prints_a_label_run_id_path_or_token(ch):
    ch.pair()
    lines = []
    for argv in (SNOOZE_ARGS, ("--command", "open", "--source", "voice", "--target", "oldest")):
        tool.main(list(argv), ch.env(), out=lines.append)
    text = "\n".join(lines)
    key = (ch.made.secret_dir / desk.KEY_FILE).read_text(encoding="ascii").strip()
    for secret in (LABEL, ASKS, DONE, str(ch.made.secret_dir), key, token_of(ch.collector, INPUT)):
        assert secret not in text


# --- the status tool (what mc-desk reads) ------------------------------------------------------------------------------------
def test_the_status_tool_keeps_good_tokens_oldest_and_capabilities_and_drops_bad_ones(host):
    service = sr.StatusService(store_path=None, launcher=lambda: host.launcher, counts=lambda: host.status_counts,
                               salt=lambda: desk.salt_of(host), quiet_state=lambda: host.settings.quiet)
    listed = service.answer([], listing=True)
    rows = agents_status.clean_agents(listed["agents"])
    assert [r["token"] for r in rows] == [r["token"] for r in listed["agents"]]
    assert agents_status.clean_oldest(listed["oldest"], rows) == listed["oldest"]
    assert agents_status.clean_capabilities(listed["capabilities"]) == list(desk.CAPABILITIES)
    for bad in ("-abc", "a b", "x" * 41, 7, None, ""):
        assert agents_status.clean_agent({**listed["agents"][0], "token": bad}, 0) is None
    untokened = {k: v for k, v in listed["agents"][0].items() if k != "token"}
    assert "token" not in agents_status.clean_agent(untokened, 0)  # a collector from before CM: no key at all
    assert agents_status.clean_oldest(99, rows) is None and agents_status.clean_oldest(True, rows) is None
    assert agents_status.clean_capabilities(["seen", "approve", "seen", 3]) == ["seen"]
    assert agents_status.clean_capabilities("seen") == []


# --- the contract's constants ----------------------------------------------------------------------------------------------
def test_the_tool_and_the_rules_share_their_constants():
    assert tool.COMMANDS == desk.COMMANDS and tool.SOURCES == desk.SOURCES and tool.ROW_COMMANDS == desk.ROW_COMMANDS
    assert tool.REASONS == desk.REASONS  # (5.2 RP: the line's `reason` words)
    assert tool.SNOOZE_MINUTES == desk.SNOOZE_MINUTES == quiet.SNOOZE_MINUTES and tool.FOCUS_MINUTES == desk.FOCUS_MINUTES
    assert tool.ID_RX.pattern == desk.ID_RX.pattern and tool.TOKEN_RX.pattern == desk.TOKEN_RX.pattern
    assert tool.KEY_FILE == desk.KEY_FILE and tool.ROUTE == desk.ROUTE and tool.MAX_REF == desk.MAX_REF
    assert desk.MAX_REF == sr.MAX_AGENT_ROWS - 1 and tool.RESULTS == desk.RESULTS
    assert agents_status.TOKEN_RX.pattern == desk.TOKEN_RX.pattern
    assert set(desk.CAPABILITIES) <= set(agents_status.CAPABILITIES)
    assert desk.ROW_STATUSES == sr.ROW_STATUSES and desk.ROW_KINDS == sr.ROW_KINDS


MC_DESK = Path(__file__).resolve().parents[1].parent / "mc-desk" / "voice" / "commands.py"


def mc_desk_candidates(env=None):
    """Where ..\\mc-desk may be: $MC_DESK_DIR if set, the sibling of this checkout, and the sibling of the main checkout
    (this may be a side-session worktree). Derived, never a fixed per-user path (5.2 DF, security nit 6)."""
    env = os.environ if env is None else env
    main_root = eta.main_checkout(Path(__file__).resolve().parents[1])
    found = [Path(env["MC_DESK_DIR"]) / "voice" / "commands.py"] if env.get("MC_DESK_DIR") else []
    return found + [MC_DESK, main_root.parent / "mc-desk" / "voice" / "commands.py"]


def _mc_desk_text():
    found = next((p for p in mc_desk_candidates() if p.is_file()), None)
    if found is None:
        pytest.skip("..\\mc-desk is not here: its constants can't be compared")
    return found.read_text(encoding="utf-8")


def _const(text, name):
    match = re.search(rf"^{name} = (.+?)(?:  #.*)?$", text, re.M)
    assert match, name
    return match.group(1).strip()


def test_the_tool_matches_mc_desks_constants():
    text = _mc_desk_text()
    flags = {n: _const(text, n).strip('"') for n in ("FLAG_COMMAND", "FLAG_SOURCE", "FLAG_TARGET", "FLAG_MINUTES",
                                                     "FLAG_UNDO_OF", "FLAG_JSON", "FLAG_EXPECT")}
    assert set(flags.values()) <= set(tool.FLAGS)
    words = {_const(text, n).strip('"') for n in ("TOOL_SEEN", "TOOL_SNOOZE", "TOOL_FOCUS", "TOOL_OPEN", "TOOL_UNDO",
                                                  "TOOL_REPLY")}  # (5.2 RP: + reply)
    assert words == set(tool.COMMANDS)
    assert _const(text, "SOURCE").strip('"') in tool.SOURCES and _const(text, "TARGET").strip('"') == "oldest"
    assert {_const(text, n).strip('"') for n in ("TOOL_DONE", "TOOL_NOTHING", "TOOL_REFUSED")} == set(tool.RESULTS)
    assert {_const(text, n).strip('"') for n in ("FIELD_OK", "FIELD_ID", "FIELD_RESULT", "FIELD_UNDO")} == \
        {"ok", "id", "result", "undo"}
    assert _const(text, "SNOOZE_MINUTES") == "frozenset((15, 60))" and tuple(tool.SNOOZE_MINUTES) == (15, 60)
    assert _const(text, "FOCUS_MINUTES") == "frozenset((0, 30, 60))" and tuple(tool.FOCUS_MINUTES) == (0, 30, 60)
    assert _const(text, "ID_PATTERN") == f'r"{tool.ID_RX.pattern}"'
    assert _const(text, "TOKEN_PATTERN") == f'r"{tool.TOKEN_RX.pattern}"'
    assert float(_const(text, "UNDO_WINDOW_S")) == desk.UNDO_WINDOW_S
    exits = dict(re.findall(r"^\s+(\d+): (KIND_\w+),", text, re.M))
    assert exits == {"2": "KIND_REFUSED", "3": "KIND_UNREACHABLE", "4": "KIND_UNPAIRED", "5": "KIND_RATE_LIMITED",
                     "64": "KIND_USAGE"}
    assert (tool.EXIT_REFUSED, tool.EXIT_UNVERIFIED, tool.EXIT_UNPAIRED, tool.EXIT_RATE, tool.EXIT_USAGE) == \
        (2, 3, 4, 5, 64)
    assert re.search(r'"focus_on": \(TOOL_FOCUS, None,', text)  # focus with no minutes: the tool takes it
    assert tool.parse(["--command", "focus", "--source", "voice", "--target", "oldest", "--json"]).minutes_value is None
    assert _const(text, "TOOL_PATH").endswith('tools\\agents_command.py"')


# --- the demo stand-in ------------------------------------------------------------------------------------------------------
def test_the_demo_pairs_and_snoozes_the_oldest_by_the_same_rules(tmp_path):
    path = da.populate_demo_store(tmp_path / "agents-demo.sqlite3")
    demo = da.DemoCollector(path)
    assert demo.desk_command("focus", minutes=30) == (401, {"error": "unauthorized"})  # unpaired: refused, unlogged
    assert demo.desk.log == [] and demo.agent_settings.quiet.focus is None
    assert demo.settings({"desk": "pair"}).body == {"error": "presence unavailable"}  # 5.2 AS: Hello first (none yet)
    assert demo.settings({"desk": "pair", "hello": demo_hello(demo, "desk_pair")}).body == {"ok": True, "paired": True}
    assert demo.desk_command("snooze", minutes=15)[1]["reason"] == "nothing_waiting"  # the demo has no your-turn row yet
    da.b4_raise(demo, "finished")
    da.b4_raise(demo, "finished")  # two finished turns: the desk acts on these only
    status, payload = demo.desk_command("snooze", minutes=15)
    assert status == 200 and payload["result"] == "done"
    ((run_id, _mark, _until),) = demo.agent_settings.quiet.snoozes
    view = desk.load_view(path.with_name(desk.DESK_FILE), datetime.now(timezone.utc))
    assert view["paired"] is True and view["recent"][0]["command"] == "snooze"
    status, payload = demo.desk_command("open", target="oldest")
    assert payload["result"] == "done" and demo.desk.open_req["run_id"] != run_id  # the next oldest: snoozed skipped
    assert demo.desk_command("snooze", minutes=30)[0] == 400
    da.b4_reset(demo)
    assert demo.desk.log == [] and demo.desk.paired() is False


def test_the_attention_answer_serves_the_desk(tmp_path):
    path = da.populate_demo_store(tmp_path / "agents-demo.sqlite3")
    demo = da.DemoCollector(path)
    demo.settings({"desk": "pair", "hello": demo_hello(demo, "desk_pair")})  # (5.2 AS: with Hello)
    da.b4_raise(demo, "finished")
    demo.desk_command("open")
    view = api.AgentsView(path, load_agents_settings=demo.load_settings)
    answer = api.attention(view, "full")
    assert answer["desk"]["paired"] is True and answer["desk"]["open"]["id"] == demo.desk.open_req["id"]
    assert [e["command"] for e in answer["desk"]["recent"]] == ["open"]
    bare = api.attention(api.AgentsView(None), "full")
    assert bare["desk"] == {"paired": False, "recent": [], "open": None, "reply": None}


def test_mc_desk_is_looked_for_beside_the_checkout_never_at_a_fixed_user_path(tmp_path):
    # 5.2 DF: no tracked file names a real user's folder
    assert not re.search(r"[A-Za-z]:[\/]Users[\/]", Path(__file__).read_text(encoding="utf-8"))
    plain = mc_desk_candidates({})
    assert plain[0] == MC_DESK and plain[-1].name == "commands.py" and plain[-1].parent.name == "voice"
    assert plain[-1].parent.parent.name == "mc-desk"
    with_env = mc_desk_candidates({"MC_DESK_DIR": str(tmp_path)})
    assert with_env[0] == tmp_path / "voice" / "commands.py" and with_env[1:] == plain
