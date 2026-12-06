"""Stage 5.1 C9 fix: a loop's short `claude -p` calls (the grader's model calls) are filed under their loop from the start.

The hand check saw "No project · Claude" rows working beside the loop while it ran. Where hooks run in such a call, their
MC_LOOP_RUN marker reaches the ingest (the wiring's model_env sets it, the grader's model_call.child_env passes it on,
the forwarder adds it as mc_loop and the ingest resolves it through the launcher). A live check later showed the CLI
runs no project hooks in the grader's -p calls at all, so those are filed by process ancestry instead
(test_loop_process_filing_c9); this path still files any loop session whose hooks do run. This file covers the timing: a haiku call of
a few seconds sends its first hooks before the registry's next poll lists its pid, so the ingest stores them as claims
that are not live. The Agents view (AgentsView._feed) and the tracker
both dropped those claims whole, link and all; the row came from the registry, which knows no parent, and stayed unfiled
until the call's next live hook (often its Stop), so it showed as a "No project" row while it worked. Now a claim on a
session the collector had never seen ("unknown"), carrying the loop link the launcher verified, is kept for its link
only (never its status), whichever source made the row first.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import tools.demo_agents as da
from core.agents import hook_ingest, projections as pj, schema
from core.agents.salt import Salt
from core.agents.store import to_ts

LOOP = "29291b51-6698-4fab-af49-da6f5e01ed24"
SESSION = "00000000-0000-4000-8000-0000000000c9"
CHILD = schema.make_run_id("claude-code", SESSION)
MARKER = f"{LOOP}:0:w2-setup-dev"
NOW = datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc)
T0 = to_ts(NOW - timedelta(seconds=20))
T1 = to_ts(NOW - timedelta(seconds=10))


def ingest(parent: str | None = LOOP) -> hook_ingest.HookIngest:
    out = hook_ingest.HookIngest(Salt.fixed(), clock=lambda: NOW) if "clock" in hook_ingest.HookIngest.__init__.__code__.co_varnames \
        else hook_ingest.HookIngest(Salt.fixed())
    out.loop_parent = lambda marker, sid: parent if marker == MARKER else None
    return out


def hook_events(name: str, *, marker: str | None = MARKER, live=frozenset(), parent: str | None = LOOP,
                tracker: pj.StatusTracker | None = None) -> list[dict]:
    """The events the real ingest builds for one hook of the session (live: the registry's live run ids)."""
    payload = {"hook_event_name": name, "session_id": SESSION}
    if name == "SessionStart":
        payload["source"] = "startup"
    if marker is not None:
        payload["mc_loop"] = marker
    obs, _dropped = hook_ingest.extract(payload)
    tracker = tracker or pj.StatusTracker()
    return ingest(parent).build(obs, live=live, known=tracker._runs, tracker=tracker, latest={})


def registry_events() -> list[dict]:
    """What the registry adapter writes for the same process: a start and a working status, with no parent (it never
    knows one)."""
    return [da.started(CHILD, T0), da.status(CHILD, T1, "working")]


def row(events) -> pj.RunStatus:
    return pj.StatusTracker().feed(events).snapshot(NOW)[CHILD]


def test_a_first_hook_before_the_registry_poll_is_a_claim_with_the_verified_loop_link():
    events = hook_events("SessionStart")
    assert events and all(e["source"]["claim"] != "live" for e in events)  # the registry has not listed the pid yet
    assert {(e["parent_run_id"], e["link"]) for e in events} == {(LOOP, "loop")}


@pytest.mark.parametrize("hook_first", [True, False])
def test_the_session_is_filed_under_its_loop_whichever_source_comes_first(hook_first):
    claims = hook_events("SessionStart") + hook_events("UserPromptSubmit")
    events = [*claims, *registry_events()] if hook_first else [*registry_events(), *claims]
    found = row(events)
    assert (found.parent_run_id, found.link) == (LOOP, "loop")
    assert found.status == "working"  # the status is the registry's: a claim never sets it (A5)


def test_a_loop_session_is_left_out_of_needs_you_and_counted_in_the_loop_family():
    events = [*hook_events("SessionStart"), *registry_events(), da.status(CHILD, T1, "waiting_input", "input needed")]
    rows = pj.StatusTracker().feed(events).snapshot(NOW)
    assert CHILD in pj.loop_family(rows)


def test_a_claim_without_a_verified_marker_files_nothing():
    for claims in (hook_events("SessionStart", marker=None), hook_events("SessionStart", parent=None)):
        found = row([*claims, *registry_events()])
        assert (found.parent_run_id, found.link) == (None, None)


def test_a_claim_never_replaces_a_parent_another_source_gave():
    other = "11111111-1111-4111-8111-111111111111"
    events = [da.started(CHILD, T0, parent=other, link="subagent"), *hook_events("SessionStart"),
              da.status(CHILD, T1, "working")]
    found = row(events)
    assert (found.parent_run_id, found.link) == (other, "subagent")


def test_only_a_hook_claim_with_a_loop_link_counts():
    forged = da._event("run.status", kind="claude-code", key=f"{CHILD}:x", ts=T0, run=CHILD, data={"status": "idle"},
                       source="claude.transcript", parent=LOOP, link="loop")
    forged["source"]["claim"] = "unknown"  # not a hook source: ignored as before
    assert row([forged, *registry_events()]).parent_run_id is None
    sub = da._event("run.status", kind="claude-code", key=f"{CHILD}:y", ts=T0, run=CHILD, data={"status": "idle"},
                    source="claude.hook", parent=LOOP, link="subagent")
    sub["source"]["claim"] = "unknown"
    assert row([sub, *registry_events()]).parent_run_id is None


def test_a_rebuild_files_it_the_same_way():
    events = [*hook_events("SessionStart"), *registry_events()]
    tracker = pj.StatusTracker().feed(events)
    tracker.drop(CHILD)
    tracker.feed(events)
    found = tracker.snapshot(NOW)[CHILD]
    assert (found.parent_run_id, found.link) == (LOOP, "loop")


def test_a_live_hook_still_files_it_as_before():
    tracker = pj.StatusTracker().feed(registry_events())
    live = hook_events("Stop", live=frozenset({CHILD}), tracker=tracker)
    assert live and all(e["source"]["claim"] == "live" for e in live)
    found = row([*registry_events(), *live])
    assert (found.parent_run_id, found.link) == (LOOP, "loop")


def test_a_claim_on_a_session_the_collector_already_knew_files_nothing():
    """A claim the ingest marked "dead" (another source showed the session first): a forged marker could otherwise move
    a known session out of Needs you; such a session is filed by its next live hook, as before."""
    known = pj.StatusTracker().feed(registry_events())
    dead = hook_events("SessionStart", tracker=known)
    assert dead and {e["source"]["claim"] for e in dead} == {"dead"}
    assert row([*registry_events(), *dead]).parent_run_id is None


def test_the_kept_links_are_bounded():
    tracker = pj.StatusTracker()
    base = hook_events("SessionStart")[0]
    for n in range(pj.MAX_LOOP_CLAIMS + 5):
        run = schema.make_run_id("claude-code", f"00000000-0000-4000-8000-{n:012d}")
        tracker.feed([{**base, "event_id": f"e{n}", "run_id": run, "root_run_id": LOOP}])
    assert len(tracker._loop_claims) == pj.MAX_LOOP_CLAIMS


def test_the_agents_view_files_it_under_its_loop_and_keeps_it_out_of_needs_you(tmp_path):
    """End to end through the store and the view the routes use (the reviewer's High: the view skipped every claim)."""
    from core.agents import api
    from test_loop_routes_c5b import _view
    from loop_wiring_harness import LH, idle_proposer
    h = LH(tmp_path / "h")
    loop = h.start_loop()
    h.drive(loop, propose=idle_proposer, until=lambda: bool(h.run(loop).children))
    now = datetime.fromtimestamp(h.clock.wall(), tz=timezone.utc) + timedelta(minutes=10)
    t0, t1 = to_ts(now - timedelta(seconds=20)), to_ts(now - timedelta(seconds=10))
    claims = hook_events("SessionStart", parent=loop)
    registry = [da.started(CHILD, t0), da.status(CHILD, t1, "waiting_input", "input needed")]
    view = _view(tmp_path / "with", [*h.events, *claims, *registry], now)
    mine = api.run_detail(view, CHILD, "off", now=now)
    assert (mine["run"]["parent_run_id"], mine["run"]["link"]) == (loop, "loop")
    listed = {i["run_id"] for key in ("items", "your_turn", "stuck") for i in api.attention(view, "off", now=now)[key]}
    assert CHILD not in listed
    assert mine["run"]["status"] == "waiting_input"  # the registry's status, never the claim's
    plain = _view(tmp_path / "without", [*h.events, *registry], now)  # the same session with no claim: unfiled, listed
    assert api.run_detail(plain, CHILD, "off", now=now)["run"]["parent_run_id"] is None
    assert CHILD in {i["run_id"] for i in api.attention(plain, "off", now=now)["items"]}


def test_the_agents_view_never_takes_the_link_from_a_dead_claim(tmp_path):
    """Review Low 4: a claim with a valid loop link but on a known session ("dead") is skipped by the view too."""
    from core.agents import api
    from test_loop_routes_c5b import _view
    now = NOW
    claims = [{**e, "source": {**e["source"], "claim": "dead"}}
              for e in hook_events("SessionStart")]
    assert claims and not any(pj.is_loop_claim(e) for e in claims)
    view = _view(tmp_path, [*registry_events(), *claims], now)
    assert api.run_detail(view, CHILD, "off", now=now)["run"]["parent_run_id"] is None
