"""Stage 4 B4: "your turn" and stuck-run alerts (docs/briefs/s4-b4-your-turn-stuck.md).

Under test: UserPromptSubmit's allowlist (only an enum `source` passes; the prompt, title and ids never do), turn.prompted
claims and the 5 s hold rule, each "your turn" rule (core/agents/your_turn.py), each stuck rule at its boundary
(core/agents/stuck.py), the finished and stuck alerts (kinds, stable ids, masking at every level), the "seen" marks in the
agents settings file (bounded, validated, written only by the collector), the planted-content proof end to end, and the B0
measurement's rerun on synthetic data. Synthetic data only: temp stores, a fixed clock, never the real store.
"""

import dataclasses
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone

import agents_a5_fixtures as a5
from _needs import needs_spikes
import pytest
from fastapi.testclient import TestClient

from core.agents import agents_settings as st
from core.agents import alerts, api, collector, hook_forward, hook_ingest, schema, stuck, your_turn
from core.agents import projections as pj
from core.agents.salt import Salt
from core.agents.store import Store, to_ts
from tools import demo_agents as da

NOW = datetime(2026, 11, 17, 9, 0, tzinfo=timezone.utc)
RUN = da.run_id("claude-code", 41)
OTHER = da.run_id("claude-code", 42)
SUB = da.run_id("claude-code", 41, "agentb4")
VEGA_RUN = da.run_id("claude-code", 43)
VEGA = da.DEMO_HASHES[1]  # labelled "DemoProject Vega" in the demo settings


def at(seconds: float) -> str:
    """A source ts `seconds` before NOW (negative: after)."""
    return to_ts(NOW - timedelta(seconds=seconds))


def rows_of(events, now=NOW):
    return pj.StatusTracker().feed(events).snapshot(now, relevant_only=True)


def turns_of(events, now=NOW, kinds=None, seen=None):
    return your_turn.your_turn(rows_of(events, now), now, kinds, seen)


def stuck_of(events, now=NOW):
    return stuck.stuck_runs(rows_of(events, now), now)


def finished(run=RUN, end=120, project=VEGA):
    """A run that worked and ended its turn `end` seconds ago (the transcript's turn.ended)."""
    return [da.started(run, at(3600), project=project), da.status(run, at(900), "working"),
            da.usage(run, at(end + 30), hash(run) % 10_000), da.turn_ended(run, at(end))]


def working(run=RUN, quiet=60, project=VEGA):
    """A run observed working, its last activity `quiet` seconds ago."""
    return [da.started(run, at(3600), project=project), da.status(run, at(quiet), "working")]


def fails(run, seconds, tool="Bash", *, parent=None, ok=False, **extra):
    """One tool call: started 1 s before it ended `seconds` ago, ok or failed."""
    tool_id = f"toolu_{run[:8]}{int(seconds * 10)}"
    extra.setdefault("error_kind", None if ok else "failed")
    extra = {k: v for k, v in extra.items() if v is not None}
    return [da.b4_tool_started(run, at(seconds + 1), tool_id, tool, parent=parent),
            da.b4_tool_ended(run, at(seconds), tool_id, ok, parent=parent, **extra)]


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    yield s
    s.close()


def view_of(path, settings=None, **kw):
    kw.setdefault("clock", lambda: NOW)
    kw.setdefault("local_tz", timezone.utc)
    kw.setdefault("load_agents_settings", (lambda: settings) if settings is not None else da.demo_settings)
    return api.AgentsView(path, **kw)


def answer(store, level="off", settings=None, now=NOW):
    return api.attention(view_of(store.path, settings), level, now)


# --- the allowlist: UserPromptSubmit passes an enum source and nothing else ---------------------------------------------------
@pytest.mark.parametrize("source", sorted(hook_forward.PROMPT_SOURCES))
def test_the_forwarder_passes_a_known_prompt_source_and_drops_everything_else(source):
    small = hook_forward.slim(a5.payload("UserPromptSubmit", source=source))
    assert small["source"] == source and small["hook_event_name"] == "UserPromptSubmit"
    text = json.dumps(small)
    assert a5.CANARY_WORD not in text and "sk-ant" not in text and "hunter2" not in text
    for planted in ("prompt", "prompt_id", "session_title", "title", "scratchpad_dir", "transcript_path", "cwd"):
        assert planted not in small
    assert small["mc_dropped"] >= len(a5.CANARIES)


@pytest.mark.parametrize("source,expected", [("CANARY-new-source", "other"), (["user"], "other"), ({"x": 1}, "other"),
                                             (7, "other"), ("", "other"), ("USER", "other")])
def test_an_unknown_or_odd_prompt_source_is_stored_as_other_never_as_text(source, expected):
    small = hook_forward.slim(a5.payload("UserPromptSubmit", source=source))
    assert small["source"] == expected and a5.CANARY_WORD not in json.dumps(small)


def test_an_absent_prompt_source_stays_absent():
    body = a5.payload("UserPromptSubmit")
    del body["source"]
    assert "source" not in hook_forward.slim(body)


def test_the_schema_knows_turn_prompted_and_the_newer_permission_sources():
    assert "turn.prompted" in schema.EVENT_TYPES and schema.DATA_FIELDS["turn.prompted"]["source"].arg == \
        schema.PROMPT_SOURCE
    assert hook_forward.PROMPT_SOURCES | {schema.OTHER} == schema.PROMPT_SOURCE
    assert {"user_permanent", "user_reject", "user_abort", "unknown"} <= schema.PERMISSION_SOURCE
    assert "UserPromptSubmit" in hook_ingest.HOOK_EVENTS and hook_ingest.FIELDS["UserPromptSubmit"] == ("source",)
    da.prompted(RUN, at(1), "sdk")  # builds and validates
    with pytest.raises(schema.SchemaError):
        schema.build_event("turn.prompted", agent_kind="claude-code", native_key="k", ts=at(1), observed_ts=at(1),
                           run_id=RUN, data={"source": "free text"}, source_kind="claude.hook", adapter_version="1")
    with pytest.raises(schema.SchemaError):  # no content field exists on it
        schema.build_event("turn.prompted", agent_kind="claude-code", native_key="k", ts=at(1), observed_ts=at(1),
                           run_id=RUN, data={"prompt": "x"}, source_kind="claude.hook", adapter_version="1")


