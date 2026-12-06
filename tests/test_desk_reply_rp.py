"""Stage 5.2 RP: the desk's `reply` command (docs/briefs/s5-2-rp-desk-reply.md).

Under test: core/agents/desk_reply.py (the body, the target rules, the token, one pending reply, the rate limit, the
expiry, the app's view / tap / cancel, `sent`, the length-only log), its wiring in core/agents/desk.py (the command,
undo, the desk file's marker, capabilities), tools/agents_command.py's reply (stdin, strict arguments, exit codes),
the collector's settings route and server.py's re-check, the demo stand-in, and that no agent path makes or sends a
reply. The reply never delivers anything: the user pastes it and presses Enter in the Claude app (the real gate).
Synthetic ids and texts, temp folders and in-process collectors only: never the real store, key or any user file.
"""

import io
import json
import os
import re
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agents_a5_fixtures as a5
import pytest
from as_hello import demo_hello  # 5.2 AS
import test_agents_a3b as a3b
import test_desk_cm as cm

from core.agents import api, collector, desk, desk_reply, projects, quiet, status_route as sr
from core.agents.store import to_ts
from tools import agents_command as tool
from tools import demo_agents as da

MAIN = da.run_id("claude-code", 0xD1)  # a main session in your turn (the oldest)
MAIN2 = da.run_id("claude-code", 0xD2)  # a second main session in your turn
SIDE = da.run_id("claude-code", 0xD3)  # a side session in your turn (its parent is MAIN2)
AG = da.run_id("antigravity", 0xD4)  # an Antigravity run in your turn
ASKS = da.run_id("claude-code", 0xD5)  # waiting for approval
WORKING = da.run_id("claude-code", 0xD6)
STUCK = da.run_id("claude-code", 0xD7)
IDLE = da.run_id("claude-code", 0xD8)
LOOPS = da.run_id("claude-code", 0xD9)  # a loop's own session in your turn (its parent is the loop's run)
TEXT = "CANARYreply go ahead with option 2"
LABEL = "CANARYproj"
VEGA = da.DEMO_HASHES[1]
ALL = (MAIN, MAIN2, SIDE, AG, ASKS, WORKING, STUCK, IDLE, LOOPS)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class Wall:
    def __init__(self):
        self.t = datetime.now(timezone.utc)

    def __call__(self):
        return self.t


def cand(run, status, reason, seconds, now, *, kind="claude", parent=None, label=LABEL):
    return sr.Candidate(run, label, kind, status, reason, float(seconds), parent, began=to_ts(now - timedelta(seconds=seconds)))


def board(now, only=None, *, main_s=300, main2_s=100):
    rows = {"main": cand(MAIN, "your_turn", None, main_s, now),
            "main2": cand(MAIN2, "your_turn", None, main2_s, now),
            "side": cand(SIDE, "your_turn", None, 900, now, parent=MAIN2),
            "ag": cand(AG, "your_turn", None, 950, now, kind="antigravity"),
            "loop": cand(LOOPS, "your_turn", None, 980, now, parent=IDLE),
            "asks": cand(ASKS, "needs_you", "approval", 1000, now),
            "working": cand(WORKING, "working", None, 30, now),
            "stuck": cand(STUCK, "stuck", None, 1800, now),
            "idle": cand(IDLE, "idle", None, 30, now)}
    return {"agents": tuple(v for k, v in rows.items() if only is None or k in only)}


@pytest.fixture
def host(tmp_path):
    now = datetime.now(timezone.utc)
    c, path = a3b.a_collector(tmp_path)
    c.tracker.feed([da.started(run, to_ts(now - timedelta(hours=1)), project=VEGA) for run in ALL])
    c.status_counts = board(now, only=("main", "side", "ag", "loop", "asks", "working", "stuck", "idle"))
    c.launcher = cm.FakeLauncher([cm.ask()])
    c.mono, c.wall = Clock(), Wall()
    c.desk = desk.DeskState(None, path, mono=c.mono, wall=c.wall)
    c.desk._paired_flag = True
    c.now = now
    with c.store:
        yield c


def targets(c):
    return desk._targets(c, c.wall())[0]


def ref_of(c, key):
    return next(t.ref for t in targets(c) if t.key == key)


def token_of(c, key):
    return next(t.token for t in targets(c) if t.key == key)


def body(target="oldest-your-turn", expect="x", text=TEXT, cid=None, source="voice", **extra):
    out = {"id": cid or "d" + os.urandom(8).hex(), "command": "reply", "source": source, "target": target,
           "minutes": None, "undo_of": None, "expect": expect, "text": text}
    out.update(extra)
    return out


def reply(c, target="oldest-your-turn", expect=None, text=TEXT, listening=True, **kw):
    if expect is None:
        expect = token_of(c, MAIN)
    parsed = desk.parse_body(body(target, expect, text, **kw))
    assert parsed is not None
    if listening:
        c.desk.heard_app()  # the app's server polled the collector just now (the app is open)
    return desk.run(c, parsed)


def app(c, action, cid):
    return c._settings_command({"desk_reply": action, "id": cid})


def later(c, seconds):
    c.mono.t += seconds
    c.wall.t += timedelta(seconds=seconds)


def file_text(c):
    return Path(c.settings_path).with_name(desk.DESK_FILE).read_text(encoding="utf-8")


# --- the body ----------------------------------------------------------------------------------------------------------------
def test_the_route_takes_a_reply_body_exactly():
    raw = body(expect="tok_-9")
    assert desk.parse_body(raw) == raw
    by_ref = body(3, expect="t", source="gesture")
    assert desk.parse_body(by_ref) == by_ref
    longest = "a" * 118 + "!~"  # 120 printable ASCII characters, mc-desk's REPLY_TEXT_MAX
    assert desk.parse_body(body(text=longest))["text"] == longest


