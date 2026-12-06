"""Stage 5.2 TL: the end-of-turn label and a trustworthy ETA (docs/briefs/s5-2-turn-label.md).

Synthetic events, payloads and transcripts only (tests/agents_fixtures.py, test_background_work.py and the A5 harness
shapes); no real transcript, store, token or settings is opened. Covers:
  * the label's meaning: each label x background open or not x an old label after new activity x no label, as served
    on the live board, the attention list and Your turn (the page) and on the editor panel's `--list --json` row (the
    status route, through tools/agents_status.py), one test per caller; the alert a needs-you label raises; a restart
    and a refold;
  * when a label applies: the turn end after it, a new turn (any prompt, a wake-up, new work) ending it, its lead and
    age limits, a subagent's never read, the louder label on a tie, order-free;
  * the source (tools/turn_label.py through the hooks' ingest route): the fixed enum, refused for anything else, no
    text stored, a claim read only when live, the session id from $CLAUDE_CODE_SESSION_ID, the token never printed;
  * the ETA: scope from fixtures of a full run and a focused one (the -W and --opt=a::b bug), the old scope-less
    history left out, the served scope and recent runs, the short words and the ring's fraction at start, middle, the
    edge and over, on the tool's side (the page's side is in frontend/src/widgets/agents-status/eta.test.tsx);
  * the stale item (step BW's completion grace, checked here: no fix needed).
"""

import io
import json
import threading
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timedelta, timezone

import agents_a5_fixtures as a5
import agents_fixtures as fx
import pytest
import test_background_work as bw
import wi_n_fixtures as wn

from core.agents import api, collector, eta, hook_ingest, schema, your_turn
from core.agents import projections as pj
from core.agents import status_route as sr
from core.agents.adapters import claude_transcript as ct
from core.agents.store import Store, to_ts
from tools import agents_status as tool
from tools import demo_agents as da
from tools import turn_label

T, RUN, SUB, ago = bw.T, bw.RUN, bw.SUB, bw.ago
TESTS_ITEM = "h:6666666666666666"
LABEL_AT = 70  # s before T: the agent's last action, between its last message (90) and its turn end (60)


def label(value, seconds, run=RUN, *, claim="live", parent=None):
    """A turn.labeled as the hook ingest stores it (a claim of the hooks' source kind)."""
    ts = ago(seconds)
    event = schema.build_event("turn.labeled", agent_kind="claude-code", native_key=f"{run}:hook:TurnLabel:{ts}", ts=ts,
                               observed_ts=ts, run_id=run, data={"label": value}, source_kind=hook_ingest.SOURCE_KIND,
                               adapter_version=hook_ingest.ADAPTER_VERSION, attribution="path", auth=hook_ingest.AUTH,
                               parent_run_id=parent, root_run_id=parent or run, link="subagent" if parent else None)
    event["source"]["claim"] = claim
    schema.validate_event(event)
    return event


def open_test_item(seconds=120):
    return bw.bg("bg.started", TESTS_ITEM, seconds)


def case(value, background, *, old=False):
    """A session whose turn ended 60 s ago (the registry went idle at 58), labelled `value` (None: no label) just
    before; with `background` a test run it started is still going. `old`: the label was for that turn, and a newer
    turn (the user's prompt, its work, its end, no label) followed."""
    events = bw.idle_run()
    if value is not None:
        own = label_call(LABEL_AT + 1)  # (FX2: its own call and its result, as a real label has)
        events += [own, da.tool_ended(RUN, ago(LABEL_AT - 1), own["data"]["tool_use_id"]), label(value, LABEL_AT)]
    if background:
        events.append(open_test_item())
    if old:
        events += [da.prompted(RUN, ago(40)), da.status(RUN, ago(39), "working"), da.usage(RUN, ago(30), 2),
                   da.turn_ended(RUN, ago(20)), da.status(RUN, ago(18), "idle")]
    return events


def snap(events, now=T, **kw):
    return pj.StatusTracker(**kw).feed(events).snapshot(now)


def served(rows, now=T):
    """(status, waiting_for, background, listed in Your turn, an alert open) of RUN, by the page's own functions."""
    from core.agents import alerts
    row = rows[RUN]
    turns = {t.run_id for t in your_turn.your_turn(rows, now)}
    alerting = {a.run_id for a in alerts.open_alerts(rows, now)}
    return row.status, row.waiting_for, pj.background_of(row), RUN in turns, RUN in alerting


# --- the meaning: each label x background x an old label x no label --------------------------------------------------------
TODAY = {False: ("idle", None, None, True, False), True: ("idle", None, "tests", False, False)}  # no label (BG, BW)
WANT = {
    ("needs_you", False): ("waiting_input", pj.LABEL_WAITING, None, False, True),
    ("needs_you", True): ("waiting_input", pj.LABEL_WAITING, None, False, True),  # whatever background is open
    ("your_turn", False): ("idle", None, None, True, False),
    ("your_turn", True): ("idle", None, "tests", True, False),  # listed, and the row keeps its background
    ("continuing", False): ("idle", None, None, True, False),  # (fix round 3) nothing open: today's rules
    ("continuing", True): ("idle", None, "tests", False, False),  # no alert: Idle · tests running
    (None, False): TODAY[False],
    (None, True): TODAY[True],
}
CASES = [(v, b) for v in ("needs_you", "your_turn", "continuing", None) for b in (False, True)]


@pytest.mark.parametrize("value, background", CASES)
def test_each_label_with_or_without_background_work(value, background):
    want = WANT[(value, background)]
    assert served(snap(case(value, background))) == want
    assert served(snap(list(reversed(case(value, background))))) == want  # order-free


@pytest.mark.parametrize("value, background", CASES)
def test_an_old_label_after_a_newer_turn_gives_today_s_rules(value, background):
    rows = snap(case(value, background, old=True))
    assert served(rows) == TODAY[background]
    assert rows[RUN].turn_label is None


def test_a_needs_you_label_is_one_alert_at_its_turn_end_and_on_the_attention_list():
    from core.agents import alerts
    rows = snap(case("needs_you", True))
    assert rows[RUN].since == ago(58)  # the turn end, kept after the newest observation (the registry's idle)
    assert rows[RUN].transitions[-1] == (ago(58), "waiting_input", pj.LABEL_WAITING)
    items = pj.needs_attention(rows, T)
    assert [(i["run_id"], i["reason"], i["waiting_for"]) for i in items] == [(RUN, "waiting_input", "input needed")]
    first = alerts.open_alerts(rows, T)
    later = alerts.open_alerts(snap(case("needs_you", True)), T + timedelta(minutes=5))
    assert [a.kind for a in first] == ["input"] and [a.alert_id for a in first] == [a.alert_id for a in later]


def test_a_needs_you_label_never_overrides_work_a_real_wait_or_an_ended_session():
    working = case("needs_you", False) + [da.status(RUN, ago(10), "working")]  # a new turn the registry saw
    assert snap(working)[RUN].status == "working"
    approval = case("needs_you", False) + [da.status(RUN, ago(10), "waiting_approval", "permission prompt")]
    assert (snap(approval)[RUN].status, snap(approval)[RUN].waiting_for) == ("waiting_approval", "permission prompt")
    ended = case("needs_you", False) + [da.ended(RUN, ago(10))]
    assert snap(ended)[RUN].status == "ended"


# --- when a label applies --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("source", ["user", None, "system", "loop_wakeup", "schedule_wakeup", "poll_event", "sdk"])
def test_any_new_prompt_after_the_label_ends_it(source):
    """A new turn of any kind (the user's prompt, a wake-up, a task's notice) clears the label, even before its work."""
    events = case("continuing", False) + [da.prompted(RUN, ago(10), source)]
    assert snap(events)[RUN].turn_label is None


def test_new_work_after_the_turn_end_ends_it_without_hooks():
    """The fallback without hooks: the next turn's activity after the labelled end."""
    events = [e for e in case("your_turn", True) if e["type"] != "run.status"] + [da.usage(RUN, ago(10), 9)]
    assert snap(events)[RUN].turn_label is None
    assert snap([e for e in case("your_turn", True) if e["type"] != "run.status"])[RUN].turn_label == "your_turn"
    observed = [e for e in case("your_turn", True) if e["type"] != "turn.ended"] + [da.usage(RUN, ago(10), 9)]
    assert snap(observed)[RUN].turn_label is None  # an observed idle with new work after it is no turn end any more