# --- the ingest: turn.prompted, claims, the hold rule, the cap ----------------------------------------------------------------
@pytest.fixture
def h(tmp_path):
    harness = a5.Harness(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _prompts(h, run=None):
    return [e for e in h.hook_events() if e["type"] == "turn.prompted" and (run is None or e["run_id"] == run)]


def _outside(h, etype, **kw):
    """A transcript turn.ended or a registry status, stored through the collector at the ingest's clock."""
    ts = to_ts(h.collector.ingest.clock())
    if etype == "turn.ended":
        event = da.turn_ended(a5.RUN, ts)
    else:
        event = da.status(a5.RUN, ts, kw["status"])
    h.collector._store_batch(hook_ingest._Batch([event]))


@pytest.mark.parametrize("source,stored", [("user", "user"), ("sdk", "sdk"), ("loop_wakeup", "loop_wakeup"),
                                           ("CANARY-later", "other")])
def test_a_live_user_prompt_submit_is_stored_as_turn_prompted_with_its_source(h, source, stored):
    status, _ = h.hook(a5.payload("UserPromptSubmit", source=source))
    h.pump()
    assert status == 200
    [event] = _prompts(h)
    assert event["data"] == {"source": stored} and event["source"]["claim"] == "live"
    assert event["content_level"] == "none" and a5.CANARY_WORD not in json.dumps(event)


def _full(h):
    """The turn facts as the API's view reads them: a tracker with turn state, fed from the store (b9b: the collector's own
    tracker keeps none)."""
    return pj.StatusTracker().feed(h.store.iter_events())


def test_the_collector_s_tracker_keeps_no_turn_state_but_the_same_statuses(h):
    """b9b budget: the B4 turn state per run doubled the collector's RAM (50 -> 100 MB at 1500 transcripts); its health
    counts never read it. The statuses, the attention list and the run count stay the same as a full tracker's."""
    ts = to_ts(h.collector.ingest.clock())
    h.collector._store_batch(hook_ingest._Batch([da.turn_ended(a5.RUN, ts)]))
    h.hook(a5.payload("UserPromptSubmit"))
    h.hook(a5.payload("PermissionRequest"))
    h.pump()
    full = _full(h)
    assert full.snapshot()[a5.RUN].turn.turn_end == ts  # the store does carry turn facts
    mine = h.collector.tracker
    # wi-n: only the newest transcript turn end is kept (one string per run, for _relevant's clause 4)
    bare = lambda b4: dataclasses.replace(b4, transcript_end="") == pj._TurnState()  # noqa: E731
    assert all(bare(state.b4) for state in mine._runs.values())
    assert mine._runs[a5.RUN].b4.transcript_end == ts
    now = datetime.now(timezone.utc)
    fast, slow = mine.snapshot(now), full.snapshot(now)
    assert {r: (s.status, s.waiting_for, s.outcome) for r, s in fast.items()} \
        == {r: (s.status, s.waiting_for, s.outcome) for r, s in slow.items()}
    assert pj.needs_attention(fast, now) == pj.needs_attention(slow, now) != []
    assert set(mine._runs) == set(full._runs)
    h.collector.rebuild()  # the A1 rebuild builds a new tracker: still without turn state
    assert all(bare(state.b4) for state in h.collector.tracker._runs.values())
    assert set(h.collector.tracker._runs) == set(full._runs)
    # b9b second review V4: an sdk-* entrypoint is turn state too (the S4 lead rule): none without turns
    start = da.started(RUN, at(3600), project=VEGA)
    start["agent"]["entrypoint"] = "sdk-ts"
    events = [start] + finished()[1:]
    assert pj.StatusTracker().feed(events)._runs[RUN].b4.sdk_entry is True
    assert bare(pj.StatusTracker(turns=False).feed(events)._runs[RUN].b4)
    assert pj.StatusTracker(turns=False).feed(events)._runs[RUN].b4.sdk_entry is False


def test_the_collector_s_relevant_snapshot_gives_the_same_counts_without_turn_state(h):
    """b9b second review V1: the collector reads snapshot(relevant_only=True). wi-n: without turn state the collector's
    tracker still keeps each run's newest transcript turn end, so a transcript-only run whose turn ended an hour ago is
    relevant there too (the page's rows exactly, for /ingest/status); its status is unknown, so the health counts it
    feeds (observed live statuses, the attention list) are the same."""
    hour_ago = to_ts(h.collector.ingest.clock() - timedelta(hours=1))
    quiet = "0a1b2c3d-0000-4000-8000-00000000b9b1"
    quiet_run = schema.make_run_id("claude-code", quiet)
    h.collector._store_batch(hook_ingest._Batch([da.turn_ended(quiet_run, hour_ago)]))
    h.hook(a5.payload("PermissionRequest"))
    h.pump()
    now = datetime.now(timezone.utc)
    fast = h.collector.tracker.snapshot(now, relevant_only=True)
    slow = _full(h).snapshot(now, relevant_only=True)
    assert quiet_run in slow and quiet_run in fast and slow[quiet_run].status == fast[quiet_run].status == "unknown"
    assert {r: s.status for r, s in fast.items()} == {r: s.status for r, s in slow.items()}

    def live(rows):
        return sorted(s.status for s in rows.values() if s.status in pj.LIVE_STATUSES and s.source == "observed")
    assert live(fast) == live(slow) != []
    assert pj.needs_attention(fast, now) == pj.needs_attention(slow, now) != []
    h.collector._refresh_snapshot()  # and the health answer itself counts the same
    health = h.collector._snapshot
    assert health["attention"] == len(pj.needs_attention(slow, now)) and sum(health["live"].values()) == len(live(slow))


@pytest.mark.parametrize("source", [7, "", "u" * 300, ["user"], True])
def test_an_odd_source_posted_raw_to_the_ingest_is_stored_as_other_never_dropped(h, source):
    """Fix round M2: a source that is not a short string is "other" (a machine), never absent (which is the user)."""
    status, _ = h.hook(a5.payload("UserPromptSubmit", source=source))
    h.pump()
    assert status == 200
    [event] = _prompts(h)
    assert event["data"] == {"source": "other"}
    turn = _full(h).snapshot()[a5.RUN].turn
    assert turn.machine_prompt == event["ts"] and turn.user_prompt == ""


def test_a_prompt_without_a_source_is_stored_without_one_and_counts_as_the_user(h):
    body = a5.payload("UserPromptSubmit")
    del body["source"]
    h.hook(body)
    h.pump()
    [event] = _prompts(h)
    assert event["data"] == {}
    assert _full(h).snapshot()[a5.RUN].turn.user_prompt == event["ts"]


def test_an_unverified_prompt_claim_after_a_turn_end_is_stored_flagged_not_held(h):
    ts = to_ts(h.collector.ingest.clock())
    h.collector._store_batch(hook_ingest._Batch([da.turn_ended(a5.RUN_UNKNOWN, ts)]))
    h.pump()
    h.hook(a5.payload("UserPromptSubmit", a5.SESSION_UNKNOWN))
    h.pump()
    [event] = _prompts(h, a5.RUN_UNKNOWN)
    assert event["source"]["claim"] != "live" and h.collector.ingest.held["prompt_over_outside_end"] == 0


def test_an_unverified_prompt_claim_is_stored_flagged_and_clears_nothing(h):
    h.hook(a5.payload("UserPromptSubmit", a5.SESSION_UNKNOWN))
    h.pump()
    [event] = _prompts(h, a5.RUN_UNKNOWN)
    assert event["source"]["claim"] == "unknown"
    row = _full(h).snapshot().get(a5.RUN_UNKNOWN)
    assert row is None or row.turn is None or row.turn.user_prompt == ""
    # and a forged claim on the pure projection: a turn that ended stays listed
    events = finished() + [da.prompted(RUN, at(60), "user", claim="unknown"), da.prompted(RUN, at(50), claim="dead")]
    assert [t.run_id for t in turns_of(events)] == [RUN]


@pytest.mark.parametrize("outside", ["turn.ended", "idle"])
def test_a_prompt_claim_within_5_s_of_another_sources_turn_end_is_held(h, outside):
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_b4hold"))
    h.pump()
    _outside(h, outside, status="idle")
    h.pump()
    h.hook(a5.payload("UserPromptSubmit"))
    h.pump()
    assert _prompts(h) == [] and h.collector.ingest.held["prompt_over_outside_end"] == 1
    real = h.collector.ingest.clock
    h.collector.ingest.clock = lambda: real() + timedelta(seconds=hook_ingest.OTHER_WAITING_HOLD_S + 1)
    h.hook(a5.payload("UserPromptSubmit"))
    h.pump()
    assert len(_prompts(h)) == 1  # later, a prompt is a prompt


def test_a_prompt_after_the_hooks_own_stop_is_not_held(h):
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_b4own"))
    h.hook(a5.payload("Stop"))
    h.hook(a5.payload("UserPromptSubmit"))
    h.pump()
    assert len(_prompts(h)) == 1 and h.collector.ingest.held["prompt_over_outside_end"] == 0


def test_prompts_are_capped_per_session_per_minute(h, monkeypatch):
    monkeypatch.setitem(hook_ingest.SESSION_CAPS, "prompt", 3)
    clock = [1000.0]
    h.collector.ingest.mono = lambda: clock[0]
    for _ in range(5):
        h.hook(a5.payload("UserPromptSubmit"))
    h.pump()
    assert len(_prompts(h)) <= 3 and h.collector.ingest.rejected["session_cap"] >= 2
    assert hook_ingest.SESSION_CAPS["prompt"] == 3 and 60 >= 3


def test_the_real_prompt_cap_is_60_a_minute():
    assert hook_ingest.SESSION_CAPS["prompt"] == 60


# --- "your turn" ---------------------------------------------------------------------------------------------------------------
def test_a_run_whose_turn_ended_is_listed_at_that_end():
    [item] = turns_of(finished())
    assert item == your_turn.YourTurn(RUN, at(120), False)


@pytest.mark.parametrize("source", ["user", None])
def test_the_users_prompt_after_the_end_clears_it(source):
    assert turns_of(finished() + [da.prompted(RUN, at(60), source)]) == []


def test_a_prompt_before_the_end_clears_nothing():
    assert len(turns_of(finished() + [da.prompted(RUN, at(500), "user")])) == 1


@pytest.mark.parametrize("source", ["sdk", "system", "loop_wakeup", "schedule_wakeup", "poll_event", "other"])
def test_a_machine_prompt_clears_nothing_and_its_own_end_is_the_one_listed(source):
    # the user started the session (an sdk-only run is script-driven and never listed: B4 defaults, tested below)
    events = finished() + [da.prompted(RUN, at(1000), "user"), da.prompted(RUN, at(60), source)]
    assert [t.ended_at for t in turns_of(events)] == [at(120)]  # still listed: no answer from the user
    working = events + [da.usage(RUN, at(50), 9001)]
    assert turns_of(working) == []  # review R2: while the machine turn works the session is not "finished"
    assert turns_of(events + [da.status(RUN, at(110), "idle"), da.status(RUN, at(50), "working")]) == []
    working.append(da.turn_ended(RUN, at(30)))
    assert [t.ended_at for t in turns_of(working)] == [at(30)]  # its own end is listed


def test_work_before_a_machine_prompt_does_not_hide_it():
    events = finished() + [da.prompted(RUN, at(1000), "user"), da.status(RUN, at(110), "idle"),
                           da.prompted(RUN, at(60), "sdk")]
    assert [t.ended_at for t in turns_of(events)] == [at(120)]  # (one turn end, two sources: the earlier, fix round L1)


# --- B4 defaults (user, 2026-11-18): a script-driven run is never "your turn" ---------------------------------------------
@pytest.mark.parametrize("prompts", [[(1000, "sdk")], [(1000, "sdk"), (60, "sdk")], [(146, "sdk")],
                                     [(1000, "sdk"), (60, "loop_wakeup")], [(1000, "loop_wakeup"), (146, "sdk")]])
def test_a_run_whose_prompts_all_came_from_a_script_is_never_your_turn(prompts):
    """(finished()'s first progress is 150 s ago: a first sdk prompt up to SCRIPT_LEAD_S after it still leads the run)"""
    events = finished() + [da.prompted(RUN, at(seconds), source) for seconds, source in prompts]
    assert turns_of(events) == []
    events += [da.usage(RUN, at(50), 9001), da.turn_ended(RUN, at(30))]  # its next turn ends too: still not listed
    assert turns_of(events) == []


@pytest.mark.parametrize("prompts", [[(60, "sdk")], [(140, "sdk")], [(1000, "loop_wakeup"), (60, "sdk")]])
def test_a_forged_sdk_prompt_never_hides_a_session_that_already_worked(prompts):
    """b9b B2: any ingest-token holder can send an sdk UserPromptSubmit for a live session at any time (the 5 s hold
    covers only a fresh end). A first sdk prompt more than SCRIPT_LEAD_S after the run's first progress does not make
    it script-driven: the end is listed, and so is its next turn end."""
    events = finished() + [da.prompted(RUN, at(seconds), source) for seconds, source in prompts]
    assert [t.ended_at for t in turns_of(events)] == [at(120)]
    assert rows_of(events)[RUN].turn.script_prompt == ""
    events += [da.usage(RUN, at(50), 9001), da.turn_ended(RUN, at(30))]
    assert [t.ended_at for t in turns_of(events)] == [at(30)]
    assert pj.SCRIPT_LEAD_S == 5.0


def test_the_lead_rule_measures_from_the_oldest_progress_not_the_first_one_fed():
    """b9b B2: events reach the tracker out of order (a transcript read back after the hooks' newer events). The lead is
    measured from the run's OLDEST progress (150 s ago), so a forged sdk prompt 10 s after it does not hide the run,
    even though the first progress fed (130 s ago) came after the prompt."""
    events = [da.started(RUN, at(3600), project=VEGA), da.status(RUN, at(900), "working"),
              da.usage(RUN, at(130), 9001), da.usage(RUN, at(150), 9002), da.turn_ended(RUN, at(120)),
              da.prompted(RUN, at(140), "sdk")]
    assert [t.ended_at for t in turns_of(events)] == [at(120)]
    assert rows_of(events)[RUN].turn.script_prompt == ""


@pytest.mark.parametrize("entry", ["sdk-cli", "sdk-py", "sdk-ts"])
@pytest.mark.parametrize("prompts", [[(60, "sdk")], [(140, "sdk")], [(1000, "loop_wakeup"), (60, "sdk")]])
def test_an_sdk_session_whose_first_prompt_was_lost_is_still_script_driven(entry, prompts):
    """b9b S4 (planner code review): B2's lead rule regressed an SDK loop whose first prompt event was lost (the shared
    bucket full, hooks installed late): its later sdk prompts came after its first progress. The session's own
    transcript or registry entrypoint (read by the collector, never sent to an ingest) still makes it script-driven."""
    start = da.started(RUN, at(3600), project=VEGA)
    start["agent"]["entrypoint"] = entry
    events = [start] + finished()[1:] + [da.prompted(RUN, at(seconds), source) for seconds, source in prompts]
    assert turns_of(events) == []
    assert rows_of(events)[RUN].turn.script_prompt != ""


@pytest.mark.parametrize("entry", ["cli", "claude-desktop", None])
def test_a_non_sdk_entrypoint_or_one_claimed_by_an_ingest_never_hides_the_session(entry):
    """b9b S4: the same forged late sdk prompt with a non-sdk entrypoint, or an sdk-* entrypoint on the ingest's own
    prompt event (any token holder can claim one), still lists the end."""
    start = da.started(RUN, at(3600), project=VEGA)
    start["agent"]["entrypoint"] = entry
    forged = da.prompted(RUN, at(60), "sdk")
    forged["agent"]["entrypoint"] = "sdk-cli"
    assert forged["source"]["kind"] not in pj.SDK_ENTRY_SOURCES
    events = [start] + finished()[1:] + [forged]
    assert [t.ended_at for t in turns_of(events)] == [at(120)]
    assert pj.SDK_ENTRY_SOURCES == frozenset({"claude.transcript", "claude.registry"})


@pytest.mark.parametrize("user_at", [2000, 1000, 500, 60])
@pytest.mark.parametrize("user_source", ["user", None])
def test_one_prompt_from_the_user_keeps_a_script_run_listed(user_at, user_source):
    """Before the script's prompts, between them or after the end: the user drove it once, so it behaves as before."""
    events = finished() + [da.prompted(RUN, at(1500), "sdk"), da.prompted(RUN, at(800), "sdk"),
                           da.prompted(RUN, at(user_at), user_source)]
    expected = [] if user_at < 120 else [at(120)]  # a user prompt after the end clears it, as before
    assert [t.ended_at for t in turns_of(events)] == expected


@pytest.mark.parametrize("source", ["system", "loop_wakeup", "schedule_wakeup", "poll_event", "other"])
def test_only_sdk_makes_a_run_script_driven(source):
    """The other machine sources (a wake-up the user's own /loop set, a peer message) still list it."""
    events = finished() + [da.prompted(RUN, at(1000), source), da.prompted(RUN, at(60), source)]
    assert [t.ended_at for t in turns_of(events)] == [at(120)]
    assert pj.SCRIPT_PROMPT_SOURCES == frozenset({"sdk"})


def test_a_run_with_no_prompt_events_is_not_script_driven():
    assert [t.ended_at for t in turns_of(finished())] == [at(120)]  # the fallback, unchanged
    assert rows_of(finished())[RUN].turn.script_prompt == ""


def test_a_desktop_session_with_only_sdk_prompts_is_still_listed():
    """The Claude app is an SDK host (B0) and the user types there: its prompts never hide its turn."""
    events = finished() + [da.info(RUN, at(3000), da.demo_desktop_id(41)), da.prompted(RUN, at(1000), "sdk")]
    assert [t.ended_at for t in turns_of(events)] == [at(120)]


def test_a_script_driven_run_is_still_stuck_and_still_needs_you_when_it_waits(store):
    """Only "your turn" leaves it out: a script that loops on a failing tool may still be stuck, and one that waits for
    approval still needs the user."""
    events = working(quiet=300) + [da.prompted(RUN, at(1000), "sdk")]
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        events += fails(RUN, 100 - 10 * i)
    waiting = da.run_id("claude-code", 45)
    store.append(events + finished(OTHER) + [da.prompted(OTHER, at(1000), "sdk")]
                 + working(waiting, quiet=60) + [da.prompted(waiting, at(500), "sdk"),
                                                 da.status(waiting, at(30), "waiting_approval", "permission prompt")])
    body = answer(store)
    assert [(s["run_id"], s["rule"]) for s in body["stuck"]] == [(RUN, "tool_failures")]
    assert [i["run_id"] for i in body["items"]] == [waiting] and body["count"] == 2
    assert body["your_turn"] == [] and not any(a["kind"] == "finished" for a in body["alerts"])  # no toast either


def test_the_newest_sdk_prompt_is_kept_whatever_order_they_arrive_in():
    late_first = finished() + [da.prompted(RUN, at(60), "sdk"), da.prompted(RUN, at(1000), "sdk")]
    assert rows_of(late_first)[RUN].turn.script_prompt == at(60)


def test_without_a_prompt_event_the_next_activity_clears_it():
    assert turns_of(finished() + [da.usage(RUN, at(60), 9002)]) == []
    assert turns_of(finished() + fails(RUN, 60, ok=True)) == []


def test_the_registry_seeing_it_working_again_clears_it():
    events = finished() + [da.status(RUN, at(110), "idle")]
    assert [t.ended_at for t in turns_of(events)] == [at(120)]  # the registry's idle 10 s later: the same turn end
    assert turns_of(events + [da.status(RUN, at(60), "working")]) == []


def test_one_turn_keeps_its_earliest_end_when_a_second_source_catches_up():
    """Fix round L1: a transcript turn.ended at T and an idle at T+3 s are one end; the id and the seen mark keep T."""
    events = finished(end=120)
    first = turns_of(events)
    later = events + [da.status(RUN, at(117), "idle")]  # (a hook idle reaches the facts the same way: a transition)
    assert [t.ended_at for t in turns_of(later)] == [t.ended_at for t in first] == [at(120)]
    assert turns_of(later, seen={RUN: at(120)}) == []  # the mark made before the second source still hides it
    assert alerts.finished_alert(RUN, turns_of(later)[0].ended_at).alert_id == \
        alerts.finished_alert(RUN, first[0].ended_at).alert_id
    # the other order: an idle first, the transcript's turn.ended 3 s later: the idle's end stays
    swapped = [da.started(RUN, at(3600), project=VEGA), da.status(RUN, at(900), "working"),
               da.usage(RUN, at(150), 1), da.status(RUN, at(120), "idle"), da.turn_ended(RUN, at(117))]
    assert [t.ended_at for t in turns_of(swapped)] == [at(120)]


@pytest.mark.parametrize("between", ["work", "user", "machine"])
def test_a_new_turn_between_the_two_ends_makes_the_later_one_count(between):
    events = finished(end=300) + [da.status(RUN, at(250), "working")]
    if between == "work":
        events.append(da.usage(RUN, at(200), 9100))
    elif between == "user":
        events.append(da.prompted(RUN, at(200), "user"))
    else:
        events.append(da.prompted(RUN, at(200), "system"))
    events.append(da.status(RUN, at(100), "idle"))
    assert [t.ended_at for t in turns_of(events)] == [at(100)]


def test_activity_in_the_same_instant_as_the_end_is_the_turns_own():
    assert len(turns_of(finished() + [da.usage(RUN, at(120), 9003)])) == 1


def test_a_transcript_only_run_whose_turn_ended_is_listed():
    events = [da.started(RUN, at(3600), project=VEGA), da.usage(RUN, at(330), 1), da.turn_ended(RUN, at(300))]
    assert [t.ended_at for t in turns_of(events)] == [at(300)]  # no registry, no hooks: still "your turn"


def test_a_registry_idle_after_working_is_a_turn_end_without_a_transcript():
    events = working(quiet=600) + [da.status(RUN, at(100), "idle")]
    assert [t.ended_at for t in turns_of(events)] == [at(100)]


def test_an_idle_with_no_working_before_it_is_no_turn_end():
    assert turns_of([da.started(RUN, at(3600), project=VEGA), da.status(RUN, at(100), "idle")]) == []


def test_seen_hides_it_until_the_next_turn_ends():
    events = finished()
    assert turns_of(events, seen={RUN: at(120)}) == []
    assert turns_of(events, seen={RUN: at(121)}) != []  # a mark of an older end hides nothing
    events += [da.prompted(RUN, at(100), "user"), da.usage(RUN, at(80), 9004), da.turn_ended(RUN, at(30))]
    assert [t.ended_at for t in turns_of(events, seen={RUN: at(120)})] == [at(30)]


@pytest.mark.parametrize("case", ["subagent", "stale", "ended", "waiting_approval", "waiting_input", "too_old"])
def test_subagents_stale_ended_waiting_and_old_runs_are_never_listed(case):
    if case == "subagent":
        events = finished()[:1] + [da.started(SUB, at(3000), parent=RUN, link="subagent"),
                                   da.usage(SUB, at(200), 1, parent=RUN), da.turn_ended(SUB, at(100))]
        events.append(da.status(RUN, at(50), "working"))
    elif case == "stale":
        events = finished(end=pj.STALE_IDLE_S + 100)
        events[0] = da.started(RUN, at(pj.STALE_IDLE_S + 3600), project=VEGA)
        events[1] = da.status(RUN, at(pj.STALE_IDLE_S + 900), "working")
    elif case == "ended":
        events = finished() + [da.ended(RUN, at(60), "success")]
    elif case == "too_old":  # a non-stale run (seen recently) whose last END is older than 6 h
        events = [da.started(RUN, at(pj.STALE_IDLE_S + 3600), project=VEGA),
                  da.turn_ended(RUN, at(pj.STALE_IDLE_S + 100)), da.info(RUN, at(60), da.demo_desktop_id(41))]
    else:
        events = finished() + [da.status(RUN, at(60), case, "permission prompt")]
    assert [t for t in turns_of(events) if t.run_id in (RUN, SUB)] == []


def test_an_ended_run_is_left_out_even_from_a_full_snapshot():
    """your_turn() takes any rows: the full snapshot (not only the relevant runs) still leaves an ended run out."""
    rows = pj.StatusTracker().feed(finished() + [da.ended(RUN, at(60), "success")]).snapshot(NOW)
    assert rows[RUN].status == "ended" and your_turn.your_turn(rows, NOW) == []


def test_newest_end_first():
    events = finished(RUN, end=300) + finished(OTHER, end=60)
    assert [t.run_id for t in turns_of(events)] == [OTHER, RUN]


def test_an_antigravity_turn_end_is_labelled_approximate():
    ag = da.run_id("antigravity", 43)
    events = [da.started(ag, at(3600), kind="antigravity", model=None, project=VEGA),
              da.status(ag, at(600), "working", kind="antigravity"), da.status(ag, at(90), "idle", kind="antigravity")]
    assert turns_of(events, kinds={ag: "antigravity"}) == [your_turn.YourTurn(ag, at(90), True)]


# --- stuck ---------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("quiet,listed", [(stuck.NO_ACTIVITY_S, False), (stuck.NO_ACTIVITY_S + 1, True)])
def test_no_activity_for_longer_than_10_minutes(quiet, listed):
    found = stuck_of(working(quiet=quiet))
    assert found == ([stuck.Stuck(RUN, "no_activity", at(quiet), int(quiet))] if listed else [])


@pytest.mark.parametrize("quiet,listed", [(stuck.NO_ACTIVITY_OPEN_TOOL_S, False),
                                          (stuck.NO_ACTIVITY_OPEN_TOOL_S + 1, True)])
def test_a_running_tool_call_gets_the_longer_limit(quiet, listed):
    events = working(quiet=quiet + 5) + [da.b4_tool_started(RUN, at(quiet), "toolu_long", "Bash")]
    assert [s.rule for s in stuck_of(events)] == (["no_activity"] if listed else [])
    events.append(da.b4_tool_ended(RUN, at(quiet - 1), "toolu_long", True))  # ended: the 10-minute limit again
    assert [s.rule for s in stuck_of(events)] == ["no_activity"]


def test_a_tool_left_open_before_a_turn_end_is_not_running():
    events = working(quiet=700) + [da.b4_tool_started(RUN, at(800), "toolu_old"), da.turn_ended(RUN, at(700))]
    assert stuck_of(events + [da.status(RUN, at(690), "working")]) != []


def test_waiting_then_idle_is_no_turn_end():
    events = working(quiet=600) + [da.status(RUN, at(300), "waiting_input", "input needed"),
                                   da.status(RUN, at(100), "idle")]
    assert turns_of(events) == []  # review R6: the user answered or dismissed a prompt, at the desk


def test_a_subagent_that_works_keeps_its_orchestrator_from_being_stuck():
    events = working(quiet=1800) + [da.started(SUB, at(1700), parent=RUN, link="subagent"),
                                    da.usage(SUB, at(60), 1, parent=RUN)]
    assert stuck_of(events) == []


@pytest.mark.parametrize("status", ["idle", "waiting_approval", "waiting_input"])
def test_only_working_runs_are_stuck(status):
    events = working(quiet=3000) + [da.status(RUN, at(2000), status, "permission prompt")]
    assert stuck_of(events) == []


def test_the_failure_rule_is_five_in_a_row():
    """B4 defaults (user, 2026-11-18): 3 fired on ordinary debugging (review R4), so 5; the demo's failing run has 5."""
    assert stuck.TOOL_FAILURES_IN_A_ROW == 5


@pytest.mark.parametrize("n,listed", [(3, False), (stuck.TOOL_FAILURES_IN_A_ROW - 1, False),
                                      (stuck.TOOL_FAILURES_IN_A_ROW, True), (stuck.TOOL_FAILURES_IN_A_ROW + 2, True)])
def test_the_same_tool_failing_five_times_in_a_row(n, listed):
    events = working(quiet=300)
    for i in range(n):
        events += fails(RUN, 100 - 10 * i)
    found = stuck_of(events)
    assert found == ([stuck.Stuck(RUN, "tool_failures", at(100), n, "Bash")] if listed else [])


@pytest.mark.parametrize("breaker", ["other_tool", "success", "turn_end", "user_prompt", "interrupted", "denied"])
def test_a_tool_streak_is_broken(breaker):
    events = working(quiet=300)
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW - 2):  # with the one at 90 s: one short of the rule; each case below adds
        # its breaker (and for most a failure at 80 s, which would make exactly the rule's count without the breaker)
        events += fails(RUN, 200 - 10 * i)
    events += fails(RUN, 90)
    control = events + fails(RUN, 80) + fails(RUN, 70)  # the same streak, unbroken: listed (so the test is not vacuous)
    assert [s.rule for s in stuck_of(control)] == ["tool_failures"]
    if breaker == "other_tool":
        events += fails(RUN, 80, "Read") + fails(RUN, 70)
    elif breaker == "success":
        events += fails(RUN, 80) + fails(RUN, 70, ok=True)
    elif breaker == "turn_end":
        events += fails(RUN, 80) + [da.turn_ended(RUN, at(70)), da.status(RUN, at(65), "working")]
    elif breaker == "user_prompt":
        events += fails(RUN, 80) + [da.prompted(RUN, at(70), "user"), da.status(RUN, at(65), "working")]
    elif breaker == "interrupted":
        events += fails(RUN, 80, interrupted=True, error_kind="interrupted")
    else:
        events += fails(RUN, 80, error_kind="denied")  # fix round L2: the user (or a rule) said no: not a failure
    assert [s for s in stuck_of(events) if s.rule == "tool_failures"] == []