# Fix round (second review): characters that render as nothing (or hide what follows) and so could carry words the user
# never sees on the card or in the Claude app's box. Built with chr() so the test file itself holds none of them.
INVISIBLE = {
    "variation selector": chr(0xFE0F), "variation selector 1": chr(0xFE00), "variation selector supplement": chr(0xE0100),
    "variation selector supplement end": chr(0xE01EF), "combining grapheme joiner": chr(0x034F),
    "hangul filler": chr(0x3164), "halfwidth hangul filler": chr(0xFFA0), "khmer vowel inherent": chr(0x17B4),
    "mongolian free variation selector": chr(0x180B), "braille blank": chr(0x2800),
    "stacked combining marks": chr(0x0301) * 30, "zero width space": chr(0x200B), "zero width joiner": chr(0x200D),
    "bidi override": chr(0x202E), "byte order mark": chr(0xFEFF), "line separator": chr(0x2028),
    "no-break space": chr(0xA0), "accented letter": chr(0xE9), "emoji": chr(0x1F600),
    "newline": "\n", "tab": "\t", "carriage return": "\r", "delete": chr(0x7F), "nul": chr(0),
}


@pytest.mark.parametrize("name", sorted(INVISIBLE))
def test_only_printable_ascii_passes_the_text_rule(name):
    hidden = "yes, go ahead" + INVISIBLE[name] + "and push to main"
    assert desk_reply.clean_text(hidden) is None and tool.clean_text(hidden) is None
    assert desk.parse_body(body(text=hidden)) is None  # the route refuses too


def test_a_reply_of_only_invisible_characters_is_refused():
    for text in (chr(0x3164) * 5, chr(0x2800), chr(0xFE0F) * 3, chr(0x034F) + chr(0x200B), " " * 4):
        assert desk_reply.clean_text(text) is None and tool.clean_text(text) is None


@pytest.mark.parametrize("bad", [
    {"text": None}, {"text": ""}, {"text": "   "}, {"text": "a" * 121}, {"text": "line\nbreak"}, {"text": "bell\x07"},
    {"text": "tab\tin"}, {"text": " leading"}, {"text": "trailing "}, {"text": "caf" + chr(0xE9)},
    {"text": 5}, {"expect": None}, {"expect": "bad token!"}, {"expect": "a" * 41}, {"minutes": 15},
    {"undo_of": "d1"}, {"target": "oldest"}, {"target": 30}, {"target": "1"}, {"source": "agent"}, {"id": "-x"},
])
def test_a_reply_body_breaking_a_rule_is_refused(bad):
    assert desk.parse_body(body(**bad)) is None


def test_a_reply_body_with_a_missing_or_extra_key_is_refused():
    raw = body()
    assert desk.parse_body({k: v for k, v in raw.items() if k != "text"}) is None
    assert desk.parse_body({**raw, "extra": 1}) is None
    assert desk.parse_body({**raw, "command": "seen"}) is None  # (a row command never carries text)


def test_the_text_rules_are_the_same_in_the_tool_the_collector_and_mc_desk():
    samples = ["ok", " ", "", "a" * 120, "a" * 121, "x\ny", "x\ry", "x" + chr(0), "x" + chr(0x7F) + "y", "~ !",
               "caf" + chr(0xE9), "x" + chr(0xFE0F), "x y", "trailing  ", " lead", "all `~` {}|\\ ascii"]
    for text in samples:
        assert tool.clean_text(text) == desk_reply.clean_text(text), repr(text)
    assert tool.TEXT_MAX == desk_reply.TEXT_MAX == desk.MAX_LENGTH == 120
    assert tool.TEXT_RX.pattern == desk_reply.TEXT_RX.pattern
    assert tool.OLDEST_YOUR_TURN == desk_reply.OLDEST_YOUR_TURN and tool.REPLY == desk_reply.COMMAND
    assert len(json.dumps(body(expect="t" * 40, text="a" * 120, cid="d" * 64))) < desk.MAX_BODY


def test_a_label_the_card_would_show_is_held_to_the_same_rule():
    assert desk_reply.clean_label("Vega project") == "Vega project" and desk_reply.clean_label("") == ""
    for bad in ("Vega" + chr(0x202E) + "x", "Vega" + chr(0x3164), "x" * 121, None, 5):
        assert desk_reply.clean_label(bad) is None


# --- the target ----------------------------------------------------------------------------------------------------------------
def test_a_reply_to_the_one_main_session_waits_for_the_user_and_delivers_nothing(host):
    events_before = host.store.count()
    status, payload = reply(host)
    assert status == 200 and payload == {"ok": True, "id": payload["id"], "result": "done", "undo": False,
                                         "reason": "waiting"}
    pending = host.desk.reply.pending
    assert pending.run_id == MAIN and pending.text == TEXT and pending.label == LABEL
    assert host.store.count() == events_before and host.settings.quiet == quiet.EMPTY  # nothing typed, stored or changed
    (entry,) = host.desk.log
    assert (entry["command"], entry["result"], entry["reason"], entry["status"], entry["kind"], entry["length"]) == \
        ("reply", "done", "waiting", "your_turn", "claude", len(TEXT))


def test_two_main_sessions_waiting_need_a_named_one(host):
    host.status_counts = board(host.now)
    status, payload = reply(host)
    assert (status, payload["result"], payload["reason"]) == (200, "refused", "ambiguous")
    assert host.desk.reply.pending is None
    later(host, 11)
    status, payload = reply(host, ref_of(host, MAIN2), token_of(host, MAIN2))
    assert payload["result"] == "done" and host.desk.reply.pending.run_id == MAIN2


def test_no_main_session_waiting_is_refused_changed_as_cm_does_with_expect(host):
    # (review finding 6: the desk read a waiting session to get its token, so none now means it moved on; CM's rule)
    host.status_counts = board(host.now, only=("side", "ag", "loop", "asks", "working", "stuck", "idle"))
    status, payload = reply(host, expect="anytoken")
    assert (payload["result"], payload["reason"], payload["ok"]) == ("refused", "changed", False)
    assert host.desk.reply.pending is None