def hook_call(seconds, use, tool="Bash", run=RUN):
    """A PreToolUse as the hook ingest stores it (a live claim of the hooks' source kind), received `seconds` before T."""
    ts = ago(seconds)
    event = schema.build_event("tool.started", agent_kind="claude-code", native_key=f"{run}:hook:PreToolUse:{use}",
                               ts=ts, observed_ts=ts, run_id=run, data={"tool_use_id": use, "tool": tool},
                               source_kind=hook_ingest.SOURCE_KIND, adapter_version=hook_ingest.ADAPTER_VERSION,
                               attribution="path", auth=hook_ingest.AUTH)
    event["source"]["claim"] = "live"
    return event


def test_the_label_s_own_call_reported_late_by_its_hook_never_voids_it():
    """TL fix round 1: the hooks are async: the PreToolUse of the label's own command can arrive after the label."""
    turn = [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(900), "working"), da.prompted(RUN, ago(880)),
            da.usage(RUN, ago(90), 1), label("needs_you", LABEL_AT)]
    stop = [da.turn_ended(RUN, ago(60)), da.status(RUN, ago(58), "idle")]
    own = hook_call(LABEL_AT - 0.05, "toolu_01TlOwnCall000000000001")  # 50 ms after the label
    for events in (turn + [own] + stop, list(reversed(turn + [own] + stop))):
        assert snap(events)[RUN].status == "waiting_input"
    edge = hook_call(LABEL_AT - pj.LABEL_HOOK_LAG_S, "toolu_01TlOwnCall000000000002")
    assert snap(turn + [edge] + stop)[RUN].turn_label == "needs_you"  # (2 s is still its own)
    later = hook_call(LABEL_AT - 3, "toolu_01TlLaterCall0000000001")  # 3 s after: work went on
    assert (snap(turn + [later] + stop)[RUN].status, snap(turn + [later] + stop)[RUN].turn_label) == ("idle", None)


def subagent(seconds_active, *, started=600):
    """A subagent run under RUN, active until `seconds_active` before T."""
    return [da.started(SUB, ago(started), parent=RUN, link="subagent"), da.usage(SUB, ago(seconds_active), 3, parent=RUN)]


def test_a_label_while_a_subagent_works_or_an_agent_call_is_open_is_the_subagent_s():
    """TL fix round 2: a subagent's command carries its parent's session id: its label lands on the parent."""
    turn = [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(900), "working"), da.prompted(RUN, ago(880))]
    end = [label("needs_you", LABEL_AT), da.usage(RUN, ago(65), 4), da.turn_ended(RUN, ago(60)),
           da.status(RUN, ago(58), "idle")]
    use = "toolu_01TlAgentCall000000001"
    call = da.tool_started(RUN, ago(500), "Agent", use)
    open_call = snap(turn + [call] + end)[RUN]
    assert (open_call.status, open_call.turn_label) == ("idle", None)  # the Agent call was open at the label's time
    for done in (da.tool_ended(RUN, ago(100), use), hook_call(500, use, tool="Agent")):
        events = turn + [call] + end + ([done] if done["type"] == "tool.ended" else [done, da.tool_ended(RUN, ago(100), use)])
        assert snap(events)[RUN].turn_label == "needs_you"  # its result came before the label: the parent's own
        assert snap(list(reversed(events)))[RUN].turn_label == "needs_you"
    after = snap(turn + [call, da.tool_ended(RUN, ago(66), use)] + end)[RUN]  # (its result after the label)
    assert after.turn_label is None
    busy = snap(turn + subagent(LABEL_AT - 1) + end)  # (round 2) no label call seen anywhere: a busy subagent alone
    assert (busy[RUN].status, busy[RUN].turn_label) == ("waiting_input", "needs_you")  # never voids it
    lean = pj.StatusTracker(turns=False).feed(turn + subagent(LABEL_AT - 1) + end).snapshot(T, relevant_only=True)
    assert lean[RUN].turn_label == "needs_you"


def label_call(seconds, run=RUN, *, use=None, parent=None):
    """The transcript's tool.started of a Bash call that ran tools/turn_label.py (the adapter's label_call mark)."""
    event = da.tool_started(run, ago(seconds), "Bash", use or f"toolu_01TlLabelCall{int(seconds * 1000):012d}",
                            parent=parent)
    event["data"]["label_call"] = True
    schema.validate_event(event)
    return event


def parent_turn(value="your_turn"):
    """RUN's turn: its prompt, a background subagent launched (its Agent call returned at once), its label at
    LABEL_AT and its turn end at 60."""
    use = "toolu_01TlBgAgentCall00000001"
    return [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(900), "working"),
            da.prompted(RUN, ago(880)), da.tool_started(RUN, ago(800), "Agent", use), da.tool_ended(RUN, ago(799), use),
            label(value, LABEL_AT), da.usage(RUN, ago(65), 4), da.turn_ended(RUN, ago(60)),
            da.status(RUN, ago(58), "idle")]


def busy_subagent():
    """A background subagent under RUN, still working (its own background test run open) after RUN's label."""
    return subagent(LABEL_AT - 5, started=790) + [bw.bg("bg.started", "h:5555555555555555", 300, run=SUB, parent=RUN),
                                                  da.turn_ended(SUB, ago(62))]  # (its turn ended; its tests still run)


def test_the_session_s_own_label_applies_while_its_background_subagent_still_works():
    """TL fix round 2 (second): the brief's problem 1: a planner answers the user while its builder subagent runs."""
    events = parent_turn("your_turn") + busy_subagent() + [label_call(LABEL_AT + 1)]  # (its record time: just before)
    for order in (events, list(reversed(events))):
        rows = snap(order)
        assert rows[RUN].turn_label == "your_turn" and RUN in {t.run_id for t in your_turn.your_turn(rows, T)}
    held = snap(parent_turn("your_turn")[:5] + parent_turn()[6:] + busy_subagent())  # no label: held as today
    assert RUN not in {t.run_id for t in your_turn.your_turn(held, T)}
    needs = snap(parent_turn("needs_you") + busy_subagent() + [label_call(LABEL_AT + 1)])
    assert needs[RUN].status == "waiting_input"
    late = parent_turn("needs_you") + busy_subagent() + [label_call(LABEL_AT - pj.LABEL_HOOK_LAG_S)]  # (+2 s: still its)
    assert snap(late)[RUN].status == "waiting_input"


def test_a_label_only_a_subagent_ran_the_command_for_is_the_subagent_s():
    """A background subagent's label (its call in its own transcript, the shared session id) and a foreground one's
    (its parent's Agent call still open) never land on the parent."""
    background = parent_turn("needs_you") + busy_subagent() + [label_call(LABEL_AT + 1, SUB, parent=RUN)]
    for order in (background, list(reversed(background))):
        row = snap(order)[RUN]
        assert (row.status, row.turn_label) == ("idle", None)
    use = "toolu_01TlFgAgentCall00000001"
    foreground = [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(900), "working"),
                  da.prompted(RUN, ago(880)), da.tool_started(RUN, ago(500), "Agent", use),
                  da.started(SUB, ago(499), parent=RUN, link="subagent"), label_call(LABEL_AT + 1, SUB, parent=RUN),
                  label("your_turn", LABEL_AT), da.usage(SUB, ago(66), 2, parent=RUN), da.tool_ended(RUN, ago(64), use),
                  da.usage(RUN, ago(63), 4), da.turn_ended(RUN, ago(60)), da.status(RUN, ago(58), "idle")]
    for order in (foreground, list(reversed(foreground))):
        assert snap(order)[RUN].turn_label is None
    no_transcript = [e for e in foreground if not e["data"].get("label_call")]  # hooks only: the open call decides
    assert snap(no_transcript)[RUN].turn_label is None
    outside = parent_turn("needs_you") + busy_subagent() + [label_call(LABEL_AT + 61, SUB,
                                                                       parent=RUN)]  # an older label of the subagent's
    assert snap(outside)[RUN].status == "waiting_input"  # (outside the window: no call seen: the open-call rule)