def test_denied_results_are_never_a_failure_streak():
    events = working(quiet=300)
    for i in range(5):
        events += fails(RUN, 100 - 10 * i, error_kind="denied")
    assert stuck_of(events) == []
    assert not any(failed for _ts, _name, failed in rows_of(events)[RUN].turn.results)


def test_a_streak_longer_than_the_bound_keeps_its_first_failure_as_the_anchor():
    """Fix round L6: the alert id anchors on the streak's first failure, which trimming must not move."""
    n = pj.B4_MAX_RESULTS + 8
    events = working(quiet=600) + fails(RUN, 590, ok=True)
    for i in range(n):
        events += fails(RUN, 500 - 10 * i)
    [item] = stuck_of(events)
    assert (item.rule, item.since, item.count, item.tool) == ("tool_failures", at(500), n, "Bash")
    assert len(rows_of(events)[RUN].turn.results) == pj.B4_MAX_RESULTS
    # a success inside the dropped part ends the dropped streak there
    mixed = working(quiet=600) + fails(RUN, 590) + fails(RUN, 585, ok=True)
    for i in range(n):
        mixed += fails(RUN, 500 - 10 * i)
    assert [(s.since, s.count) for s in stuck_of(mixed)] == [(at(500), n)]
    # another tool's failures right before the kept part do not join it
    other = working(quiet=600) + fails(RUN, 590, ok=True)
    for i in range(8):
        other += fails(RUN, 580 - 5 * i, "Read")
    for i in range(pj.B4_MAX_RESULTS):
        other += fails(RUN, 500 - 10 * i)
    assert [(s.since, s.count, s.tool) for s in stuck_of(other)] == [(at(500), pj.B4_MAX_RESULTS, "Bash")]