def test_a_launch_request_never_gets_a_reply_even_shaped_like_a_main_session():
    row = {"status": "your_turn", "kind": "claude"}
    main = desk.Target(0, MAIN, row, None, 1.0, False, "t")
    assert desk_reply.may_reply(main) and not desk_reply.may_reply(main._replace(request=True))
    assert not desk_reply.may_reply(main._replace(parent=MAIN2))


def test_a_refused_reply_never_takes_the_undo_slot_from_the_pending_one(host):
    # (review finding 2) A waits; B is refused `pending`, then C is rate limited; "undo" of A still cancels A
    first = reply(host)[1]["id"]
    later(host, 11)
    assert reply(host)[1]["reason"] == "pending"
    assert reply(host)[0] == 429
    answer = desk.run(host, desk.parse_body(cm.body("undo", undo_of=first)))[1]
    assert (answer["result"], answer["reason"]) == ("done", "cancelled") and host.desk.reply.pending is None


@pytest.mark.parametrize("key", [SIDE, AG, LOOPS, ASKS, WORKING, STUCK, IDLE, cm.REQ])
def test_a_reply_goes_to_a_main_claude_session_in_your_turn_only(host, key):
    status, payload = reply(host, ref_of(host, key), token_of(host, key))
    assert (payload["result"], payload["reason"]) == ("refused", "not_allowed") and host.desk.reply.pending is None


# Fix round: both family edges and loop repos, through status_route.collector_agents on real event shapes.
E_MAIN, E_SIDE, E_SUB, E_LOOP, E_DET, E_ENV = (da.run_id("claude-code", n) for n in (0xE1, 0xE2, 0xE3, 0xE4, 0xE5, 0xE6))
E_PROJECT, E_LOOP_PROJECT = "h:aaaaaaaaaaaaaaaa", "h:dddddddddddddddd"


def edge_events(now):
    """Six sessions, each with a finished turn: a main one; a side session (the desktop index's spawnedFrom edge); a
    subagent; a session the user started in a loop repo; a DETACHED side session (the index drops its parent:
    lineageDetached); a session whose parent is on its own transcript envelope only."""
    at = lambda s: to_ts(now - timedelta(seconds=s))  # noqa: E731
    events = []
    for n, (run, kw) in enumerate(((E_MAIN, {}), (E_SIDE, {}), (E_SUB, {"parent": E_MAIN, "link": "subagent"}),
                                   (E_LOOP, {}), (E_DET, {}), (E_ENV, {"parent": E_MAIN, "link": "side-session"}))):
        events += [da.started(run, at(600), project=E_LOOP_PROJECT if run == E_LOOP else E_PROJECT, **kw),
                   da.turn_ended(run, at(120))]
        data = {"desktop_id": da.demo_desktop_id(n + 1)}
        if run == E_SIDE:
            data.update(parent_desktop_id=da.demo_desktop_id(1), parent_link="side-session", side_session=True)
        events.append(da._event("run.info", kind="claude-code", key=f"{run}:info", ts=at(590), run=run, data=data,
                                source="claude.desktop-index"))
    return events


def test_only_main_sessions_outside_loop_repos_get_a_reply_on_either_family_edge(host, tmp_path):
    import dataclasses as dc
    from core.agents import agents_settings
    from core.agents.salt import Salt
    from core.agents.store import Store
    loop_repo, plain_repo = tmp_path / "mc-loop-x", tmp_path / "plain"
    (loop_repo / "immutable").mkdir(parents=True)
    (loop_repo / "loop.json").write_text("{}", encoding="utf-8")  # (existence only: the code never opens it)
    plain_repo.mkdir()
    keys = {projects.project_key(str(loop_repo)): E_LOOP_PROJECT, projects.project_key(str(plain_repo)): E_PROJECT}
    host.launcher.hash_value = lambda key: keys.get(key, "h:eeeeeeeeeeeeeeee")
    host.launcher.settings = lambda: types.SimpleNamespace(repos=[types.SimpleNamespace(path=str(loop_repo)),
                                                                 types.SimpleNamespace(path=str(plain_repo))])
    host.launcher.loops = types.SimpleNamespace(runs={})
    assert desk_reply.loop_projects(host) == frozenset({E_LOOP_PROJECT})  # the plain repo is not a loop repo
    with Store(tmp_path / "edges.sqlite3", Salt.fixed()) as store:
        store.append(edge_events(host.now))
        made = collector.Collector(store, {}, settings=agents_settings.AgentsSettings(status="file", side_sessions=True))
        made.rebuild()
        rows = made.tracker.snapshot(host.now, relevant_only=True)
        rows[E_ENV] = dc.replace(rows[E_ENV], parent_run_id=None)  # the index lost it: the envelope edge alone remains
        host.status_counts = sr.collector_counts(made, rows, host.now)
    cands = {c.run_id: c for c in host.status_counts["agents"]}
    assert E_SUB not in cands  # (a subagent is never its own row here)
    assert (cands[E_ENV].parent_id, cands[E_ENV].edge) == (None, E_MAIN)  # only meta.parent carries it
    assert cands[E_SIDE].edge == E_MAIN and cands[E_DET].edge is None and cands[E_LOOP].project == E_LOOP_PROJECT
    allowed = {}
    for key in cands:
        host.desk.reply.pending = None  # (each its own try: no reply waiting, no rate history)
        host.desk.reply.times.clear()
        allowed[key] = reply(host, ref_of(host, key), token_of(host, key))[1]["reason"]
    assert allowed[E_MAIN] == "waiting"
    assert allowed[E_DET] == "waiting"  # a detached side session counts as a main session
    assert {allowed[k] for k in (E_SIDE, E_ENV, E_LOOP)} == {"not_allowed"}


def test_a_detached_side_session_alone_is_a_main_session(host, tmp_path):
    from core.agents import agents_settings
    from core.agents.salt import Salt
    from core.agents.store import Store
    with Store(tmp_path / "det.sqlite3", Salt.fixed()) as store:
        store.append([e for e in edge_events(host.now) if e["run_id"] == E_DET])
        made = collector.Collector(store, {}, settings=agents_settings.AgentsSettings(status="file", side_sessions=True))
        made.rebuild()
        host.status_counts = sr.collector_counts(made, made.tracker.snapshot(host.now, relevant_only=True), host.now)
    assert reply(host, expect=token_of(host, E_DET))[1]["reason"] == "waiting"