def test_the_session_s_own_call_wins_over_a_subagent_s_and_an_open_agent_call():
    sub_call = label_call(LABEL_AT + 2, SUB, parent=RUN)
    both = parent_turn("needs_you") + busy_subagent() + [sub_call, label_call(LABEL_AT + 1)]
    assert snap(both)[RUN].status == "waiting_input" and snap(list(reversed(both)))[RUN].status == "waiting_input"
    use = "toolu_01TlOpenAgentCall0000001"
    open_agent = parent_turn("needs_you") + [da.tool_started(RUN, ago(500), "Agent", use)]
    assert snap(open_agent)[RUN].turn_label is None  # (no call seen: the open call voids it)
    own_late = open_agent + [label_call(LABEL_AT - 2)]  # its own call, recorded 2 s after the label (clock)
    assert snap(own_late)[RUN].status == "waiting_input"
    assert snap(open_agent + [label_call(LABEL_AT - 3)])[RUN].turn_label is None  # (3 s after: not its call)
    many = parent_turn("needs_you") + busy_subagent() + [sub_call] +         [label_call(3000 + 100 * i) for i in range(pj.MAX_LABEL_CALLS)] + [label_call(LABEL_AT + 1)]
    assert snap(many)[RUN].status == "waiting_input"  # the newest calls are kept, the oldest dropped
    assert len(pj.StatusTracker().feed(many)._runs[RUN].label_calls) == pj.MAX_LABEL_CALLS


def test_a_later_transcript_read_corrects_the_label_and_a_refold_rebuilds_it():
    base = parent_turn("needs_you") + busy_subagent()
    tracker = pj.StatusTracker().feed(base)
    assert tracker.snapshot(T)[RUN].status == "waiting_input"  # (no call seen yet)
    tracker.feed([label_call(LABEL_AT + 1, SUB, parent=RUN)])  # the subagent's transcript is read: it was its label
    assert tracker.snapshot(T)[RUN].status == "idle"
    full = tracker.snapshot(T)
    for run in (RUN, SUB):
        tracker.drop(run)
    tracker.feed([e for e in base + [label_call(LABEL_AT + 1, SUB, parent=RUN)] if e["run_id"] in (RUN, SUB)])
    assert tracker.snapshot(T)[RUN] == full[RUN]


def test_continuing_holds_your_turn_back_only_while_work_is_open():
    """TL fix round 3: once the background run ends (or with nothing open) a "continuing" turn is listed as today."""
    held = snap(case("continuing", True))
    assert RUN not in {t.run_id for t in your_turn.your_turn(held, T)}
    ended = snap(case("continuing", True) + [bw.bg("bg.ended", TESTS_ITEM, 10)])
    assert ended[RUN].turn_label == "continuing" and pj.background_of(ended[RUN]) is None
    # 5.3 E2b item 1: the close (10 s ago) wakes the session: held for HELPER_WAKE_S after it, then listed as today
    assert RUN not in {t.run_id for t in your_turn.your_turn(ended, T)}
    later = T + timedelta(seconds=your_turn.HELPER_WAKE_S - 10)
    assert RUN in {t.run_id for t in your_turn.your_turn(snap(case("continuing", True) + [
        bw.bg("bg.ended", TESTS_ITEM, 10)], later), later)}


def test_work_after_the_label_ends_it_so_a_mid_turn_or_a_subagent_s_label_never_applies():
    """TL review 1: a subagent's command carries its parent's session id, so its label is filed under the parent while
    the parent may still be working; a label applies only when no tool call follows it before the turn end."""
    turn = [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(900), "working"), da.prompted(RUN, ago(880))]
    end = [da.usage(RUN, ago(70), 4), da.turn_ended(RUN, ago(60)), da.status(RUN, ago(58), "idle")]
    work = [da.tool_started(RUN, ago(s), "Bash", f"toolu_01TlWork{s:014d}") for s in (200, 120)]
    for value in ("continuing", "needs_you", "your_turn"):
        mid = snap(turn + [label(value, 250)] + work + end)[RUN]
        assert (mid.status, mid.turn_label) == ("idle", None), value  # today's rules
        assert RUN in {t.run_id for t in your_turn.your_turn(snap(turn + [label(value, 250)] + work + end), T)}
        last = snap(turn + work + [label_call(101), label(value, 100)] + end)[RUN]  # the turn's last word (its own call came before)
        assert last.turn_label == value
    same = turn + [label("needs_you", 120)] + work + end  # a call at the label's own moment is its own command
    assert snap(same)[RUN].turn_label == "needs_you"


def test_a_late_transcript_end_never_moves_the_needs_you_alert():
    """TL review 3: the Stop hook's idle is seen first, the transcript's turn end (a little later by its clock) after."""
    from core.agents import alerts
    base = [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(900), "working"),
            da.prompted(RUN, ago(880)), da.usage(RUN, ago(90), 1), label("needs_you", 70), da.status(RUN, ago(60), "idle")]
    first = alerts.open_alerts(snap(base), T)
    later = alerts.open_alerts(snap(base + [da.turn_ended(RUN, ago(59))]), T)
    assert [a.kind for a in first] == ["input"] and [a.alert_id for a in first] == [a.alert_id for a in later]
    assert snap(base + [da.turn_ended(RUN, ago(59))])[RUN].since == ago(60)


def test_a_label_waits_for_its_turn_end_and_a_label_after_the_end_never_applies():
    mid_turn = [e for e in case("needs_you", False) if e["type"] not in ("turn.ended", "run.status")] + \
        [da.status(RUN, ago(900), "working")]
    assert snap(mid_turn)[RUN].turn_label is None  # its turn has not ended yet (the session is still working)
    late = bw.idle_run() + [label("needs_you", 30)]  # after the end: a stray or forged label on an idle session
    assert snap(late)[RUN].turn_label is None and snap(late)[RUN].status == "idle"


def test_an_observed_idle_is_a_turn_end_before_the_transcript_s_end_arrives():
    """The Stop hook's idle comes before the transcript's turn.ended is read: the label applies at once."""
    events = [e for e in case("needs_you", False) if e["type"] != "turn.ended"]
    rows = snap(events)
    assert rows[RUN].status == "waiting_input" and rows[RUN].since == ago(58)


def test_the_lead_and_the_age_limits():
    long_turn = [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(2500), "working"),
                 da.prompted(RUN, ago(2400)), da.usage(RUN, ago(90), 1), da.turn_ended(RUN, ago(60)),
                 da.status(RUN, ago(58), "idle")]
    early = long_turn + [label("needs_you", 60 + pj.LABEL_LEAD_S + 1)]  # labelled, then 15 min more of work
    assert snap(early)[RUN].turn_label is None
    edge = long_turn + [label("needs_you", 60 + pj.LABEL_LEAD_S)]
    assert snap(edge)[RUN].turn_label == "needs_you"
    before_prompt = bw.idle_run() + [label("needs_you", 885)]  # the previous turn's label (its prompt came at 880)
    assert snap(before_prompt)[RUN].turn_label is None
    # 5.3 E2b item 3: lapsed past STALE_IDLE_S after the row's staleness anchor (the idle observation 58 s ago), not the end
    old = T + timedelta(seconds=pj.STALE_IDLE_S - 58 + 1)
    assert snap(case("needs_you", False), old)[RUN].status != "waiting_input"
    assert snap(case("needs_you", False), old - timedelta(seconds=2))[RUN].status == "waiting_input"


def test_a_subagent_s_label_is_never_read():
    """(Defensive: the ingest files a label under the session, never a subagent's run; the real subagent case is the
    shared session id, test_work_after_the_label_ends_it_so_a_mid_turn_or_a_subagent_s_label_never_applies.)"""
    events = bw.sub_events(end_obs=False) + [label("needs_you", 360, run=SUB, parent=RUN), da.turn_ended(SUB, ago(350))]
    rows = snap(events)
    assert rows[SUB].turn_label is None and rows[SUB].status == "idle"


def test_a_needs_you_label_takes_an_unknown_status_too():
    events = [e for e in bw.idle_run() if e["type"] != "run.status"] + [da.status(RUN, ago(58), "unknown"),
                                                                         label("needs_you", LABEL_AT)]
    assert snap(events)[RUN].status == "waiting_input"
    assert snap(events[:-1])[RUN].status == "unknown"


def test_a_needs_you_row_carries_no_background_work_so_no_estimate():
    tracker = pj.StatusTracker().feed(case("needs_you", True))
    row = tracker.snapshot(T)[RUN]
    assert (row.background, row.bg_tests_since, row.bg_promoted_from) == (None, None, None)
    assert eta.run_eta(row, tracker) is None
    assert pj.StatusTracker().feed(case(None, True)).snapshot(T)[RUN].background == "tests"