def _retries(run, start, n, spread, *, parent=None):
    step = spread / max(1, n - 1)
    return [da.api_retry(run, at(start - i * step), i + 1, parent=parent) for i in range(n)]


@pytest.mark.parametrize("n,spread,listed", [(stuck.API_RETRIES - 1, 60, False), (stuck.API_RETRIES, 60, True),
                                             (stuck.API_RETRIES, stuck.API_RETRY_WINDOW_S, True),
                                             (stuck.API_RETRIES, stuck.API_RETRY_WINDOW_S + 1, False)])
def test_five_api_retries_within_5_minutes(n, spread, listed):
    events = working(quiet=30) + [da.usage(RUN, at(500), 1)] + _retries(RUN, 400, n, spread)
    found = stuck_of(events)
    assert found == ([stuck.Stuck(RUN, "api_retries", at(400), n)] if listed else [])


def test_a_retry_burst_longer_than_the_bound_keeps_its_first_retry_as_the_anchor():
    n = pj.B4_MAX_RETRIES + 10
    events = working(quiet=30) + [da.usage(RUN, at(600), 1)] + _retries(RUN, 500, n, 400)
    [item] = stuck_of(events)
    assert (item.rule, item.since, item.count) == ("api_retries", at(500), n)
    assert len(rows_of(events)[RUN].turn.retries) == pj.B4_MAX_RETRIES
    assert stuck_of(list(reversed(events))) == [item]
    # progress ends the burst; the next burst anchors on its own first retry
    events += [da.usage(RUN, at(90), 2)] + _retries(RUN, 80, 5, 40)
    assert [(s.since, s.count) for s in stuck_of(events)] == [(at(80), 5)]