def test_a_reply_waits_only_while_the_app_is_listening(host):
    status, payload = reply(host, listening=False)  # the app never polled: closed
    assert (payload["result"], payload["reason"]) == ("refused", "app_closed") and host.desk.reply.pending is None
    host.desk.heard_app()
    later(host, desk.APP_LISTEN_S + 1)  # it stopped polling
    assert reply(host, listening=False)[1]["reason"] == "app_closed"
    later(host, 11)
    assert reply(host)[1]["reason"] == "waiting"


def test_a_label_with_hidden_characters_reaches_the_card_empty(host):
    host.status_counts = {"agents": (cand(MAIN, "your_turn", None, 300, host.now, label="Vega" + chr(0x3164) + "x"),)}
    cid = reply(host)[1]["id"]
    assert app(host, "view", cid)[1]["reply"]["label"] == ""


def test_a_ref_off_the_list_is_refused(host):
    assert reply(host, 29, "t")[1]["reason"] == "not_listed"


def test_expect_must_match_the_targets_token(host):
    assert reply(host, expect="stale")[1]["reason"] == "changed"
    old = token_of(host, MAIN)
    later(host, 11)
    host.status_counts = board(host.now, only=("main",), main_s=20)  # a new turn end: the user came back meanwhile
    assert reply(host, expect=old)[1]["reason"] == "changed" and host.desk.reply.pending is None


def test_one_pending_reply_at_a_time(host):
    first = reply(host)[1]
    later(host, 11)
    second = reply(host)[1]
    assert (second["result"], second["reason"]) == ("refused", "pending")
    assert host.desk.reply.pending.id == first["id"]


def test_reply_requests_are_rate_limited_one_per_10s_and_20_an_hour(host):
    first = reply(host)[1]
    assert app(host, "cancel", first["id"])[1]["result"] == "cancelled"
    status, payload = reply(host)
    assert (status, payload) == (429, {"error": "rate limited"}) and host.desk.log[-1]["reason"] == "rate_limited"
    for _n in range(19):  # 1 counted so far (a limited call doesn't count); every 10 s one more (refused: pending)
        later(host, 10)
        assert reply(host)[0] == 200
    later(host, 10)
    assert reply(host)[0] == 429  # the 21st in the hour
    later(host, 3600)
    assert reply(host)[0] == 200


# --- expiry, the app's tap, cancel, undo -------------------------------------------------------------------------------------
def test_a_pending_reply_expires_after_two_minutes(host):
    cid = reply(host)[1]["id"]
    assert desk.load_view(Path(host.settings_path).with_name(desk.DESK_FILE), host.wall(),
                          check=lambda _p: None)["reply"]["id"] == cid
    later(host, desk_reply.PENDING_TTL_S)
    assert app(host, "view", cid) == (200, {"ok": True, "result": "gone", "reply": None})
    assert host.desk.reply.pending is None and host.desk.log[-1]["reason"] == "expired"
    assert desk.load_view(Path(host.settings_path).with_name(desk.DESK_FILE), host.wall(),
                          check=lambda _p: None)["reply"] is None


def test_the_app_sees_the_text_and_the_tap_rechecks_and_hands_it_back_once(host):
    cid = reply(host)[1]["id"]
    status, viewed = app(host, "view", cid)
    assert status == 200 and viewed["result"] == "waiting" and viewed["reply"]["text"] == TEXT
    assert viewed["reply"]["run_id"] == MAIN and viewed["reply"]["label"] == LABEL
    assert viewed["reply"]["length"] == len(TEXT) and host.desk.reply.pending is not None  # a view changes nothing
    status, opened = app(host, "open", cid)
    assert opened["result"] == "opened" and opened["reply"]["text"] == TEXT and host.desk.reply.pending is None
    assert app(host, "open", cid)[1] == {"ok": True, "result": "gone", "reply": None}  # once only
    assert [e["reason"] for e in host.desk.log] == ["waiting", "opened"]


@pytest.mark.parametrize("change", ["new_turn_end", "working", "gone", "needs_you"])
def test_the_tap_refuses_when_the_session_changed_since_the_desk_heard_the_user(host, change):
    cid = reply(host)[1]["id"]
    if change == "new_turn_end":
        host.status_counts = board(host.now, only=("main",), main_s=5)
    elif change == "working":
        host.status_counts = {"agents": (cand(MAIN, "working", None, 5, host.now),)}
    elif change == "needs_you":
        host.status_counts = {"agents": (cand(MAIN, "needs_you", "input", 5, host.now),)}
    else:
        host.status_counts = board(host.now, only=("idle",))
    status, payload = app(host, "open", cid)
    assert payload == {"ok": True, "result": "changed", "reply": None} and host.desk.reply.pending is None
    assert host.desk.log[-1]["result"] == "refused" and host.desk.log[-1]["reason"] == "changed"


def test_cancel_drops_the_pending_reply(host):
    cid = reply(host)[1]["id"]
    assert app(host, "cancel", cid)[1]["result"] == "cancelled"
    assert app(host, "open", cid)[1]["result"] == "gone" and host.desk.log[-1]["reason"] == "cancelled"


def test_an_unknown_id_or_a_bad_shape_changes_nothing(host):
    cid = reply(host)[1]["id"]
    assert app(host, "open", "d0000")[1]["result"] == "gone" and host.desk.reply.pending.id == cid
    for bad in ({"desk_reply": "send", "id": cid}, {"desk_reply": "open"}, {"desk_reply": "open", "id": cid, "x": 1},
                {"desk_reply": "open", "id": "-bad"}, {"desk_reply": "open", "id": 5}):
        assert host._settings_command(bad) == (400, {"error": "invalid request"})
    assert host.desk.reply.pending.id == cid