def test_a_claim_that_is_not_live_is_never_read():
    events = bw.idle_run() + [label("needs_you", LABEL_AT, claim="dead")]
    assert snap(events)[RUN].status == "idle"


def test_the_newest_label_wins_and_the_louder_on_a_tie_order_free():
    two = bw.idle_run() + [label("continuing", 80), label("your_turn", LABEL_AT)]
    assert snap(two)[RUN].turn_label == "your_turn" and snap(list(reversed(two)))[RUN].turn_label == "your_turn"
    tie = bw.idle_run() + [label("continuing", LABEL_AT), dict(label("needs_you", LABEL_AT), event_id="x" * 26)]
    for events in (tie, list(reversed(tie))):
        tracker = pj.StatusTracker()
        for e in events:
            tracker._one(e, 1)
        assert tracker.snapshot(T)[RUN].turn_label == "needs_you"


def test_the_collector_s_tracker_and_the_page_s_agree_and_a_refold_rebuilds_it():
    for value, background in CASES:
        events = case(value, background)
        full = snap(events)[RUN]
        lean = pj.StatusTracker(turns=False).feed(events).snapshot(T, relevant_only=True)[RUN]
        assert (lean.status, lean.waiting_for, lean.turn_label) == (full.status, full.waiting_for, full.turn_label)
        tracker = pj.StatusTracker().feed(events)
        tracker.drop(RUN)
        tracker.feed([e for e in events if e["run_id"] == RUN])
        assert tracker.snapshot(T)[RUN] == full


# --- 5.2 FX2 (D9 S-M1): a quieting label needs the session's own label call ---------------------------------------------------
OTHER = da.run_id("claude-code", 0x7E57)  # another session on the same PC (the forger)


def forged_turn(value, *, own=False, other_call=False):
    """The review's shape: X (RUN) makes its last tool call (start 95, result 92), writes its final message, ends its turn
    at 60 (idle seen at 58). A label `value` for X's id lands at 75, between that call and the end, posted by another
    agent (the ingest token is readable by every agent). `own`: X's transcript does show its label call (record time
    76, result 74), i.e. the label was X's after all. `other_call`: the forger's own session shows a label call then."""
    use = "toolu_01FxLastCall0000000001"
    events = [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(900), "working"),
              da.prompted(RUN, ago(880)), da.tool_started(RUN, ago(95), "Bash", use), da.tool_ended(RUN, ago(92), use),
              da.usage(RUN, ago(85), 3), label(value, 75), da.turn_ended(RUN, ago(60)), da.status(RUN, ago(58), "idle")]
    if own:
        call = label_call(76)
        events += [call, da.tool_ended(RUN, ago(74), call["data"]["tool_use_id"])]
    if other_call:
        events += [da.started(OTHER, ago(1800), project=wn.ATLAS), label_call(76, OTHER)]
    return events


@pytest.mark.parametrize("value", ["done", "continuing"])
def test_a_quieting_label_with_no_own_label_call_is_ignored_so_the_turn_stays_listed(value):
    """S-M1: a forged "done" (or "continuing") for X, with no label call in X's own transcript, never hides X's finished
    turn: it stays in Your turn with its alert, whatever order the events arrive in, and another session's label call
    at that moment is not X's."""
    for events in (forged_turn(value), list(reversed(forged_turn(value))), forged_turn(value, other_call=True)):
        rows = snap(events)
        assert (rows[RUN].status, rows[RUN].turn_label) == ("idle", None), value
        assert RUN in {t.run_id for t in your_turn.your_turn(rows, T)} and not pj.done_row(rows[RUN])


@pytest.mark.parametrize("value", ["done", "continuing"])
def test_the_page_keeps_the_forged_turn_in_your_turn_with_its_alert(store_with, value):
    """S-M1 through the page's own answer (the store, the view, attention): Your turn and the finished alert stay."""
    store, _made = store_with(forged_turn(value, other_call=True))
    assert page_of(store) == (None, True, ("idle", None), ["finished"])
    real, _made = store_with(forged_turn("done", own=True))
    assert page_of(real)[1:] == (False, None, [])  # (its own call: done, the Finished fold, no alert)


def test_a_real_done_label_waits_for_the_transcript_read_then_applies():
    """Until the transcript poll shows the label call the label is deferred (listed as a plain finished turn); once it
    is read the label applies (order-free, and a refold rebuilds it)."""
    tracker = pj.StatusTracker().feed(forged_turn("done"))
    assert RUN in {t.run_id for t in your_turn.your_turn(tracker.snapshot(T), T)}  # (not read yet)
    call = label_call(76)
    tracker.feed([call, da.tool_ended(RUN, ago(74), call["data"]["tool_use_id"])])  # the transcript poll reads it
    rows = tracker.snapshot(T)
    assert rows[RUN].turn_label == "done" and pj.done_row(rows[RUN])
    assert your_turn.your_turn(rows, T) == []
    for events in (forged_turn("done", own=True), list(reversed(forged_turn("done", own=True)))):
        assert snap(events)[RUN] == rows[RUN]
    far = forged_turn("done") + [label_call(75 + pj.LABEL_CALL_BEFORE_S + 1)]  # an older label call of X's: not this one
    assert snap(far)[RUN].turn_label is None


def listed_at(events, now):
    return RUN in {t.run_id for t in your_turn.your_turn(snap(events, now), now)}


def test_a_quieting_label_holds_the_row_back_only_until_its_call_is_due():
    """FX2 self-review: a real "done" whose label call is not read yet never flashes a Your turn row (and its toast);
    a forged one holds the row back LABEL_CALL_WAIT_S after the turn end at most, then it is listed with its alert."""
    end = T - timedelta(seconds=60)  # (the turn end; the label came 15 s before it, its own call not read yet)
    soon = end + timedelta(seconds=pj.LABEL_CALL_WAIT_S - 1)
    due = end + timedelta(seconds=pj.LABEL_CALL_WAIT_S)
    turn = forged_turn("done")
    assert snap(turn, soon)[RUN].turn_label == pj.HELD_LABEL and not listed_at(turn, soon)
    assert not pj.done_row(snap(turn, soon)[RUN])  # (held, not done: it stays on the board as idle)
    assert listed_at(turn, due) and snap(turn, due)[RUN].turn_label is None
    assert pj.HELD_LABEL not in pj.TURN_LABELS and pj.HELD_LABEL not in schema.TURN_LABEL  # (never posted)


def hook_status(seconds, status, *, waiting_for=None, name="Stop", run=RUN):
    """A hook's run.status (a Stop's idle, a Notification's waiting) as the hook ingest stores it: a live claim."""
    ts = ago(seconds)
    data = {"status": status} if waiting_for is None else {"status": status, "waiting_for": waiting_for}
    event = schema.build_event("run.status", agent_kind="claude-code", native_key=f"{run}:hook:{name}:{ts}", ts=ts,
                               observed_ts=ts, run_id=run, data=data, source_kind=hook_ingest.SOURCE_KIND,
                               adapter_version=hook_ingest.ADAPTER_VERSION, attribution="path", auth=hook_ingest.AUTH)
    event["source"]["claim"] = "live"
    schema.validate_event(event)
    return event


@pytest.mark.parametrize("transcript_end", [True, False])
@pytest.mark.parametrize("between", [False, True])
def test_a_forger_cannot_keep_re_arming_the_hold(between, transcript_end):
    """FX2 review M1: the reviewer's loop. X's turn ended 60 s ago with no label of its own. Every 14 s a forger posts
    (a Notification's waiting, when `between`) a "done" for X's id and then a Stop (idle). The hold counts from X's
    FIRST end after its last activity, which the forger's Stops never move, so X is listed every time."""
    events = [e for e in forged_turn("done") if e["type"] != "turn.labeled"]
    if not transcript_end:  # (a session whose transcript end is not read: the first idle alone marks the end)
        events = [e for e in events if e["type"] != "turn.ended"]
    for k in range(6):
        now = T + timedelta(seconds=14 * k)
        s = -14 * k
        if between:
            events.append(hook_status(s + 11, "waiting_input", waiting_for="input needed", name="Notification"))
        events += [label("done", s + 10), hook_status(s + 9, "idle")]
        rows = snap(events, now)
        assert rows[RUN].turn_label is None and RUN in {t.run_id for t in your_turn.your_turn(rows, now)}, k
    # more forged Stops than the observation window holds, packed into the last 15 s: the first end is still X's own
    flood = events + [label("done", -214)] + [hook_status(-(215 + 0.1 * i), "idle", name=f"Stop{i}")
                                              for i in range(2 * pj.MAX_OBSERVATIONS)]
    rows = snap(flood, T + timedelta(seconds=230))
    assert rows[RUN].turn_label is None  # (not held: the hold ended 15 s after X's first idle)
    if transcript_end:  # (with no transcript end, listing is today's hooks-only rule, unchanged here)
        assert RUN in {t.run_id for t in your_turn.your_turn(rows, T + timedelta(seconds=230))}