def test_progress_after_the_retries_and_fatal_errors_break_the_burst():
    events = working(quiet=30) + _retries(RUN, 400, 5, 60) + [da.usage(RUN, at(100), 2)]
    assert stuck_of(events) == []
    fatal = working(quiet=30) + [da.api_retry(RUN, at(400 - i), i + 1, fatal=True) for i in range(5)]
    assert stuck_of(fatal) == []


def test_a_subagents_finding_is_listed_on_its_top_level_run():
    events = working(quiet=30) + [da.started(SUB, at(1000), parent=RUN, link="subagent"),
                                  da.status(SUB, at(500), "working")]
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        events += fails(SUB, 100 - 10 * i, parent=RUN)
    assert [(s.run_id, s.rule) for s in stuck_of(events)] == [(RUN, "tool_failures")]
    events.append(da.status(RUN, at(10), "waiting_approval", "permission prompt"))
    assert stuck_of(events) == []  # the top-level run is on the attention list: not stuck too


def test_a_quiet_subagent_is_never_listed_on_its_own():
    events = working(quiet=30) + [da.started(SUB, at(3000), parent=RUN, link="subagent"),
                                  da.status(SUB, at(900), "working")]
    assert stuck_of(events) == []  # the orchestrator works; its subagent is not a row of its own


@pytest.mark.parametrize("parent", ["idle", "waiting_input", "idle_fresh"])
def test_a_working_subagents_old_failures_never_flag_a_parent_that_is_not_working(parent):
    """Fix round M1: the parent finished hours ago and its subagent's row still says working with 3 failures 8 h old:
    no stuck flag, and the parent stays "your turn" (or on the attention list while it waits)."""
    hours = 8 * 3600 if parent != "idle_fresh" else 300  # idle_fresh: the failures are recent, the parent idle
    events = [da.started(RUN, at(hours + 600), project=VEGA), da.status(RUN, at(hours + 500), "working"),
              da.started(SUB, at(hours + 400), parent=RUN, link="subagent"), da.status(SUB, at(hours + 300), "working")]
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        events += fails(SUB, hours - 10 * i, parent=RUN)
    events += [da.usage(RUN, at(200), 9200), da.turn_ended(RUN, at(120))]
    if parent != "waiting_input":
        events.append(da.status(RUN, at(110), "idle"))
        assert stuck_of(events) == []
        assert [t.ended_at for t in turns_of(events)] == [at(120)]
    else:
        events.append(da.status(RUN, at(110), "waiting_input", "input needed"))
        assert stuck_of(events) == []


def test_a_subagents_old_failures_are_dropped_even_while_the_parent_works():
    events = working(quiet=30) + [da.started(SUB, at(3000), parent=RUN, link="subagent"),
                                  da.status(SUB, at(2900), "working")]
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        events += fails(SUB, 2000 - 10 * i, parent=RUN)  # 33 minutes ago: the subagent has been quiet since
    assert stuck_of(events) == []
    fresh = working(quiet=30) + [da.started(SUB, at(3000), parent=RUN, link="subagent"),
                                 da.status(SUB, at(2900), "working")]
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        fresh += fails(SUB, stuck.NO_ACTIVITY_S - 10 * i - 1, parent=RUN)  # within the 10 minutes: rolled up
    assert [(s.run_id, s.rule) for s in stuck_of(fresh)] == [(RUN, "tool_failures")]


def test_a_waiting_subagents_failures_are_not_stuck():
    events = working(quiet=30) + [da.started(SUB, at(1000), parent=RUN, link="subagent")]
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        events += fails(SUB, 100 - 10 * i, parent=RUN)
    events.append(da.status(SUB, at(20), "waiting_approval", "permission prompt"))
    assert stuck_of(events) == []


def test_a_result_that_comes_before_its_start_still_names_its_tool():
    events = working(quiet=30)
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        started, ended = fails(RUN, 100 - 10 * i)
        events += [ended, started]  # (hooks are timed on receipt: a result can be stored first)
    assert stuck_of(events) == [stuck.Stuck(RUN, "tool_failures", at(100), stuck.TOOL_FAILURES_IN_A_ROW, "Bash")]