def test_the_settings_file_being_unreadable_never_blocks_a_tap(host):
    cid = reply(host)[1]["id"]
    host.settings = st_invalid()
    assert app(host, "open", cid)[1]["result"] == "opened"


def st_invalid():
    from core.agents import agents_settings as st
    return st.AgentsSettings(status="invalid")


def test_undo_cancels_a_pending_reply_but_never_one_the_user_was_handed(host):
    cid = reply(host)[1]["id"]
    undo = cm.body("undo", undo_of=cid)
    assert desk.run(host, desk.parse_body(undo))[1]["result"] == "done" and host.desk.reply.pending is None
    assert [e["reason"] for e in host.desk.log] == ["waiting", "cancelled", "cancelled"]
    later(host, 11)
    cid = reply(host)[1]["id"]
    app(host, "open", cid)
    answer = desk.run(host, desk.parse_body(cm.body("undo", undo_of=cid)))[1]
    assert (answer["result"], answer["reason"]) == ("nothing", "nothing_to_undo")


def test_a_new_pairing_or_unpairing_drops_the_pending_reply(host):
    reply(host)
    host.desk.pair()
    assert host.desk.reply.pending is None
    later(host, 11)
    reply(host)
    host.desk.unpair()
    assert host.desk.reply.pending is None


# --- `sent` ---------------------------------------------------------------------------------------------------------------------
def prompted(run, at, source="user"):
    data = {} if source is None else {"source": source}
    return {"type": "turn.prompted", "run_id": run, "ts": to_ts(at), "data": data}


def opened_reply(c):
    cid = reply(c)[1]["id"]
    app(c, "open", cid)
    return cid


def test_the_users_prompt_in_that_session_after_the_tap_logs_sent(host):
    cid = opened_reply(host)
    result = types.SimpleNamespace(reassigned=0, filled=0)
    host._after_append([], [prompted(MAIN, host.wall() + timedelta(seconds=5))], result)  # the collector's own hook
    assert host.desk.log[-1]["reason"] == "sent" and host.desk.log[-1]["id"] == cid
    assert host.desk.log[-1]["length"] == len(TEXT) and host.desk.reply.opened is None
    desk_reply.observe(host, [prompted(MAIN, host.wall() + timedelta(seconds=9))])
    assert [e["reason"] for e in host.desk.log].count("sent") == 1  # once


@pytest.mark.parametrize("event", [
    lambda h: prompted(MAIN, h.wall() + timedelta(seconds=5), "sdk"),  # a machine prompt
    lambda h: prompted(MAIN, h.wall() + timedelta(seconds=5), "loop_wakeup"),
    lambda h: prompted(MAIN2, h.wall() + timedelta(seconds=5)),  # another session
    lambda h: prompted(MAIN, h.wall() - timedelta(seconds=5)),  # before the tap
    lambda h: {**prompted(MAIN, h.wall() + timedelta(seconds=5)), "type": "turn.ended"},
])
def test_anything_else_is_not_sent(host, event):
    opened_reply(host)
    desk_reply.observe(host, [event(host)])
    assert "sent" not in [e["reason"] for e in host.desk.log] and host.desk.reply.opened is not None


def test_a_prompt_with_no_source_counts_as_the_users_and_the_window_closes(host):
    opened_reply(host)
    desk_reply.observe(host, [prompted(MAIN, host.wall() + timedelta(seconds=1), None)])
    assert host.desk.log[-1]["reason"] == "sent"
    later(host, 11)
    opened_reply(host)
    later(host, desk_reply.SENT_WINDOW_S)
    desk_reply.observe(host, [prompted(MAIN, host.wall())])
    assert [e["reason"] for e in host.desk.log].count("sent") == 1


def test_a_pending_reply_past_its_time_is_logged_expired_by_the_next_append(host):
    reply(host)
    later(host, desk_reply.PENDING_TTL_S + 1)
    desk_reply.observe(host, [])
    assert host.desk.reply.pending is None and host.desk.log[-1]["reason"] == "expired"


# --- the log and the words ---------------------------------------------------------------------------------------------------------
def test_the_words_never_reach_the_log_the_desk_file_or_the_store(host):
    cid = opened_reply(host)
    desk_reply.observe(host, [prompted(MAIN, host.wall() + timedelta(seconds=1))])
    later(host, 11)
    reply(host, expect="stale")
    text = file_text(host) + json.dumps(host.desk.log)
    assert all(x not in text for x in (TEXT, "CANARY", MAIN, token_of(host, MAIN)))
    assert [e["length"] for e in host.desk.log] == [len(TEXT)] * 4 and cid in text
    store_bytes = Path(host.store.path).read_bytes() if hasattr(host.store, "path") else b""
    assert TEXT.encode() not in store_bytes


def test_a_log_entry_from_before_rp_still_reads_and_a_planted_length_drops_it():
    entry = desk.log_entry(datetime.now(timezone.utc), "d1", "voice", "seen", None, None, "done", "done")
    old = {k: v for k, v in entry.items() if k != "length"}
    assert desk.valid_entry(old) == {**old, "length": None}
    for bad in (0, 121, "12", 1.5, True):
        assert desk.valid_entry({**entry, "length": bad}) is None
        assert desk.log_entry(datetime.now(timezone.utc), "d1", "voice", "reply", None, None, "done", "waiting",
                              length=bad)["length"] is None  # nor is one ever written
    assert desk.valid_entry({**entry, "length": 120})["length"] == 120


@pytest.mark.parametrize("raw", [None, [], {"id": "d1"}, {"id": "-d", "until": "x"}, {"id": "d1", "until": "2020"},
                                 {"id": "d1", "until": "2020-01-01T00:00:00.000Z"}, {"id": "d1", "until": "x", "t": 1}])
def test_a_bad_or_old_marker_is_no_reply(raw):
    assert desk_reply.valid_marker(raw, datetime.now(timezone.utc)) is None


def test_a_marker_too_far_ahead_is_no_reply():
    now = datetime.now(timezone.utc)
    assert desk_reply.valid_marker({"id": "d1", "until": to_ts(now + timedelta(seconds=60))}, now) is not None
    assert desk_reply.valid_marker({"id": "d1", "until": to_ts(now + timedelta(seconds=600))}, now) is None


