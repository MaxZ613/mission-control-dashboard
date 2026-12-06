"""5.2 stuck row (docs/briefs/s5-2-stuck-subagent-report.md): a session that had ended and was opened again in the Claude
app, with nothing run since, stays the end it was instead of sitting on Running now as Idle for hours.

The replay below has the shape of the reported run (a side session, 2026-12-04), with field names, sources, reasons, claims
and timings as the collector stored them, and made-up ids: the hook's SessionEnd and the registry's two ends; four days
later a SessionStart hook idle (reason resume, stored unverified: claim "dead"), the registry's idle with a new pid and its
"reopened" idle; 4 h 28 min of nothing; then a prompt, working, idle.
"""

import itertools
from datetime import datetime, timedelta, timezone

import pytest

from core.agents import projections as pj
from core.agents import your_turn as yt
from core.agents.schema import build_event, make_run_id

KIND = "claude-code"
SIDE = make_run_id(KIND, "side-session")
T0 = datetime(2026, 11, 30, 21, 40, tzinfo=timezone.utc)
KEYS = itertools.count(1)  # a fresh native key per event built


def ts(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def now(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def event(etype, minutes, data, source, *, run=SIDE, key=None, claim=None):
    built = build_event(etype, agent_kind=KIND, native_key=key or f"{run}:{etype}:{next(KEYS)}", ts=ts(minutes),
                        observed_ts=ts(minutes), run_id=run, root_run_id=run, data=data, source_kind=source,
                        adapter_version="1.0.0")
    if claim is not None:
        built["source"]["claim"] = claim
    return built


def status(minutes, value, source="claude.registry", **data):
    return event("run.status", minutes, {"status": value, **data}, source)


def hook_idle(minutes, reason, claim=None):
    return event("run.status", minutes, {"status": "idle", "reason": reason}, "claude.hook", claim=claim)


def ended(minutes, source, exit_reason):
    return event("run.ended", minutes, {"outcome": "unknown", "exit_reason": exit_reason}, source)


def prompt(minutes):
    return event("turn.prompted", minutes, {}, "claude.hook")


def usage(minutes):
    return event("usage", minutes, {"model": "claude-opus-5-5", "input": 1, "output": 1, "cache_read": 0,
                                    "cache_write": 0, "cost_basis": "unknown", "billing": "subscription"},
                 "claude.transcript")


def turn_end(minutes):
    return event("turn.ended", minutes, {"stop_reason": "end_turn"}, "claude.transcript")


def tool(minutes, source="claude.transcript"):
    return event("tool.started", minutes, {"tool_use_id": f"toolu_{int(minutes)}", "tool": "Bash"}, source)


# the reported run: its last turn and its close (2026-11-30), the reopen (2026-12-04, 15:42:58Z), and the later turn
REOPEN = 4 * 24 * 60 + 2 * 60 + 3  # minutes after T0: 2026-12-04T15:43Z
SEEN = REOPEN + 4 * 60 + 28  # the user's screenshot: Idle, 4 h 28 min
BEFORE = [
    hook_idle(8.88, "resume"),  # the session opened in the app on 11-30 (verified that time)
    status(8.87, "idle", pid=36820),
    usage(9.5), turn_end(9.6),  # one short turn
    ended(10.75, "claude.hook", "other"),  # SessionEnd
    status(10.77, "ended", reason="entry_removed", pid=36820),
    ended(10.77, "claude.registry", "entry_removed"),
]
REOPENED = [
    status(REOPEN - 0.004, "idle", pid=33544),  # a new process (the registry's first sight of it)
    hook_idle(REOPEN, "resume", claim="dead"),  # SessionStart: unverified, so it never shapes status
    status(REOPEN + 0.39, "idle", reason="reopened", pid=33544),
]
LATER = [prompt(SEEN + 0.5), status(SEEN + 0.49, "working", pid=33544), usage(SEEN + 0.6), turn_end(SEEN + 0.75),
         status(SEEN + 0.78, "idle", pid=33544)]


def snapshot(events, at):
    return pj.StatusTracker().feed(events).snapshot(at)


def test_the_reported_side_session_stays_ended_while_it_sits_reopened_and_untouched():
    rows = snapshot(BEFORE + REOPENED, now(SEEN))
    row = rows[SIDE]
    assert (row.status, row.since, row.source) == ("ended", ts(10.75), "observed")  # the SessionEnd's time
    assert row.transitions[-1] == (ts(10.75), "ended", None)  # the reopen's idle stretch is left out
    assert not row.stale
    assert pj.live_board(rows) == []  # off Running now


def test_the_reported_side_session_is_live_again_once_it_works():
    working = snapshot(BEFORE + REOPENED + LATER[:3], now(SEEN + 0.7))[SIDE]
    assert working.status == "working"
    idle = snapshot(BEFORE + REOPENED + LATER, now(SEEN + 1))[SIDE]
    assert (idle.status, idle.since) == ("idle", ts(SEEN + 0.78))
    assert [s for _, s, _ in idle.transitions[-3:]] == ["idle", "working", "idle"]  # the reopen is history again


def test_a_prompt_alone_after_the_end_brings_it_back():
    """A hook's prompt (no working observation yet, no transcript record yet): a new turn, so the reopen is real."""
    row = snapshot(BEFORE + REOPENED + [prompt(SEEN)], now(SEEN + 0.1))[SIDE]
    assert row.status == "idle"


@pytest.mark.parametrize("after", [usage, tool, lambda m: tool(m, "claude.hook")], ids=["usage", "tool", "hook tool"])
@pytest.mark.parametrize("when", [REOPEN + 1, REOPEN - 60], ids=["after the reopen", "between the end and the reopen"])
def test_activity_after_the_end_brings_it_back(after, when):
    row = snapshot(BEFORE + REOPENED + [after(when)], now(SEEN))[SIDE]
    assert row.status == "idle"


@pytest.mark.parametrize("value, waiting", [("working", None), ("waiting_input", "input needed"),
                                            ("waiting_approval", "permission prompt")])
def test_a_status_other_than_idle_after_the_end_is_a_real_resume(value, waiting):
    extra = status(REOPEN + 1, value, **({"waiting_for": waiting} if waiting else {}))
    row = snapshot(BEFORE + REOPENED + [extra], now(REOPEN + 1.5))[SIDE]
    assert (row.status, row.waiting_for) == (value, waiting)


def test_working_between_the_reopen_and_now_is_a_real_resume():
    """The registry saw it working after the reopen (its records not read yet, or a registry-only stretch), then idle:
    a resume that ran something, so the idle row is live."""
    events = BEFORE + REOPENED + [status(REOPEN + 5, "working", pid=33544), status(REOPEN + 9, "idle", pid=33544)]
    row = snapshot(events, now(REOPEN + 30))[SIDE]
    assert (row.status, row.since) == ("idle", ts(REOPEN + 9))


def test_a_stop_idle_after_the_reopen_is_a_turn_end():
    """(review 1) A turn so short no working was seen, its prompt stored unverified and its records not read yet: the
    hook's verified Stop idle is a turn end, so the row is live (idle), not the old end."""
    row = snapshot(BEFORE + REOPENED + [status(REOPEN + 2, "idle", "claude.hook")], now(REOPEN + 3))[SIDE]  # Stop: no reason
    assert (row.status, row.since) == ("idle", ts(REOPEN - 0.004))  # (equal idles merge: the stretch's start)


def test_an_unknown_after_the_end_counts_like_an_idle():
    events = BEFORE + [status(REOPEN, "unknown", pid=33544), status(REOPEN + 0.4, "idle", reason="reopened", pid=33544)]
    assert snapshot(events, now(SEEN))[SIDE].status == "ended"


def test_the_real_end_may_sort_after_the_registry_end():
    """(review 3b) The registry's end first, the hook's SessionEnd a moment later: still a real end."""
    events = BEFORE[:4] + [status(10.70, "ended", reason="entry_removed", pid=36820),
                           ended(10.70, "claude.registry", "entry_removed"), ended(10.75, "claude.hook", "other")]
    row = snapshot(events + REOPENED, now(SEEN))[SIDE]
    assert (row.status, row.since) == ("ended", ts(10.70))


def test_a_record_flushed_between_the_ends_is_no_resume():
    """(review 2) A transcript record stamped between the hook's end and the registry's: the bar is the newest end."""
    row = snapshot(BEFORE + [usage(10.76)] + REOPENED, now(SEEN))[SIDE]
    assert (row.status, row.since) == ("ended", ts(10.75))


def test_a_transcript_end_is_a_real_end():
    """(review 3d) Any source but the registry: here the transcript's end, then the registry's reopen."""
    events = [status(0, "idle", pid=500), usage(1), turn_end(2), ended(3, "claude.transcript", "finished"),
              status(40, "idle", reason="reopened", pid=501)]
    assert snapshot(events, now(300))[SIDE].status == "ended"


def test_a_registry_blink_on_a_live_session_comes_back_idle_as_before():
    """The registry ends a live session whose file went missing for two polls and writes "reopened" when it is back
    (same pid, no SessionEnd): that session never ended, so it is idle again, as before this rule."""
    events = [hook_idle(0, "startup"), status(0.01, "idle", pid=500), usage(1), turn_end(2),
              status(3, "ended", reason="entry_removed", pid=500), ended(3, "claude.registry", "entry_removed"),
              status(4, "idle", reason="reopened", pid=500)]
    row = snapshot(events, now(300))[SIDE]
    assert (row.status, row.since) == ("idle", ts(4))


def test_a_session_that_never_ended_is_unchanged():
    row = snapshot([hook_idle(0, "startup"), status(0.01, "idle", pid=500)], now(300))[SIDE]
    assert row.status == "idle"


def test_an_end_that_is_the_newest_observation_is_unchanged():
    row = snapshot(BEFORE, now(60))[SIDE]
    assert (row.status, row.since) == ("ended", ts(10.75))


def test_the_rule_is_order_free_and_the_same_in_chunks():
    events = BEFORE + REOPENED
    once = snapshot(events, now(SEEN))[SIDE]
    tracker = pj.StatusTracker()
    for chunk in (events[:3], events[3:7], events[7:]):
        tracker.feed(chunk)
    chunked = tracker.snapshot(now(SEEN))[SIDE]
    assert (chunked.status, chunked.since, chunked.transitions) == (once.status, once.since, once.transitions)
    late = pj.StatusTracker().feed(REOPENED + BEFORE).snapshot(now(SEEN))[SIDE]  # the reopen read first (a late file)
    assert (late.status, late.since) == ("ended", ts(10.75))


def test_a_reopened_untouched_session_is_not_on_your_turn():
    """A turn ends, the app closes the session ten minutes later (off Your turn: ended), and it is opened again half an
    hour after that with nothing run: still off Your turn (before this rule the idle reopen listed the old turn again)."""
    events = [hook_idle(0, "startup"), status(0.01, "idle", pid=500), usage(1), turn_end(2), status(2.01, "idle", pid=500),
              ended(12, "claude.hook", "other"), status(12.01, "ended", reason="entry_removed", pid=500),
              ended(12.01, "claude.registry", "entry_removed"),
              status(42, "idle", pid=501), hook_idle(42.01, "resume", claim="dead"),
              status(42.4, "idle", reason="reopened", pid=501)]
    rows = snapshot(events, now(60))
    assert rows[SIDE].status == "ended"
    assert [item.run_id for item in yt.your_turn(rows, now(60))] == []
    closed = snapshot(events[:-3], now(60))  # the same before the reopen
    assert [item.run_id for item in yt.your_turn(closed, now(60))] == []


def test_the_rule_needs_the_end_in_the_window():
    """An end trimmed out of the retained observations is not known: a long idle stretch after it is left as it is."""
    stretch = [status(REOPEN + n, "idle", pid=33544 + n % 2) for n in range(pj.MAX_OBSERVATIONS + 2)]
    row = snapshot(BEFORE + stretch, now(REOPEN + pj.MAX_OBSERVATIONS + 5))[SIDE]
    assert row.status == "idle"