def test_a_replaced_tool_result_counts_once():
    events = working(quiet=30) + fails(RUN, 100)
    tool_id = f"toolu_{RUN[:8]}1000"
    events.append(da._event("tool.ended", kind="claude-code", key=f"copy-{tool_id}", ts=at(95), run=RUN,
                            data={"tool_use_id": tool_id, "ok": False, "error_kind": "failed"},
                            source="claude.transcript"))  # a second copy of the same result
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW - 2):
        events += fails(RUN, 90 - 10 * i)
    assert stuck_of(events) == []  # one failure short of the rule, the copy not counted
    assert len(rows_of(events)[RUN].turn.results) == stuck.TOOL_FAILURES_IN_A_ROW - 1


@pytest.mark.parametrize("swap", [False, True])
def test_the_first_rule_wins_whatever_order_the_subagents_come_in(swap):
    other_sub = da.run_id("claude-code", 41, "agentb5")
    first, second = (other_sub, SUB) if swap else (SUB, other_sub)
    events = working(quiet=30) + [da.started(SUB, at(1000), parent=RUN, link="subagent"),
                                  da.status(SUB, at(900), "working"),
                                  da.started(other_sub, at(1000), parent=RUN, link="subagent"),
                                  da.status(other_sub, at(900), "working")]
    events += _retries(first, 100, 5, 60, parent=RUN)  # one subagent: api_retries
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        events += fails(second, 400 - 10 * i, parent=RUN)  # the other: tool_failures (earlier)
    assert [(s.run_id, s.rule) for s in stuck_of(events)] == [(RUN, "api_retries")]


def test_the_first_rule_wins_and_the_longest_stuck_comes_first():
    events = working(quiet=30)
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        events += fails(RUN, 400 - 10 * i)
    events += _retries(RUN, 100, 5, 60)  # after the failures (a tool result is progress: retries before it are over)
    events += working(OTHER, quiet=2000)
    assert [(s.run_id, s.rule) for s in stuck_of(events)] == [(OTHER, "no_activity"), (RUN, "api_retries")]


# --- the attention answer: lists, alerts, masking ------------------------------------------------------------------------------
def test_the_attention_answer_has_your_turn_and_stuck_with_their_alerts(store):
    store.append(finished(RUN) + [da.info(RUN, at(3000), da.demo_desktop_id(41))] + working(OTHER, quiet=900,
                                                                                            project=da.DEMO_HASHES[0]))
    body = answer(store)
    [turn], [stuck_item] = body["your_turn"], body["stuck"]
    assert body["count"] == len(body["items"]) + 1  # B4 defaults: the stuck row counts, the finished one does not
    assert turn["run_id"] == RUN and turn["ended_at"] == at(120) and turn["seconds"] == 120.0
    assert turn["project"] == "DemoProject Vega" and turn["approximate"] is False
    assert turn["actions"] == [{"id": "mark-seen", "run_id": RUN, "turn_ended_at": at(120)},
                               {"id": "open-session", "desktop_id": da.demo_desktop_id(41)}]
    assert (stuck_item["run_id"], stuck_item["rule"], stuck_item["count"], stuck_item["tool"]) == \
        (OTHER, "no_activity", 900, None)
    kinds = {a["kind"]: a for a in body["alerts"]}
    assert kinds["finished"]["alert_id"] == alerts.alert_id(RUN, at(120), "finished")
    assert kinds["finished"]["actions"] == turn["actions"]
    assert kinds["stuck"]["alert_id"] == alerts.alert_id(OTHER, at(900), "stuck:no_activity")
    assert set(kinds["stuck"]) == {"alert_id", "run_id", "kind", "raised_at", "project", "actions"}
    assert stuck_item["actions"] == [] and kinds["stuck"]["actions"] == []  # no mark-seen (no desktop id here)


def test_the_count_is_what_needs_you_plus_what_may_be_stuck_never_a_finished_turn(store):
    """B4 defaults (user, 2026-11-18): the badge and the card header count "needs you" and "may be stuck" only."""
    waiting = da.run_id("claude-code", 44)
    store.append(finished(RUN) + finished(VEGA_RUN))
    body = answer(store)
    assert len(body["your_turn"]) == 2 and body["items"] == [] and body["count"] == 0  # listed, alerted, not counted
    assert sum(a["kind"] == "finished" for a in body["alerts"]) == 2
    store.append(working(OTHER, quiet=900, project=da.DEMO_HASHES[0])
                 + working(waiting, quiet=60) + [da.status(waiting, at(30), "waiting_approval", "permission prompt")])
    body = answer(store)
    assert (len(body["items"]), len(body["stuck"]), len(body["your_turn"])) == (1, 1, 2)
    assert body["count"] == 2


def test_the_answer_keeps_the_newest_alerts_when_there_are_too_many(store, monkeypatch):
    """Fix round L7: the bound drops the OLDEST alerts; the list stays oldest first."""
    runs = [da.run_id("claude-code", 600 + i) for i in range(6)]
    store.append([e for i, run in enumerate(runs) for e in finished(run, end=600 - 60 * i)])
    every = answer(store)["alerts"]
    assert len(every) == 6
    monkeypatch.setattr(alerts, "MAX_ALERTS", 4)
    kept = answer(store)["alerts"]
    assert [a["run_id"] for a in kept] == runs[2:]  # the four newest ends
    assert [a["raised_at"] for a in kept] == sorted(a["raised_at"] for a in kept)


def test_a_flood_of_newer_your_turn_alerts_never_pushes_an_older_approval_out(store, monkeypatch):
    """b9b second review V2: the final cut merged the A4 alerts with B4's and kept the newest MAX_ALERTS, so newer
    "your turn" (or forged idle) alerts pushed an older approval out, undoing S1. Approvals come first now."""
    waiting = da.run_id("claude-code", 700)
    store.append(working(waiting, quiet=900) + [da.status(waiting, at(890), "waiting_approval", "permission prompt")])
    runs = [da.run_id("claude-code", 710 + i) for i in range(6)]
    store.append([e for i, run in enumerate(runs) for e in finished(run, end=600 - 60 * i)])  # all after the approval
    monkeypatch.setattr(alerts, "MAX_ALERTS", 4)
    kept = answer(store)["alerts"]
    assert [a["kind"] for a in kept].count("approval") == 1 and len(kept) == 4
    assert [a["run_id"] for a in kept if a["kind"] == "finished"] == runs[3:]  # then the newest of the rest
    assert [a["raised_at"] for a in kept] == sorted(a["raised_at"] for a in kept)


def test_a_stuck_run_is_not_also_your_turn(store):
    # the registry last said working (before the end), a machine prompt followed, then nothing for 18 minutes
    store.append([da.started(RUN, at(3600), project=VEGA), da.status(RUN, at(1300), "working"),
                  da.usage(RUN, at(1230), 5), da.turn_ended(RUN, at(1200)), da.prompted(RUN, at(1100), "system")])
    rows = rows_of([e for _s, e in store.events(limit=100)])
    assert your_turn.your_turn(rows, NOW) and stuck.stuck_runs(rows, NOW)  # both projections name it
    body = answer(store)
    assert [s["run_id"] for s in body["stuck"]] == [RUN] and body["your_turn"] == []


def test_the_ids_are_stable_across_a_rebuild_and_a_new_turn_gets_a_new_one(tmp_path):
    events = finished(RUN)
    ids = []
    for name in ("a", "b"):  # two stores, two views: a rebuild from seq 0, in another order
        s = Store(tmp_path / f"{name}.sqlite3", Salt.fixed())
        s.append(events if name == "a" else list(reversed(events)))
        ids.append([a["alert_id"] for a in answer(s)["alerts"] if a["kind"] == "finished"])
        s.close()
    assert ids[0] == ids[1] and len(ids[0]) == 1
    later = finished(RUN, end=120) + [da.prompted(RUN, at(100), "user"), da.usage(RUN, at(80), 77),
                                      da.turn_ended(RUN, at(30))]
    assert alerts.finished_alert(RUN, at(30)).alert_id != ids[0][0]
    assert [t.ended_at for t in turns_of(later)] == [at(30)]


def test_50_turn_ends_in_one_second_give_50_unique_stable_ids():
    runs = [da.run_id("claude-code", 500 + i) for i in range(50)]
    events = [e for i, run in enumerate(runs) for e in finished(run, end=60 + i / 50)]
    first = {t.run_id: alerts.finished_alert(t.run_id, t.ended_at).alert_id for t in turns_of(events)}
    again = {t.run_id: alerts.finished_alert(t.run_id, t.ended_at).alert_id for t in turns_of(list(reversed(events)))}
    assert len(first) == 50 and len(set(first.values())) == 50 and first == again