# --- server.py's side ----------------------------------------------------------------------------------------------------------
def test_server_forwards_only_the_reply_shapes_and_rechecks_the_answer():
    import server
    assert server.agents_desk_reply.normalize_app_change({"desk_reply": "open", "id": "d1"}) == \
        {"desk_reply": "open", "id": "d1"}
    served = {"id": "d1", "text": TEXT, "label": LABEL, "run_id": MAIN, "until": to_ts(datetime.now(timezone.utc)),
              "length": len(TEXT)}
    good = {"ok": True, "result": "opened", "reply": served}
    assert desk_reply.served_app_answer(good) == good
    assert desk_reply.served_app_answer({"ok": True, "result": "gone", "reply": None})["reply"] is None
    for bad in ({**good, "result": "sent"}, {**good, "ok": False}, {**good, "reply": None},
                {**good, "reply": {**served, "text": "x\ny"}}, {**good, "reply": {**served, "length": 3}},
                {**good, "reply": {**served, "text": "x\ny", "length": 3}},  # a planted text, its length right
                {**good, "reply": {**served, "run_id": "nope"}}, {**good, "reply": {**served, "extra": 1}},
                {"ok": True, "result": "gone", "reply": served}, {**good, "reply": {**served, "label": "x" * 121}}):
        assert desk_reply.served_app_answer(bad) is None


@pytest.mark.parametrize("change", [{"desk_reply": "open", "id": "d1", "x": 1}, {"desk_reply": "send", "id": "d1"},
                                    {"desk_reply": "open", "id": "-bad"}, {"desk_reply": "open"}])
def test_the_settings_route_refuses_a_bad_reply_shape_without_calling_the_collector(tmp_path, change):
    from fastapi.testclient import TestClient
    (tmp_path / "agents").mkdir()
    fake = a3b.FakeCollector()
    app_, _ = a3b.app_for(tmp_path, collector=fake)
    with TestClient(app_) as client:
        response = a3b.signed(client, "POST", "/api/agents/settings", change)
        assert response.status_code == 400 and response.verified and fake.changes == []


def test_the_settings_route_passes_the_tap_on_and_never_an_unverified_reply(tmp_path):
    from fastapi.testclient import TestClient
    (tmp_path / "agents").mkdir()
    served = {"id": "d1", "text": TEXT, "label": LABEL, "run_id": MAIN, "until": to_ts(datetime.now(timezone.utc)),
              "length": len(TEXT)}
    good = {"ok": True, "result": "opened", "reply": served}
    fake = a3b.FakeCollector(api.CollectorAnswer("ok", good, 200))
    app_, _ = a3b.app_for(tmp_path, collector=fake)
    with TestClient(app_) as client:
        response = a3b.signed(client, "POST", "/api/agents/settings", {"desk_reply": "open", "id": "d1"})
        assert response.status_code == 200 and response.verified and response.json() == good
        assert fake.changes == [{"desk_reply": "open", "id": "d1"}]
        fake.answer = api.CollectorAnswer("ok", {**good, "reply": {**served, "text": "x\ny", "length": 3}}, 200)
        response = a3b.signed(client, "POST", "/api/agents/settings", {"desk_reply": "open", "id": "d1"})
        assert response.status_code == 502 and "x\ny" not in response.text


def test_the_demo_reply_route_never_echoes_a_malformed_body(tmp_path):
    # (review finding 12: FastAPI's own 422 would echo the input, which is the reply's words)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    path = da.populate_demo_store(tmp_path / "demo.sqlite3")
    app_ = FastAPI()
    da.add_demo_routes(app_, api.AgentsConfig(api.DEMO_KEY, path, da.DemoCollector(path), demo=True))
    with TestClient(app_) as client:
        for raw in (json.dumps([TEXT]), json.dumps(TEXT), TEXT):
            response = client.post("/api/demo/agents/desk-reply", content=raw.encode(),
                                   headers={"Content-Type": "application/json"})
            assert response.json() == {"status": 400, "error": "bad request"} and "CANARY" not in response.text


def test_the_attention_answer_serves_the_marker_never_the_words(tmp_path):
    path = da.populate_demo_store(tmp_path / "agents-demo.sqlite3")
    demo = da.DemoCollector(path)
    demo.settings({"desk": "pair", "hello": demo_hello(demo, "desk_pair")})  # (5.2 AS: with Hello)
    da.b4_raise(demo, "finished")
    status, payload = demo.desk_reply(TEXT)
    assert payload["result"] == "done", payload
    view = api.AgentsView(path, load_agents_settings=demo.load_settings)
    answer = api.attention(view, "full")
    assert answer["desk"]["reply"]["id"] == payload["id"] and TEXT not in json.dumps(answer)
    seen = demo.settings({"desk_reply": "view", "id": payload["id"]})
    assert seen.status == 200 and seen.body["reply"]["text"] == TEXT
    tapped = demo.settings({"desk_reply": "open", "id": payload["id"]})
    assert tapped.status == 200 and tapped.body["result"] == "opened", tapped.body
    assert desk_reply.served_app_answer(tapped.body) == tapped.body  # what server.py passes on


# --- the tool ----------------------------------------------------------------------------------------------------------------------
REPLY_ARGS = ("--command", "reply", "--source", "voice", "--target", "oldest-your-turn", "--expect", "tok", "--text-stdin",
              "--json")


@pytest.fixture
def key(tmp_path):
    path = tmp_path / "desk-key"
    path.write_text(os.urandom(32).hex() + "\n", encoding="ascii")
    return path