def test_the_hold_counts_from_the_first_end_not_a_later_idle_or_transcript_end():
    """The transcript's turn end read later (with no label call: a forged label) never restarts the hold either: the
    first end is the Stop hook's idle, whichever arrives first."""
    first = T - timedelta(seconds=60)  # (the registry's idle at 58 and the transcript end at 60: the first is 60)
    rows = snap(forged_turn("done"), first + timedelta(seconds=pj.LABEL_CALL_WAIT_S - 0.5))
    assert rows[RUN].turn_label == pj.HELD_LABEL
    late_idle = forged_turn("done") + [hook_status(30, "idle")]  # (a second idle 30 s later)
    assert snap(late_idle, first + timedelta(seconds=pj.LABEL_CALL_WAIT_S + 1))[RUN].turn_label is None


@pytest.mark.parametrize("real", ["your_turn", "needs_you"])
@pytest.mark.parametrize("forged_at", [74, 70, 61])
def test_a_forged_done_beside_the_session_s_own_label_never_silences_it(real, forged_at):
    """The review's shape against a session that labels its own turns (every main session here): X runs its label call
    (76), posts its real label (75), and a forged "done" for X's id lands before X's turn end (60). One label per call:
    the louder one applies, so X stays listed (your_turn) or keeps its alert (needs_you), in any order, however many
    forged copies come (they never push out X's own label)."""
    flood = [label("done", forged_at + 0.5 * i) for i in range(2 * pj.MAX_PER_LABEL)]  # (all before the turn end)
    for extra in ([label("done", forged_at)], flood):
        events = forged_turn(real, own=True) + extra
        for order in (events, list(reversed(events))):
            row = snap(order)[RUN]
            assert row.turn_label == real and not pj.done_row(row), (real, forged_at)
            if real == "needs_you":
                assert row.status == "waiting_input"
            else:
                assert RUN in {t.run_id for t in your_turn.your_turn(snap(order), T)}


def test_one_label_per_call_still_lets_a_real_quieting_label_apply():
    """The session's own "done" (or "continuing") with nothing else posted in its call's window applies; an older turn's
    label inside the window (before this turn's prompt) is not this call's."""
    assert snap(forged_turn("done", own=True))[RUN].turn_label == "done"
    assert snap(forged_turn("continuing", own=True))[RUN].turn_label == "continuing"
    retried = forged_turn("done", own=True) + [label("done", 74.5)]  # (the tool's own retry: the same label again)
    assert snap(retried)[RUN].turn_label == "done"
    # the previous turn's "your_turn" posted 1.5 s before this turn's prompt (a skewed clock), and this turn's label
    # call right after the prompt: the old label is inside the call's window (LABEL_HOOK_LAG_S) but before this turn
    # began, so it is not this call's label: this turn's own "done" applies
    call = label_call(76)
    short = [da.started(RUN, ago(3600), project=wn.ATLAS), da.status(RUN, ago(900), "working"),
             label("your_turn", 77.5), da.prompted(RUN, ago(76.5)), da.usage(RUN, ago(76.2), 2), call,
             da.tool_ended(RUN, ago(74), call["data"]["tool_use_id"]), label("done", 75), da.turn_ended(RUN, ago(60)),
             da.status(RUN, ago(58), "idle")]
    for order in (short, list(reversed(short))):
        assert snap(order)[RUN].turn_label == "done"


def test_the_louder_labels_keep_the_hooks_only_rule():
    """needs_you and your_turn can only add a row or an alert, so they still apply without a call seen (TL)."""
    assert pj.LABEL_NEEDS_OWN_CALL == {"done", "continuing"}
    assert snap(forged_turn("needs_you"))[RUN].status == "waiting_input"
    assert snap(forged_turn("your_turn"))[RUN].turn_label == "your_turn"


# --- one test per caller: the page and the editor panel's row ----------------------------------------------------------------
@pytest.fixture
def store_with(tmp_path):
    opened = []

    def make(events):
        s = Store(tmp_path / f"events{len(opened)}.sqlite3", bw.salt())
        opened.append(s)
        made = collector.Collector(s, {}, settings=wn.settings())
        made._store_batch(hook_ingest._Batch(events))
        return s, made

    yield make
    for s in opened:
        s.close()


def page_of(store, now=T):
    """(the attention item's reason, listed in Your turn, the board's (pill, background)) of RUN on the page."""
    view = api.AgentsView(store.path, clock=lambda: now, local_tz=timezone.utc, load_agents_settings=wn.settings,
                          catch_up_runner=api.run_inline, shadow_runner=api.run_inline)
    att = api.attention(view, "full", now)
    reason = next((i["reason"] for i in att["items"] if i["run_id"] == RUN), None)
    listed = any(t["run_id"] == RUN for t in att["your_turn"])
    alert = [a["kind"] for a in att["alerts"] if a["run_id"] == RUN]
    return reason, listed, bw.page_backgrounds(api.live(view, "full", now)).get(RUN), alert


def route_row(made, now=T):
    """RUN's row as tools/agents_status.py --list --json gives it (the route's row, cleaned by the tool)."""
    parts = sr.collector_counts(made, made.tracker.snapshot(now, relevant_only=True), now)
    rows = dict(sr.ranked_rows(parts, []))
    row = rows[RUN]
    cleaned = tool.clean_agent(row, row["ref"])
    assert cleaned is not None
    return cleaned["status"], cleaned["reason"], cleaned["background"]


PAGE = {
    ("needs_you", False): ("waiting_input", False, ("waiting", None), ["input"]),
    ("needs_you", True): ("waiting_input", False, ("waiting", "tests"), ["input"]),  # (5.2 FE: its test run shows)
    ("your_turn", False): (None, True, ("idle", None), ["finished"]),
    ("your_turn", True): (None, True, ("idle", "tests"), ["finished"]),
    ("continuing", False): (None, True, ("idle", None), ["finished"]),
    ("continuing", True): (None, False, ("idle", "tests"), []),
    (None, False): (None, True, ("idle", None), ["finished"]),
    (None, True): (None, False, ("idle", "tests"), []),
}
ROUTE = {
    ("needs_you", False): ("needs_you", "input", None), ("needs_you", True): ("needs_you", "input", "tests"),
    ("your_turn", False): ("your_turn", None, None), ("your_turn", True): ("your_turn", None, "tests"),  # (5.2 FE)
    ("continuing", False): ("your_turn", None, None), ("continuing", True): ("idle", None, "tests"),
    (None, False): ("your_turn", None, None), (None, True): ("idle", None, "tests"),
}


@pytest.mark.parametrize("value, background", CASES)
def test_the_page_serves_each_case(store_with, value, background):
    store, _made = store_with(case(value, background))
    assert page_of(store) == PAGE[(value, background)]
    store_old, _made = store_with(case(value, background, old=True))
    assert page_of(store_old) == PAGE[(None, background)]


@pytest.mark.parametrize("value, background", CASES)
def test_the_editor_panel_row_serves_each_case(store_with, value, background):
    _store, made = store_with(case(value, background))
    assert route_row(made) == ROUTE[(value, background)]
    made.rebuild()  # the collector's restart path
    assert route_row(made) == ROUTE[(value, background)]
    _store, old = store_with(case(value, background, old=True))
    assert route_row(old) == ROUTE[(None, background)]