@pytest.mark.parametrize("level", ["off", "semi", "full"])
def test_names_are_masked_per_level(store, level):
    tool_run = da.run_id("claude-code", 44)
    store.append(finished(RUN) + [da.info(RUN, at(3000), da.demo_desktop_id(41))]
                 + working(tool_run, quiet=30, project=da.DEMO_HASHES[0]))
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        store.append(fails(tool_run, 100 - 10 * i))
    body = answer(store, level)
    text = json.dumps({k: body[k] for k in ("your_turn", "stuck", "alerts")})
    [turn], [stuck_item] = body["your_turn"], body["stuck"]
    if level == "off":
        assert "DemoProject Vega" in text and turn["desktop_id"] and stuck_item["tool"] == "Bash"
    else:
        assert not any(name in text for name in da.DEMO_PRIVATE)
        assert turn["project_masked"] is True
    if level == "full":
        assert turn["model"] is None and turn["desktop_id"] is None and stuck_item["tool"] is None
        assert [a["id"] for a in turn["actions"]] == ["mark-seen"]


def test_an_mcp_tool_is_never_named(store):
    mcp = "h:" + "c" * 16  # MCP tools are stored as a salted hash
    store.append(working(quiet=30))
    for i in range(stuck.TOOL_FAILURES_IN_A_ROW):
        store.append(fails(RUN, 100 - 10 * i, tool=mcp))
    [item] = answer(store)["stuck"]
    assert item["rule"] == "tool_failures" and item["tool"] is None


def test_seen_in_the_settings_hides_the_row_and_its_alert(store):
    store.append(finished(RUN))
    seen = st.with_seen(da.demo_settings(), RUN, at(120), now=NOW)
    body = answer(store, settings=seen)
    assert body["your_turn"] == [] and not [a for a in body["alerts"] if a["kind"] == "finished"]


# --- the seen marks: the collector writes them, bounded and validated -----------------------------------------------------------
def test_a_seen_mark_round_trips_through_the_file(tmp_path):
    path = tmp_path / st.SETTINGS_FILE
    marked = st.with_seen(st.DEFAULTS, RUN, at(120), now=NOW)
    st.save(path, marked)
    loaded = st.load(path)
    assert loaded.seen == ((RUN, at(120)),) and loaded.seen_map() == {RUN: at(120)}
    assert st.with_seen(marked, RUN, at(30), now=NOW).seen == ((RUN, at(30)),)  # moved, not added


def test_marks_are_bounded_and_the_oldest_goes():
    settings = st.DEFAULTS
    runs = [str(uuid.UUID(int=i + 1)) for i in range(st.MAX_SEEN + 5)]
    for run in runs:
        settings = st.with_seen(settings, run, at(60), now=NOW)
    assert len(settings.seen) == st.MAX_SEEN and settings.seen[0][0] == runs[5]
    assert len(st.seen_bytes(settings.seen)) < st.SEEN_MAX_BYTES


@pytest.mark.parametrize("run_id,ts", [("not-a-uuid", "2026-11-17T08:58:00.000Z"), (RUN, "yesterday"), (RUN, 5),
                                       (None, "2026-11-17T08:58:00.000Z"), (RUN, "2026-11-17T09:01:01.000Z"),
                                       (RUN, "2026-13-45T99:99:99.000Z"), (RUN, "2026-02-30T10:00:00.000Z")])
def test_a_bad_impossible_or_future_mark_is_refused(run_id, ts):
    with pytest.raises(st.ShapeError):  # a ShapeError: the collector answers 400, never 500 (fix round L3)
        st.apply_change(st.DEFAULTS, {"run_id": run_id, "turn_ended_at": ts}, now=NOW)


def test_a_mark_up_to_a_minute_ahead_is_taken():
    assert st.SEEN_FUTURE_S == 60.0
    assert st.apply_change(st.DEFAULTS, {"run_id": RUN, "turn_ended_at": "2026-11-17T09:01:00.000Z"}, now=NOW).seen


def _seen_file(tmp_path, doc) -> "Path":
    path = tmp_path / st.SEEN_FILE
    path.write_text(json.dumps(doc) if not isinstance(doc, str) else doc, encoding="utf-8")
    return path


def test_bad_entries_in_the_seen_file_are_dropped_one_by_one(tmp_path):
    good = [OTHER, at(5)]
    doc = {"version": 1, "seen": [[RUN], [RUN, "x"], [RUN, "2026-13-45T99:99:99.000Z"], ["not-a-uuid", at(1)], 7,
                                  [RUN, at(2)], good, [RUN, at(1)], [SUB, "2026-02-30T10:00:00.000Z"], [VEGA_RUN, "x"]]}
    marks = st.load_seen(_seen_file(tmp_path, doc), check=lambda p: None)
    assert marks == ((OTHER, at(5)), (RUN, at(1)))  # the bad ones dropped; one per run, the last wins
    many = {"version": 1, "seen": [[str(uuid.UUID(int=i + 1)), at(1)] for i in range(st.MAX_SEEN + 7)]}
    kept = st.load_seen(_seen_file(tmp_path, many), check=lambda p: None)
    assert len(kept) == st.MAX_SEEN and kept[0][0] == str(uuid.UUID(int=8))  # the newest MAX_SEEN


@pytest.mark.parametrize("doc", ["not json", {"version": 2, "seen": [[RUN, "2026-11-17T08:58:00.000Z"]]},
                                 {"version": True, "seen": [[RUN, "2026-11-17T08:58:00.000Z"]]}, [1, 2],
                                 {"version": 1, "seen": "x"}])
def test_a_broken_seen_file_means_no_marks_and_never_an_error(tmp_path, doc):
    assert st.load_seen(_seen_file(tmp_path, doc), check=lambda p: None) == ()


def test_a_broken_seen_file_never_costs_the_settings(tmp_path):
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.with_label(st.DEFAULTS, VEGA, "Vega"), harden=lambda p: None, check=lambda p: None)
    _seen_file(tmp_path, "{broken")
    loaded = st.load(path, check=lambda p: None)
    assert loaded.status == "file" and loaded.labels == {VEGA: "Vega"} and loaded.seen == ()


def test_an_older_reader_still_accepts_the_settings_file_after_a_mark(tmp_path):
    """Fix round L4: a collector from before B4 refuses any unknown key in agents-settings.json. The marks go to their
    own file, so the settings file keeps exactly the A3c keys."""
    path = tmp_path / st.SETTINGS_FILE
    marked = st.with_seen(st.with_label(st.DEFAULTS, VEGA, "Vega"), RUN, at(120), now=NOW)
    st.save(path, marked, harden=lambda p: None, check=lambda p: None)
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert set(doc) <= {"version", "labels", "titles", "hidden"}  # A3c's KEYS, what the older validate accepts
    assert st.validate(doc).labels == {VEGA: "Vega"}
    assert json.loads((tmp_path / st.SEEN_FILE).read_text(encoding="utf-8")) == {"version": 1, "seen": [[RUN, at(120)]]}
    assert st.load(path, check=lambda p: None).seen == ((RUN, at(120)),)
    # and no seen file is written before the first mark
    other = tmp_path / "other"
    other.mkdir()
    st.save(other / st.SETTINGS_FILE, st.DEFAULTS, harden=lambda p: None, check=lambda p: None)
    assert not (other / st.SEEN_FILE).exists()


def test_the_other_changes_keep_the_marks():
    marked = st.with_seen(da.demo_settings(), RUN, at(120), now=NOW)
    for body in ({"titles": False}, {"project_hash": VEGA, "label": "New"}, {"project_hash": VEGA, "hidden": True}):
        assert st.apply_change(marked, body).seen == marked.seen
    assert st.without_names(marked).seen == marked.seen