@pytest.fixture
def run_tool(key):
    def run(argv, stdin_bytes=b"ok", env=None):
        sent, lines = [], []

        def fake_send(_key, _port, raw):
            sent.append(json.loads(raw))
            # (the collector says undo false; a planted true is still never shown for a reply)
            return "ok", 200, {"ok": True, "id": sent[-1]["id"], "result": "done", "undo": True, "reason": "waiting"}

        code = tool.main(list(argv), env or {"MC_DESK_KEY_FILE": str(key)}, out=lines.append, send=fake_send,
                         stdin=io.BytesIO(stdin_bytes))
        return code, (json.loads(lines[0]) if lines else None), sent, lines
    return run


def test_the_tool_sends_the_text_from_stdin_and_never_prints_it(run_tool):
    code, line, sent, lines = run_tool(REPLY_ARGS, (TEXT + "\r\n").encode())
    assert code == 0 and line == {"ok": True, "id": line["id"], "result": "done", "undo": False,  # never undoable
                                  "reason": "waiting"}  # (waiting for the user's confirm, not sent)
    assert sent[0]["text"] == TEXT and sent[0]["target"] == "oldest-your-turn" and sent[0]["expect"] == "tok"
    assert TEXT not in "".join(lines)
    code, _line, sent, _l = run_tool(("--command", "reply", "--source", "voice", "--target", "oldest", "--expect", "t",
                                      "--text-stdin", "--json"), b"hi")
    assert code == 0 and sent[0]["target"] == "oldest-your-turn"  # the brief's `oldest` means the same
    code, _line, sent, _l = run_tool(("--command", "reply", "--source", "voice", "--target", "4", "--expect", "t",
                                      "--text-stdin", "--json"), b"hi\n")
    assert sent[0]["target"] == 4 and sent[0]["text"] == "hi"


@pytest.mark.parametrize("data", [b"", b"\n", b"   ", b"a" * 121, b"line\nbreak", b"bell\x07", b"\xff\xfe",
                                  chr(0x202E).encode(), b"a" * 900, chr(0xE9).encode() * 5, b" lead", bytes([0x78, 0x7F])])
def test_a_text_breaking_a_rule_is_64_and_nothing_is_sent(run_tool, data):
    code, line, sent, _l = run_tool(REPLY_ARGS, data)
    assert code == 64 and sent == [] and line["result"] == "refused"


@pytest.mark.parametrize("argv", [
    ("--command", "reply", "--source", "voice", "--target", "oldest-your-turn", "--expect", "t", "--json"),  # no stdin flag
    ("--command", "reply", "--source", "voice", "--target", "oldest-your-turn", "--text-stdin", "--json"),  # no expect
    ("--command", "seen", "--source", "voice", "--target", "oldest", "--text-stdin", "--json"),
    ("--command", "snooze", "--source", "voice", "--target", "oldest-your-turn", "--minutes", "15", "--json"),
    ("--command", "reply", "--source", "voice", "--target", "oldest-your-turn", "--expect", "t", "--text-stdin",
     "--minutes", "15"),
    ("--command", "reply", "--source", "voice", "--target", "oldest-your-turn", "--expect", "t", "--text-stdin",
     "--undo-of", "d1"),
    ("--command", "reply", "--source", "voice", "--target", "oldest-your-turn", "--expect", "bad token", "--text-stdin"),
    ("--command", "reply", "--source", "voice", "--target", "30", "--expect", "t", "--text-stdin"),
    ("--command", "reply", "--source", "voice", "--target", "oldest-your-turn", "--expect", "t", "--text-stdin",
     "--text-stdin"),
    ("--command", "reply", "--source", "voice", "--target", "oldest-your-turn", "--expect", "t", "--text", "hi"),
])
def test_every_reply_usage_error_is_64(run_tool, argv):
    code, _line, sent, _l = run_tool(argv)
    assert code == 64 and sent == []


def test_a_byte_order_mark_from_a_shell_pipe_is_dropped_and_120_ascii_fit(run_tool):
    # (review finding 11: some shells' pipes start with a BOM; it is dropped before the printable-ASCII rule)
    bom = chr(0xFEFF)
    code, line, sent, _l = run_tool(REPLY_ARGS, (bom + "hi there" + chr(13) + chr(10)).encode())
    assert code == 0 and sent[0]["text"] == "hi there"
    longest = "a" * 120
    code, line, sent, _l = run_tool(REPLY_ARGS, (bom + longest + chr(13) + chr(10)).encode())
    assert code == 0 and sent[0]["text"] == longest
    assert run_tool(REPLY_ARGS, (bom + longest + "x").encode())[0] == 64
    assert run_tool(REPLY_ARGS, (bom + "yes" + chr(0x1F600)).encode())[0] == 64  # an emoji: not printable ASCII


def test_no_key_is_4_and_nothing_is_sent(run_tool, tmp_path):
    code, _line, sent, _l = run_tool(REPLY_ARGS, env={"MC_DESK_KEY_FILE": str(tmp_path / "none")})
    assert code == 4 and sent == []


# --- end to end on the channel (the real route, principal, writer and settings route) -----------------------------------------------
@pytest.fixture
def ch(tmp_path):
    made = cm.Desk(tmp_path, bucket=sr.RateBucket(100, 100.0))  # (CM's own bucket is tested there; here the reply's)
    made.collector.status_counts = board(made.now, only=("main", "side", "asks", "working"))
    made.pair()
    yield made
    made.close()


def ch_reply(ch, *extra, text=TEXT, expect=None, target="oldest-your-turn"):
    service = ch.collector.status_service if hasattr(ch.collector, "status_service") else None
    if expect is None:
        rows = desk._targets(ch.collector, datetime.now(timezone.utc))[0]
        expect = next(t.token for t in rows if t.key == MAIN)
    lines = []
    ch.collector.desk.heard_app()  # the app is open
    code = tool.main(["--command", "reply", "--source", "voice", "--target", str(target), "--expect", expect,
                      "--text-stdin", "--json", *extra], ch.env(), out=lines.append, stdin=io.BytesIO(text.encode()))
    del service
    return code, json.loads(lines[0])