# --- the source: tools/turn_label.py through the hooks' ingest route ---------------------------------------------------------
@pytest.fixture
def h(tmp_path):
    harness = a5.Harness(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def label_events(h):
    return [e for e in h.events() if e["type"] == "turn.labeled"]


@pytest.mark.parametrize("word, stored", [("needs-you", "needs_you"), ("your-turn", "your_turn"),
                                          ("continuing", "continuing")])
def test_the_command_records_the_fixed_label_for_the_calling_session(h, word, stored):
    env = {"CLAUDE_CODE_SESSION_ID": a5.SESSION.upper(), "MC_INGEST_TOKEN_FILE": str(h.secret_dir / "ingest-token")}
    out = io.StringIO()
    with redirect_stdout(out):
        code = turn_label.main([word, "--port", str(h.port)], env)
    assert (code, out.getvalue()) == (0, "label sent\n")
    h.pump()
    found = label_events(h)
    assert [(e["run_id"], e["data"], e["source"]["claim"]) for e in found] == [(a5.RUN, {"label": stored}, "live")]
    assert found[0]["source"]["kind"] == hook_ingest.SOURCE_KIND and found[0]["link"] is None
    assert a5.INGEST_KEY.hex() not in out.getvalue()


def test_the_command_refuses_anything_else_and_prints_no_secret(h, tmp_path):
    token = str(h.secret_dir / "ingest-token")
    good = {"CLAUDE_CODE_SESSION_ID": a5.SESSION, "MC_INGEST_TOKEN_FILE": token}
    cases = [(["needs_you"], good), (["please look at the tests"], good), ([], good),
             (["needs-you"], {"MC_INGEST_TOKEN_FILE": token}),  # no session id
             (["needs-you"], {**good, "CLAUDE_CODE_SESSION_ID": "local_" + a5.SESSION}),  # not the CLI's id
             (["needs-you"], {"CLAUDE_CODE_SESSION_ID": a5.SESSION, "MC_INGEST_TOKEN_FILE": str(tmp_path / "x")}),
             (["needs-you", "--port", "80"], good)]
    for argv, env in cases:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            try:
                code = turn_label.main(argv, env)
            except SystemExit as stop:  # argparse prints usage to stderr
                code = stop.code
        assert code == turn_label.EXIT_ARGS, argv
        assert a5.INGEST_KEY.hex() not in out.getvalue()
    h.pump()
    assert label_events(h) == []


def test_the_command_says_when_the_collector_is_down_or_unverified(tmp_path):
    (tmp_path / "ingest-token").write_text(a5.INGEST_KEY.hex() + "\n", encoding="ascii")
    env = {"CLAUDE_CODE_SESSION_ID": a5.SESSION, "MC_INGEST_TOKEN_FILE": str(tmp_path / "ingest-token")}
    for state, status, want in (("down", None, "not recorded: the collector is not reachable"),
                                ("unverified", 200, "not recorded: the answer could not be verified"),
                                ("ok", 429, "not recorded: refused (HTTP 429)")):
        out = io.StringIO()
        with redirect_stdout(out):
            code = turn_label.main(["continuing"], env, send=lambda *_a, s=state, c=status: (s, c), sleep=lambda _s: None)
        assert (code, out.getvalue().strip()) == (turn_label.EXIT_UNVERIFIED, want)


def token_env(tmp_path):
    (tmp_path / "ingest-token").write_text(a5.INGEST_KEY.hex() + "\n", encoding="ascii")
    return {"CLAUDE_CODE_SESSION_ID": a5.SESSION, "MC_INGEST_TOKEN_FILE": str(tmp_path / "ingest-token")}


class ScriptedSend:
    """A send that answers from a script, one result per try, and records the waits between tries."""

    def __init__(self, *results):
        self.results, self.tries, self.waits = list(results), 0, []

    def __call__(self, key, port, raw):
        self.tries += 1
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]

    def sleep(self, seconds):
        self.waits.append(seconds)


@pytest.mark.parametrize("script, tries, waits, want", [
    ((("down", None), ("ok", 200)), 2, [0.5], "label sent"),  # a busy moment: back on the second try
    ((("down", None), ("down", None), ("ok", 200)), 3, [0.5, 1.0], "label sent"),
    ((("ok", 503), ("ok", 200)), 2, [0.5], "label sent"),  # the collector's own verified "busy"
    ((("down", None),), 3, [0.5, 1.0], "not recorded: the collector is not reachable"),  # three tries, then the words
    ((("ok", 503),), 3, [0.5, 1.0], "not recorded: refused (HTTP 503)"),
    ((("down", None), ("ok", 429)), 2, [0.5], "not recorded: refused (HTTP 429)"),  # the last answer counts
    ((("ok", 200),), 1, [], "label sent"),  # no wait at all when the first try lands
    ((("unverified", 200),), 1, [], "not recorded: the answer could not be verified"),  # never retried
    ((("ok", 429),), 1, [], "not recorded: refused (HTTP 429)"),  # the per-minute cap: waiting 1.5 s fixes nothing
    ((("ok", 401),), 1, [], "not recorded: refused (HTTP 401)"),
    ((("slow", None),), 1, [], "not recorded: the collector did not answer in time"),  # SF3 review: one timeout only
    ((("down", None), ("slow", None)), 2, [0.5], "not recorded: the collector did not answer in time"),
    ((("ok", 500),), 1, [], "not recorded: refused (HTTP 500)"),
])
def test_the_command_retries_a_busy_moment_twice_before_not_recorded(tmp_path, script, tries, waits, want):
    send = ScriptedSend(*script)
    out = io.StringIO()
    with redirect_stdout(out):
        code = turn_label.main(["your-turn"], token_env(tmp_path), send=send, sleep=send.sleep)
    assert (send.tries, send.waits, out.getvalue()) == (tries, waits, want + "\n")
    assert code == (turn_label.EXIT_OK if want == "label sent" else turn_label.EXIT_UNVERIFIED)


def test_a_collector_that_never_answers_is_slow_not_down(monkeypatch):
    """post() against a socket that accepts and never answers: "slow" (one timeout, not retried), never "down"."""
    import socket
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    monkeypatch.setattr(turn_label, "TIMEOUT_S", 0.3)
    try:
        raw = turn_label.body_of("continuing", a5.SESSION)
        assert turn_label.post(a5.INGEST_KEY, listener.getsockname()[1], raw) == ("slow", None)
    finally:
        listener.close()
    assert not turn_label.retryable("slow", None)


def test_each_try_sends_the_same_signed_label_afresh():
    """The label is idempotent, so a repeat is the same body; each try is signed anew (a fresh nonce: a replay is 401)."""
    bodies, headers = [], []

    def send(key, port, raw):
        bodies.append(raw)
        headers.append(turn_label.hook_forward.sign(key, "POST", turn_label.ROUTE, raw))
        return ("down", None) if len(bodies) < 3 else ("ok", 200)

    raw = turn_label.body_of("needs-you", a5.SESSION)
    assert turn_label.send_with_retry(send, a5.INGEST_KEY, 8766, raw, sleep=lambda _s: None) == ("ok", 200)
    assert bodies == [raw] * 3 and len(set(headers)) == 3