def test_the_collector_writes_a_seen_mark(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    path = tmp_path / st.SETTINGS_FILE
    c = collector.Collector(s, {}, settings_path=path, settings=st.DEFAULTS)
    with c.store:
        ended_at = to_ts(datetime.now(timezone.utc) - timedelta(seconds=60))
        status, body = c._settings_command({"run_id": RUN, "turn_ended_at": ended_at})
        assert status == 200 and body["ok"] is True
        assert st.load(path).seen == ((RUN, ended_at),)
        assert c._settings_command({"run_id": RUN, "turn_ended_at": "2099-01-01T00:00:00.000Z"})[0] == 400
    assert RUN not in caplog.text and ended_at not in caplog.text  # counts only in the log


def test_the_server_forwards_a_seen_change_and_refuses_a_bad_shape(tmp_path):
    import test_agents_a3b as a3b
    (tmp_path / "agents").mkdir()
    fake = a3b.FakeCollector()
    app, _ = a3b.app_for(tmp_path, collector=fake)
    with TestClient(app) as client:
        ok = a3b.signed(client, "POST", "/api/agents/settings", {"run_id": RUN, "turn_ended_at": at(60)})
        assert ok.status_code == 200 and ok.verified
        for bad in ({"run_id": RUN}, {"run_id": 5, "turn_ended_at": at(60)},
                    {"run_id": RUN, "turn_ended_at": at(60), "titles": True}):
            assert a3b.signed(client, "POST", "/api/agents/settings", bad).status_code == 400
    assert fake.changes == [{"run_id": RUN, "turn_ended_at": at(60)}]


def test_a_restart_cannot_bring_a_seen_item_back(tmp_path):
    """Seen lives in the settings file (the collector's), not in the browser: a new view (a restart, a reload, a rebuild)
    reads the same mark and the alert id it would raise is the one already handled."""
    path = tmp_path / st.SETTINGS_FILE
    st.save(path, st.with_seen(da.demo_settings(), RUN, at(120), now=NOW))
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    s.append(finished(RUN))
    for _ in range(2):
        view = view_of(s.path, load_agents_settings=lambda: st.load(path))
        assert api.attention(view, "off", NOW)["your_turn"] == []
    s.close()


# --- the planted-content proof ---------------------------------------------------------------------------------------------------
def test_planted_prompt_title_ids_and_a_secret_reach_no_store_log_alert_or_answer(h, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    planted = {"prompt": "CANARY-B4-PROMPT sk" + "-ant-api03-BBBBBBBBBBBBBBBBBBBBBBBB", "session_title": "CANARY-B4-TITLE",
               "prompt_id": "CANARY-B4-PROMPT-ID", "title": "CANARY-B4-T", "scratchpad_dir": "C:/CANARY-B4-DIR",
               "source": "CANARY-B4-SOURCE"}
    h.hook(a5.payload("PreToolUse", tool_use_id="toolu_b4plant"))
    h.hook(a5.payload("Stop"))
    h.pump()
    h.hook(a5.payload("UserPromptSubmit", **planted))
    h.hook(a5.payload("UserPromptSubmit", a5.SESSION_UNKNOWN, **planted))
    h.pump()
    h.hook(a5.payload("Stop"))
    h.pump()
    now = datetime.now(timezone.utc)
    view = view_of(h.store.path, clock=lambda: now)
    served = json.dumps([api.attention(view, level, now) for level in ("off", "semi", "full")])
    out = capsys.readouterr()
    for where, text in {"store": a5.raw_store_text(h.tmp) + json.dumps(h.events()), "logs": caplog.text,
                        "answer": served, "health": json.dumps(h.collector.health()),
                        "stdout": out.out + out.err}.items():
        assert a5.CANARY_WORD not in text and "sk-ant" not in text, f"planted content reached the {where}"
    assert {e["data"].get("source") for e in _prompts(h)} == {"other"}


# --- the alert kinds ---------------------------------------------------------------------------------------------------------
def test_the_new_alert_kinds_and_their_ids():
    assert alerts.KIND_ORDER[3:5] == ("finished", "stuck")  # after the A4 kinds (B7 appends "cost" after them)
    a = alerts.stuck_alert(RUN, "tool_failures", at(100))
    assert (a.kind, a.raised_at, a.alert_id) == ("stuck", at(100), alerts.alert_id(RUN, at(100), "stuck:tool_failures"))
    assert alerts.stuck_alert(RUN, "no_activity", at(100)).alert_id != a.alert_id


# --- the B0 measurement, rerun on synthetic data -----------------------------------------------------------------------------
@needs_spikes
def test_the_b0_measurement_splits_the_gaps_by_prompt_source(tmp_path, capsys):
    import importlib.util
    from helpers import ROOT
    spec = importlib.util.spec_from_file_location("s4_b0_measure", ROOT / "tools" / "spikes" / "s4_b0_measure.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    s = Store(tmp_path / "events.sqlite3", Salt.fixed())
    third, fourth = da.run_id("claude-code", 45), da.run_id("claude-code", 46)
    s.append(finished(RUN, end=600) + [da.prompted(RUN, at(500), "user"), da.usage(RUN, at(490), 1)]
             + finished(OTHER, end=600) + [da.prompted(OTHER, at(400), "sdk"), da.usage(OTHER, at(390), 2)]
             + finished(third, end=600) + [da.usage(third, at(300), 3)]
             + finished(fourth, end=600) + [da.prompted(fourth, at(500), None), da.usage(fourth, at(490), 4)])
    s.close()
    assert tool.main(["--store", str(tmp_path / "events.sqlite3")]) == 0
    out = capsys.readouterr().out
    assert "followed by a user prompt: n=2" in out  # a prompt without a source is the user's and "followed by a machine prompt: n=1" in out
    assert "followed by no prompt event (no hooks, or hooks off): n=1" in out
    assert RUN not in out and "DemoProject" not in out
    assert {"user_permanent", "user_reject", "user_abort"} <= tool.USER_SOURCES and "unknown" in tool.MAYBE_USER_SOURCES


# --- the demo server's B4 runs ------------------------------------------------------------------------------------------------
def test_the_demo_b4_runs_and_reset(tmp_path):
    path = da.populate_demo_store(tmp_path / "demo.sqlite3")
    c = da.DemoCollector(path)
    before = api.attention(view_of(path, load_agents_settings=c.load_settings, clock=None), "off",
                           datetime.now(timezone.utc))
    assert before["your_turn"] == [] and before["stuck"] == []  # the base demo: unchanged counts
    for kind in da.B4_KINDS:
        da.b4_raise(c, kind)
    now = datetime.now(timezone.utc)
    body = api.attention(view_of(path, load_agents_settings=c.load_settings, clock=lambda: now), "off", now)
    assert len(body["your_turn"]) == 1 and sorted(s["rule"] for s in body["stuck"]) == ["no_activity", "tool_failures"]
    assert body["count"] == before["count"] + 2  # the two stuck runs (B4 defaults: a finished one is not counted)
    turn = body["your_turn"][0]
    assert c.settings({"run_id": turn["run_id"], "turn_ended_at": turn["ended_at"]}).state == "ok"
    assert api.attention(view_of(path, load_agents_settings=c.load_settings, clock=lambda: now), "off",
                         now)["your_turn"] == []
    da.b4_reset(c)
    assert c.agent_settings.seen == () and c.raised == 0


class _NoTimer:
    """Stands in for threading.Timer: records the call, never starts a thread."""
    made: list = []

    def __init__(self, delay, fn, args=()):
        self.delay, self.fn, self.args, self.daemon = delay, fn, args, False
        _NoTimer.made.append(self)

    def start(self):
        pass


def test_the_demo_b4_routes_and_the_keep_alive(tmp_path, monkeypatch):
    import threading
    from fastapi import FastAPI
    _NoTimer.made = []
    monkeypatch.setattr(threading, "Timer", _NoTimer)
    path = da.populate_demo_store(tmp_path / "demo.sqlite3")
    c = da.DemoCollector(path)
    app = FastAPI()
    da.add_demo_routes(app, api.AgentsConfig(api.DEMO_KEY, path, c, demo=True))
    assert _NoTimer.made == []  # building the app starts no timer (a test that builds it leaves nothing behind)
    da.start_keep_alive(app)  # the demo server's main() does
    assert [(t.delay, t.fn, t.daemon) for t in _NoTimer.made] == [(da.KEEP_ALIVE_S, da.b4_keep_alive, True)]
    da.start_keep_alive(FastAPI())  # no demo stand-in: nothing
    assert len(_NoTimer.made) == 1
    with TestClient(app) as client:
        assert client.post("/api/demo/agents/raise-b4?kind=stuck").json() == {"ok": True, "added": 1}
        assert client.post("/api/demo/agents/raise-b4?kind=CANARY").json() == {"ok": True, "added": 1}  # -> finished
        assert c.raised == 2
        assert client.post("/api/demo/agents/reset-b4").json() == {"ok": True}
    assert c.raised == 0
    # the keep-alive: 30 minutes on, the demo's working runs are observed again, so they are still not stuck
    later = datetime.now(timezone.utc) + timedelta(minutes=30)
    quiet = api.attention(view_of(path, load_agents_settings=c.load_settings, clock=lambda: later), "off", later)
    assert {s["rule"] for s in quiet["stuck"]} == {"no_activity"}  # without it they would be
    c.now = lambda: later
    da.b4_keep_alive(c)
    body = api.attention(view_of(path, load_agents_settings=c.load_settings, clock=lambda: later), "off", later)
    assert body["stuck"] == [] and len(_NoTimer.made) == 2  # and it rescheduled itself
    s = Store(path, Salt.fixed())
    s.wipe()
    s.close()
    da.b4_keep_alive(c)  # an emptied store (the wipe spec) stays empty
    s = Store(path, Salt.fixed())
    assert s.count() == 0
    s.close()
    for extra in path.parent.glob("demo.sqlite3*"):
        extra.unlink()
    before = len(_NoTimer.made)
    da.b4_keep_alive(c)  # the store is gone (a test's temp folder): it stops
    assert len(_NoTimer.made) == before