def test_end_to_end_a_reply_waits_the_app_taps_and_the_user_sends_it(ch):
    code, line = ch_reply(ch)
    assert code == 0 and line["result"] == "done" and line["undo"] is False
    client = api.CollectorClient(a5.APP_KEY, ch.made.port)  # the app's server: the app secret, the settings route
    viewed = client.settings({"desk_reply": "view", "id": line["id"]})
    assert viewed.state == "ok" and desk_reply.served_app_answer(viewed.body)["reply"]["text"] == TEXT
    opened = client.settings({"desk_reply": "open", "id": line["id"]})
    assert opened.state == "ok" and opened.body["result"] == "opened"
    ch.collector._after_append([], [prompted(MAIN, datetime.now(timezone.utc) + timedelta(seconds=1))],
                               types.SimpleNamespace(reassigned=0, filled=0))
    assert [e["reason"] for e in ch.collector.desk.log] == ["waiting", "opened", "sent"]


def test_end_to_end_refusals_carry_their_exit_codes(ch):
    times = ch.collector.desk.reply.times  # (each call below would otherwise wait out the 10 s gap)
    assert ch_reply(ch, expect="stale")[0] == 2  # token mismatch
    times.clear()
    ch.collector.status_counts = board(ch.now, only=("main", "main2"))
    assert ch_reply(ch, expect="any")[0] == 2  # two waiting, none named
    times.clear()
    ch.collector.status_counts = board(ch.now, only=("main", "asks"))
    asks_ref = next(t.ref for t in desk._targets(ch.collector, datetime.now(timezone.utc))[0] if t.key == ASKS)
    assert ch_reply(ch, expect="any", target=asks_ref)[0] == 2  # not your turn
    times.clear()
    assert ch_reply(ch)[0] == 0
    times.clear()
    assert ch_reply(ch)[0] == 2  # another reply still waiting
    ch.collector.desk.reply.pending = None
    times.clear()
    assert ch_reply(ch, text="x" * 121)[0] == 64  # too long (the tool's own check: nothing sent)
    assert ch_reply(ch)[0] == 0
    assert ch_reply(ch)[0] == 5  # rate limited (verified)


def test_the_app_secret_cannot_send_a_desk_reply_and_the_desk_key_cannot_tap(ch, tmp_path):
    other = tmp_path / "app-as-desk"
    other.write_text(a5.APP_KEY.hex() + "\n", encoding="ascii")
    lines = []
    code = tool.main(list(REPLY_ARGS), ch.env(other), out=lines.append, stdin=io.BytesIO(b"hi"))
    assert code == 3 and ch.collector.desk.reply.pending is None  # the desk route: never the app secret
    code, line = ch_reply(ch)
    desk_key = bytes.fromhex((ch.made.secret_dir / desk.KEY_FILE).read_text(encoding="ascii").strip())
    tap = api.CollectorClient(desk_key, ch.made.port).settings({"desk_reply": "open", "id": line["id"]})
    assert tap.state == "unverified" and ch.collector.desk.reply.pending is not None  # the settings route: not the desk key


def test_the_hook_ingest_and_the_status_route_never_make_a_reply(ch):
    status, _answer = ch.made.hook({"hook_event_name": "UserPromptSubmit", "session_id": a5.RUN, "prompt": TEXT,
                                    "desk_reply": "open", "text": TEXT})
    ch.made.pump()
    assert ch.collector.desk.reply.pending is None and ch.collector.desk.log == []
    assert TEXT not in json.dumps(ch.made.events())  # the hook's words are dropped (an event only)


# --- who can make a reply: only the desk's command ---------------------------------------------------------------------------------
def test_only_the_desk_command_makes_a_pending_reply_and_nothing_types_into_a_session():
    root = Path(__file__).resolve().parents[1]
    makers = []
    for path in list((root / "core").rglob("*.py")) + [root / "server.py"] + list((root / "tools").glob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.name == "mutation_check.py":
            continue  # (the planted bugs quote the code)
        if re.search(r"\breply\.pending = (?!None)", text):
            makers.append(path.name)
        if path.name != "desk.py" and "desk_reply.request(" in text:
            makers.append("request:" + path.name)
    assert makers == ["desk_reply.py"]
    desk_text = (root / "core" / "agents" / "desk.py").read_text(encoding="utf-8")
    assert desk_text.count("desk_reply.request(") == 1
    reply_text = (root / "core" / "agents" / "desk_reply.py").read_text(encoding="utf-8")
    for forbidden in ("subprocess", "send_message", "--resume", "SendKeys", "keybd_event", "pyautogui", "clipboard"):
        assert forbidden not in reply_text.split('"""', 2)[2], forbidden  # (the docstring may name them; the code never)


def test_the_launch_schema_takes_no_reply(tmp_path):
    from core.agents import launcher
    words = json.dumps([getattr(launcher, n) for n in dir(launcher) if n.isupper()
                        and isinstance(getattr(launcher, n), (str, tuple, frozenset, dict))], default=list)
    assert "desk_reply" not in words and '"reply"' not in words


def test_capabilities_name_reply_now_that_it_is_built(tmp_path):
    assert "reply" in desk.CAPABILITIES and "reply" in desk.COMMANDS and "reply" in tool.COMMANDS
    from tools import agents_status
    assert agents_status.clean_capabilities(list(desk.CAPABILITIES))[-1] == "reply"


def test_the_reply_matches_mc_desks_proposed_call():
    text = cm._mc_desk_text()
    assert cm._const(text, "TOOL_REPLY").strip('"') == tool.REPLY
    assert cm._const(text, "FLAG_TEXT_STDIN").strip('"') in tool.FLAGS
    assert cm._const(text, "REPLY_TARGET").strip('"') == tool.OLDEST_YOUR_TURN
    assert cm._const(text, "REPLY_ENCODING").strip('"') == "utf-8"
    assert int(cm._const(text, "REPLY_TEXT_MAX")) == tool.TEXT_MAX
    assert "\" \" <= c <= \"~\"" in text  # its valid_reply: printable ASCII, as ours
    assert cm._const(text, "CAP_REPLY").strip('"') in desk.CAPABILITIES
    assert cm._const(text, "CAPABILITIES_FIELD").strip('"') == "capabilities"