def test_a_fake_collector_that_refuses_once_then_answers_records_the_label(tmp_path):
    """The real post() against a fake collector: the first connection is dropped without an answer (a busy moment reads
    as "down"), the second gets a 200 carrying the collector's proof. The command waits 0.5 s and says "label sent"."""
    seen = []

    class Fake(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(body)
            if len(seen) == 1:
                self.close_connection = True  # drop it: no status line at all
                return
            answer = b'{"ok":true}'
            proof = tool._proof(a5.INGEST_KEY, self.headers["X-MC-Auth"], 200, answer)  # noqa: SLF001
            self.send_response(200)
            self.send_header(tool.RESPONSE_HEADER, proof)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    waits = []
    try:
        out = io.StringIO()
        with redirect_stdout(out):
            code = turn_label.main(["done", "--port", str(server.server_address[1])], token_env(tmp_path),
                                   sleep=waits.append)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert (code, out.getvalue(), waits) == (turn_label.EXIT_OK, "label sent\n", [0.5])
    assert seen == [turn_label.body_of("done", a5.SESSION)] * 2
    assert a5.INGEST_KEY.hex() not in out.getvalue()


def test_an_answer_without_a_valid_proof_is_unverified():
    """Something else on the collector's port answers 200 without the collector's proof: never "sent"."""

    class Fake(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header(tool.RESPONSE_HEADER, "0" * 64)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        raw = turn_label.body_of("continuing", a5.SESSION)
        assert turn_label.post(a5.INGEST_KEY, server.server_address[1], raw) == ("unverified", 200)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_the_body_carries_the_session_and_the_label_only():
    body = json.loads(turn_label.body_of("your-turn", a5.SESSION))
    assert body == {"hook_event_name": hook_ingest.LABEL_EVENT, "session_id": a5.SESSION, "label": "your_turn"}
    assert turn_label.ROUTE == hook_ingest.ROUTE and turn_label.EVENT == hook_ingest.LABEL_EVENT
    assert set(turn_label.LABELS.values()) == schema.TURN_LABEL == set(pj.TURN_LABELS)


@pytest.mark.parametrize("value", ["needs you", "NEEDS_YOU", "DONE", "finished", "", 1, None, ["needs_you"], {"x": 1},
                                   "needs_you " + a5.CANARY_WORD])
def test_the_route_refuses_any_value_outside_the_enum_and_stores_no_text(h, value):
    status, _answer = h.hook({"hook_event_name": "TurnLabel", "session_id": a5.SESSION, "label": value,
                              "note": a5.CANARIES["prompt"], "agent_id": "a1b2c3d4e5f60718"})
    assert status == 200  # (the route answers ok to any signed post; the writer refuses it)
    h.pump()
    assert label_events(h) == [] and h.collector.ingest.rejected["invalid"] == 1
    assert h.collector.ingest.dropped_fields == 3  # the note, the agent id and the bad label: never kept, even in memory
    assert a5.CANARY_WORD not in a5.raw_store_text(h.tmp)


def test_the_route_stores_one_label_and_drops_every_other_key(h):
    status, _answer = h.hook({"hook_event_name": "TurnLabel", "session_id": a5.SESSION, "label": "needs_you",
                              **a5.CANARIES, "agent_id": "a1b2c3d4e5f60718"})
    assert status == 200
    h.pump()
    found = label_events(h)
    assert [(e["run_id"], e["data"]) for e in found] == [(a5.RUN, {"label": "needs_you"})]  # the session's, not a sub's
    assert a5.CANARY_WORD not in a5.raw_store_text(h.tmp)
    assert h.collector.ingest.dropped_fields >= len(a5.CANARIES) + 1 and h.collector.ingest.accepted["TurnLabel"] == 1


def test_a_label_for_a_session_that_is_not_live_is_a_claim_never_read(h):
    h.hook({"hook_event_name": "TurnLabel", "session_id": a5.SESSION_UNKNOWN, "label": "needs_you"})
    h.pump()
    found = label_events(h)
    assert [e["source"]["claim"] for e in found] == ["unknown"]
    assert pj.StatusTracker().feed(found).snapshot(T).get(a5.RUN_UNKNOWN) is None


def test_the_route_caps_labels_per_session(h):
    for _ in range(hook_ingest.SESSION_CAPS["label"] + 5):
        h.hook({"hook_event_name": "TurnLabel", "session_id": a5.SESSION, "label": "continuing"})
    h.pump()  # (labels within one millisecond share a key: the store keeps one of them)
    assert h.collector.ingest.rejected["session_cap"] == 5 and 1 <= len(label_events(h)) <= hook_ingest.SESSION_CAPS[
        "label"]


def test_the_schema_takes_only_the_fixed_label():
    assert schema.tags_table()["turn.labeled"] == {"label": "M"}
    for bad in ({"label": "free text"}, {}, {"label": "needs_you", "text": "x"}):
        with pytest.raises(schema.SchemaError):
            schema.build_event("turn.labeled", agent_kind="claude-code", native_key="k", ts=ago(1), observed_ts=ago(1),
                               run_id=RUN, data=bad, source_kind=hook_ingest.SOURCE_KIND,
                               adapter_version=hook_ingest.ADAPTER_VERSION, attribution="path", auth=hook_ingest.AUTH)


# --- ETA: scope from fixtures of each kind -------------------------------------------------------------------------------------
PY = '"C:/Users/someone/My Projects/proj/.venv/Scripts/python.exe"'
SUITES = [f"MC_TEST_RECORD=0 {PY} -m pytest -n 6 -q -W ignore::DeprecationWarning",
          f"MC_TEST_RECORD=0 {PY} -m pytest -n 6 -q --deselect=tests/test_stream.py::test_x",
          f"{PY} -m pytest -n 6 -q -Wignore::DeprecationWarning", "pytest -n 6 --pythonwarnings ignore::UserWarning",
          f"$env:MC_TEST_RECORD='0'; & {PY} -m pytest -n 6 -q", "pnpm verify"]
FOCUSED = [f"MC_TEST_RECORD=0 {PY} -m pytest tests/test_eta.py -q -W ignore::DeprecationWarning",
           "pytest tests/test_eta.py::test_x", "pytest -k eta", "pnpm exec playwright test e2e/agents-eta.spec.ts"]


LABEL_COMMANDS = ["python tools/turn_label.py your-turn", f"{PY} tools/turn_label.py needs-you",
                  f"MC_TEST_RECORD=0 {PY} -X utf8 tools\\turn_label.py continuing",
                  f"& {PY} 'tools\\turn_label.py' your-turn", "cd x && py -3 tools/turn_label.py your-turn",
                  "./tools/turn_label.py continuing"]
NOT_LABEL = ["cat tools/turn_label.py", "git diff tools/turn_label.py", "python -m pytest tests/test_turn_label.py",
             "python -c 'import tools.turn_label'", "python -c tools/turn_label.py",
             "python tools/old_turn_label.py x", "python tools/other.py turn_label.py", "echo turn_label.py", None, 3]


@pytest.mark.parametrize("command", LABEL_COMMANDS)
def test_the_adapter_knows_the_label_command(command):
    assert ct.is_label_command(command)


@pytest.mark.parametrize("command", NOT_LABEL)
def test_the_adapter_never_takes_another_command_for_the_label_command(command):
    assert not ct.is_label_command(command)


def test_the_adapter_marks_the_label_call_with_a_fixed_bool_only(tmp_path):
    bw.write_main(tmp_path, [
        bw.call(2, 2, "toolu_01TlLabelAaaaaaaaaaaaaaaaa", command=LABEL_COMMANDS[1] + " # " + a5.CANARY_WORD,
                background=None),
        bw.call(3, 3, "toolu_01TlOtherBbbbbbbbbbbbbbbbb", command="ls tools", background=None)])
    starts = [e for e in bw.events_of(tmp_path) if e["type"] == "tool.started"]
    assert [e["data"] for e in starts] == [
        {"tool_use_id": "toolu_01TlLabelAaaaaaaaaaaaaaaaa", "tool": "Bash", "label_call": True},
        {"tool_use_id": "toolu_01TlOtherBbbbbbbbbbbbbbbbb", "tool": "Bash"}]
    assert all(a5.CANARY_WORD not in json.dumps(e) for e in starts)
    assert schema.tags_table()["tool.started"]["label_call"] == "M" and ct.ADAPTER_VERSION == "1.17.0"


@pytest.mark.parametrize("command", SUITES)
def test_a_full_run_s_options_never_make_it_focused(command):
    """The 2026-11-27 bug, part 1: a warning filter (`-W ignore::X`) or an option's own value with a node id
    (`--deselect=a::b`) holds "::", which read as a node id."""
    assert ct.classify_command(command) == "tests" and ct.classify_scope(command) == "suite"


@pytest.mark.parametrize("command", FOCUSED)
def test_a_focused_run_stays_focused(command):
    assert ct.classify_scope(command) == "focused"


def test_the_adapter_sets_each_kind_s_scope_from_a_transcript(tmp_path):
    bw.write_main(tmp_path, [
        bw.call(2, 2, "toolu_01TlSuiteAaaaaaaaaaaaaaaaa", command=SUITES[0]),
        bw.launched(3, 3, "toolu_01TlSuiteAaaaaaaaaaaaaaaaa", "bTLtaskA"),
        bw.call(4, 4, "toolu_01TlFocusBbbbbbbbbbbbbbbbb", command=FOCUSED[0]),
        bw.launched(5, 5, "toolu_01TlFocusBbbbbbbbbbbbbbbbb", "bTLtaskB")])
    starts = [e["data"]["scope"] for e in bw.bg_events(bw.events_of(tmp_path), "bg.started")]
    assert starts == ["suite", "focused"]


ATLAS = wn.ATLAS


def past(n, durations, scope="suite", first=20 * 3600):
    """A finished session in ATLAS whose test runs took `durations`, each with `scope` (None: an older adapter's)."""
    run = da.run_id("claude-code", n)
    events = [da.started(run, ago(first + 600), project=ATLAS)]
    for i, seconds in enumerate(durations):
        start, key = first - i * 1000, f"h:{n:08x}{i:08x}"
        data = {} if scope is None else {"scope": scope}
        events += [da._event("bg.started", kind="claude-code", key=key, ts=ago(start), run=run,
                             data={"item": key, "label": "tests", **data}, source="claude.transcript"),
                   da._event("bg.ended", kind="claude-code", key=key, ts=ago(start - seconds), run=run,
                             data={"item": key, "label": "tests"}, source="claude.transcript")]
    return events


def open_suite(scope="suite", elapsed=300):
    data = {} if scope is None else {"scope": scope}
    return [da.started(RUN, ago(3600), project=ATLAS)] + bw.idle_run()[1:] + [
        da._event("bg.started", kind="claude-code", key=TESTS_ITEM, ts=ago(elapsed), run=RUN,
                  data={"item": TESTS_ITEM, "label": "tests", **data}, source="claude.transcript")]


def eta_of(events):
    t = pj.StatusTracker().feed(events)
    return eta.run_eta(t.snapshot(T)[RUN], t)


def test_old_scope_less_runs_are_no_history_so_a_full_run_never_rests_on_focused_runs():
    """The 2026-11-27 bug, part 2: runs from before the adapter said a scope (quick focused runs, mostly) were counted
    as full suites."""
    mixed = past(5000, [40, 50, 60, 70], scope=None) + past(5001, [1800, 1900, 2000], first=10 * 3600)
    found = eta_of(open_suite() + mixed)
    assert found["usual_s"] == 1900 and found["runs"] == 3 and found["scope"] == "suite"
    assert eta_of(open_suite() + past(5000, [40, 50, 60, 70], scope=None)) is None
    assert eta_of(open_suite(scope=None) + mixed) is None  # an open item without a scope: no guess


def test_the_estimate_serves_its_scope_and_the_runs_it_rests_on():
    found = eta_of(open_suite("focused") + past(5002, [40, 50, 60], scope="focused") + past(5003, [1800, 1900, 2000]))
    assert list(found) == list(eta.ETA_KEYS) and found["scope"] == "focused" and found["usual_s"] == 50
    first = 20 * 3600  # (each run starts 1000 s after the last: the oldest end first)
    assert found["recent"] == [[ago(first - 40), 40], [ago(first - 1050), 50], [ago(first - 2060), 60]]
    nine = past(5004, [600 + i for i in range(9)], first=30 * 3600)
    assert len(eta_of(open_suite() + nine)["recent"]) == eta.LAST_RUNS == eta_of(open_suite() + nine)["runs"]


def test_two_open_runs_started_together_read_the_full_suite_s_history():
    """On a tie of a full run and a focused one opened at the same moment, the longer kind's history is used."""
    twin = da._event("bg.started", kind="claude-code", key="h:7777777777777777", ts=ago(300), run=RUN,
                     data={"item": "h:7777777777777777", "label": "tests", "scope": "suite"}, source="claude.transcript")
    history = past(5005, [40, 50, 60], scope="focused") + past(5006, [1800, 1900, 2000])
    for events in (open_suite("focused") + [twin] + history, [twin] + open_suite("focused") + history):
        found = eta_of(events)
        assert (found["scope"], found["usual_s"]) == ("suite", 1900)


def test_the_route_and_the_tool_keep_a_good_estimate_and_drop_a_planted_one():
    good = {"started": ago(60), "usual_s": 600, "range_s": None, "runs": 3, "scope": "suite",
            "recent": [[ago(5000), 590], [ago(4000), 600], [ago(3000), 610]], "progress": None}  # (5.2 TP: + progress)

    def cand(found):
        return sr.Candidate(run_id="r", label="x", kind="claude", status="idle", reason=None, seconds=1.0,
                            parent_id=None, background="tests", eta=found)

    assert sr.served_eta(cand(good)) == good and tool.clean_eta(good) == good
    for bad in ({**good, "scope": "tests/test_x.py"}, {**good, "scope": None}, {**good, "recent": None},
                {**good, "recent": good["recent"][:2]}, {**good, "recent": [[ago(1), 1.5]] * 3},
                {**good, "recent": [["C:\\x", 1]] * 3}, {**good, "recent": [[ago(1)]] * 3}):
        assert sr.served_eta(cand(bad)) is None, bad
        assert tool.clean_eta(bad) is None, bad
    # 5.2 LH: the tool checks the keys as a set (the channel sends them sorted); the route's in-process check keeps
    # its order rule (eta.run_eta builds the estimate in order)
    reordered = {k: good[k] for k in ("started", "usual_s", "range_s", "runs", "recent", "scope")}
    assert sr.served_eta(cand(reordered)) is None and tool.clean_eta(reordered) == good
    older = {k: good[k] for k in ("started", "usual_s", "range_s", "runs")}  # a collector from before TL
    assert tool.clean_eta(older) == {**older, "scope": None, "recent": None, "progress": None}
    assert sr.served_eta(cand(older)) is None  # (the route always serves the new shape)
    assert tool.ETA_KEYS == eta.ETA_KEYS and set(tool.ETA_SCOPES) == set(eta.SCOPES) == schema.BG_SCOPE


# --- ETA: the ring's fraction and the short words (the tool's copy of the page's rule) ------------------------------------------
START = datetime(2026, 11, 27, 11, 0, tzinfo=timezone.utc)


def at(usual, spread, elapsed):
    e = {"started": to_ts(START), "usual_s": usual, "range_s": spread, "runs": 8}
    now = START.timestamp() + elapsed
    return tool.eta_progress(e, now), tool.eta_words(e, now)


def test_the_ring_s_fraction_and_the_words_at_start_middle_the_edge_and_over():
    assert at(2400, None, 0) == ((0.0, False), "~40 min left")
    assert at(2400, None, 1200) == ((0.5, False), "~20 min left")
    assert at(2400, None, 2399) == ((2399 / 2400, False), "~1 min left")  # never "0 min"
    assert at(2400, None, 2400) == ((1.0, True), "over by 1 min")  # the edge: over from the moment it equals
    assert at(2400, None, 2400 + 8 * 60) == ((1.0, True), "over by 8 min")
    assert at(2400, None, -60) == ((0.0, False), "~40 min left")  # a start in the future counts as now
    assert at(1500, [600, 1500], 0) == ((0.0, False), "~10-25 min left")  # with a range: toward its high end
    assert at(1500, [600, 1500], 750) == ((0.5, False), "up to 13 min left")
    assert at(1500, [600, 1500], 1500) == ((1.0, True), "over by 1 min")
    assert at(1500, [600, 1500], 1500 + 180) == ((1.0, True), "over by 3 min")
    assert at(1500, [1480, 1500], 0) == ((0.0, False), "~25 min left")
    assert at(1200, [600, 1500], 1350) == ((0.9, False), "up to 3 min left")  # past the usual time, not the high end
    assert tool.eta_words(None, 0) is None and tool.eta_progress({"started": "bad"}, 0) is None


def test_the_table_says_the_short_words():
    now = START.timestamp() + 1680
    row = {"label": "Atlas", "kind": "claude", "status": "idle", "minutes": 3, "reason": None, "ref": 0, "parent": None,
           "background": "tests", "eta": {"started": to_ts(START), "usual_s": 2400, "range_s": None, "runs": 8,
                                           "scope": "suite", "recent": None}, "work_ended_at": None, "work_label": None, "family": None}
    assert "idle (tests running, ~12 min left)" in tool.agents_table([row], mark=">", now=now)[1]


# --- the stale item: step BW's completion grace already closes it ------------------------------------------------------------
def test_a_finished_subagent_s_test_item_closes_after_its_grace_not_hours_later():
    """2026-11-27: a finished builder subagent showed "Idle · tests running" 1 h 38 min after its last activity. With
    BW's grace (a completion closes its still-open test item 60 min later unless it resumed), it does not."""
    from test_bg_subagent_wait import agent_end
    events = bw.sub_events() + [agent_end(270)]  # the parent's completion notice for the subagent
    late = T + timedelta(minutes=98) - timedelta(seconds=270)  # 1 h 38 min after the completion
    tracker = pj.StatusTracker().feed(events + [da.usage(RUN, to_ts(late - timedelta(seconds=30)), 77)])
    rows = tracker.snapshot(late)
    assert rows[SUB].background is None and pj.background_of(rows[SUB]) is None
    assert RUN not in your_turn.background_families(rows)
    held = pj.StatusTracker().feed(events).snapshot(T + timedelta(minutes=30))
    assert held[SUB].background == "tests"  # within the grace it still holds its parent
