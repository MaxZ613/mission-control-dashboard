"""Stage 5.2 WN: a "waiting" notice keeps the helper's own work open (docs/briefs/s5-2-wn-waiting-notice.md).

Friction the user reported during D6 (CLAUDE.md §3, "friction becomes a test"): the Agents page showed the planner idle
with no helper while a worktree helper still ran its own planted-bug run. The helper had started the run in the
background (label "other"), ended its turn, and the parent got a completion notice saying the helper "is waiting on its
own background work"; ten minutes later BW/BC's grace closed the run anyway. Synthetic ids and times only (the shapes of
tests/test_background_work.py, test_bg_subagent_wait.py and test_finished_notice.py); no real transcript, store or
settings is opened. Covers:
  * the reported shape: the helper's open item, its idle row with background and its parent's helpers line stay up past
    the grace until the item's own end, in any order, chunked and after a refold;
  * the grace stays the safety net with no notice; a resume after the notice brings the grace back from its next turn
    end; a "finished" notice still closes; a notice that comes after the helper already did something of its own since
    the anchor voids nothing; the "waiting" times are bounded;
  * the classifier: the mutation tool and the spare-PC runner's waiting test commands are test runs with no scope, so
    the estimate never times them or learns from them; quick calls and detached starts stay other.
"""

import re
from pathlib import Path

import pytest
import test_background_work as bw
import test_bg_subagent_wait as bsw
import test_eta as te
import test_finished_notice as fn

from core.agents import family
from core.agents import projections as pj
from core.agents.adapters import claude_transcript as ct
from core.agents.store import to_ts
from tools import demo_agents as da

T, RUN, SUB, ago, at = bw.T, bw.RUN, bw.SUB, bw.ago, bsw.at
AGENT_ITEM = bsw.AGENT_ITEM  # the parent's background agent item for the helper (a1)
M1 = "h:9999999999999999"  # the helper's own background run (m1), label "other"
T0 = 2 * 3600 + 43 * 60  # the parent launched the helper this long before the helper started m1 (at T)
MIN = 60


# --- builders ------------------------------------------------------------------------------------------------------------
def reported(*extra, notice=True):
    """The reported shape. The parent P launches the helper S in the background at T - T0 and ends its turn. S works,
    starts its own run m1 (label other) at T, ends its turn 1 s later. 2 s after that P gets the completion
    (bg.ended, how notice) and the "waiting" notice; P answers the notice with a short turn (its activity keeps it from
    going stale over the hours this test spans). Then `extra`."""
    parent = [da.started(RUN, ago(T0 + 20)), da.prompted(RUN, ago(T0 + 15)), da.usage(RUN, ago(T0 + 10), 1),
              bw.bg("bg.started", AGENT_ITEM, T0, "agent"), da.turn_ended(RUN, ago(T0 - 10)),
              da.status(RUN, ago(T0 - 12), "idle")]
    helper = [da.started(SUB, ago(T0 - 5), parent=RUN, link="subagent"), da.usage(SUB, ago(T0 - 60), 2, parent=RUN),
              da.usage(SUB, ago(10), 3, parent=RUN), bw.bg("bg.started", M1, 0, "other", run=SUB, parent=RUN),
              da.ended(SUB, ago(-1), parent=RUN)]
    notices = [bsw.agent_end(-3)] + ([fn.notice_event(-3, "waiting")] if notice else [])
    answer = [da.usage(RUN, ago(-5), 2), da.turn_ended(RUN, ago(-8)), da.status(RUN, ago(-9), "idle")]
    return parent + helper + notices + answer + list(extra)


def judged(events, seconds):
    """(S's status, S's background, P's status, P's helpers count or None, S's closed items) at T + `seconds`."""
    now = at(seconds)
    tracker = pj.StatusTracker().feed(events)
    rows = tracker.snapshot(now, relevant_only=True)
    fam = family.family_of(RUN, rows, family.children_of(rows), tracker, now)
    sub = rows.get(SUB)
    return (sub.status if sub else None, sub.background if sub else None, rows[RUN].status,
            fam["helpers"] if fam else None, sub.bg_closed if sub else None)


def everywhere(events, seconds):
    """One feed, the reverse order, chunks of 3, and a refold of the helper and of its parent after a drop: the same."""
    whole = judged(events, seconds)
    assert judged(list(reversed(events)), seconds) == whole
    now = at(seconds)
    chunked = pj.StatusTracker()
    for i in range(0, len(events), 3):
        chunked.feed(events[i:i + 3])
    for run in (None, SUB, RUN):
        if run is not None:
            chunked.drop(run)
            chunked.feed([e for e in events if e["run_id"] == run])
        rows = chunked.snapshot(now, relevant_only=True)
        fam = family.family_of(RUN, rows, family.children_of(rows), chunked, now)
        assert (rows[SUB].status, rows[SUB].background, rows[RUN].status, fam["helpers"] if fam else None,
                rows[SUB].bg_closed) == whole
    return whole


# --- the reported shape --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("seconds", [15 * MIN, 59 * MIN, 5 * 3600])
def test_the_reported_shape_keeps_the_helper_and_its_parent_s_helpers_line_past_the_grace(seconds):
    """+15 min, +59 min and +5 h after m1 began: S is idle with background "other", P's family has one helper, and P
    is not ended (before WN, the 600 s grace closed m1 and the helpers line went away)."""
    assert everywhere(reported(), seconds) == ("idle", "other", "idle", 1, ())


def test_the_helper_s_own_end_closes_it_and_the_parent_s_family_goes():
    events = reported(bw.bg("bg.ended", M1, -40 * MIN, "other", run=SUB, parent=RUN))
    assert everywhere(reported(), 40 * MIN - 1) == ("idle", "other", "idle", 1, ())  # (the end not read yet)
    for seconds in (40 * MIN, 59 * MIN, 5 * 3600):
        status, background, parent, helpers, _closed = everywhere(events, seconds)
        assert (status, background, parent, helpers) == ("ended", None, "idle", None)
    tracker = pj.StatusTracker().feed(events)
    assert tracker.snapshot(at(40 * MIN))[SUB].bg_closed == ((ago(0), ago(-40 * MIN), "other"),)


def test_the_parent_row_is_judged_from_the_helper_s_open_work():
    """The parent's own row stays plain idle (its agent item ended at the completion); the helper's work shows on its
    parent through family_of only, as FE serves it."""
    rows = pj.StatusTracker().feed(reported()).snapshot(at(15 * MIN))
    assert (rows[RUN].status, rows[RUN].background) == ("idle", None)
    assert rows[SUB].bg_grace == "" and rows[SUB].bg_anchors == ()  # both anchors are voided by the notice


# --- the grace stays the safety net --------------------------------------------------------------------------------------
def test_without_the_notice_the_600_s_grace_still_closes_the_item():
    events = reported(notice=False)
    close = 3 + pj.COMPLETION_GRACE_S["other"]  # the newest anchor of the rest (the completion at T + 3 s) + the grace
    assert everywhere(events, close - 1) == ("idle", "other", "idle", 1, ())
    status, background, parent, helpers, closed = everywhere(events, close)
    assert (status, background, parent, helpers) == ("ended", None, "idle", None)
    assert closed == ((ago(0), to_ts(at(close)), "other"),)


def test_a_resume_after_the_notice_then_a_quiet_turn_end_restores_the_grace_from_that_turn_end():
    resumed = reported(da.usage(SUB, ago(-10 * MIN), 4, parent=RUN), da.ended(SUB, ago(-11 * MIN), parent=RUN))
    close = 11 * MIN + pj.COMPLETION_GRACE_S["other"]
    rows = pj.StatusTracker().feed(resumed).snapshot(at(12 * MIN))
    assert rows[SUB].bg_anchors == ((ago(-11 * MIN), ""),)  # the two old anchors stay voided; the new one counts
    assert everywhere(resumed, close - 1) == ("idle", "other", "idle", 1, ())
    status, background, _parent, helpers, closed = everywhere(resumed, close)
    assert (status, background, helpers, closed) == ("ended", None, None, ((ago(0), to_ts(at(close)), "other"),))


def test_a_new_waiting_notice_after_the_resumed_turn_end_voids_that_one_too():
    again = reported(da.usage(SUB, ago(-10 * MIN), 4, parent=RUN), da.ended(SUB, ago(-11 * MIN), parent=RUN),
                     fn.notice_event(-11 * MIN - 2, "waiting"))
    assert everywhere(again, 5 * 3600) == ("idle", "other", "idle", 1, ())


def test_a_finished_notice_after_the_waiting_one_still_closes_the_items_begun_before_it():
    done = reported(fn.notice_event(-20 * MIN, "finished"))
    assert everywhere(done, 20 * MIN - 1) == ("idle", "other", "idle", 1, ())
    status, background, _parent, helpers, closed = everywhere(done, 20 * MIN)
    assert (status, background, helpers, closed) == ("ended", None, None, ((ago(0), ago(-20 * MIN), "other"),))


def test_a_waiting_notice_after_the_helper_already_did_something_of_its_own_voids_nothing():
    """The anchor (S's turn end, and the completion) is followed by S's own doing at +11 min, after its grace ran out,
    and only then by a late "waiting" notice: that anchor is no longer the one the notice is about, so its grace
    closed the item at +10 min as before."""
    late = reported(da.usage(SUB, ago(-11 * MIN), 4, parent=RUN), fn.notice_event(-12 * MIN, "waiting"))
    late = [e for e in late if not (e["type"] == "bg.notice" and e["ts"] == ago(-3))]  # only the late notice
    close = 3 + pj.COMPLETION_GRACE_S["other"]
    rows = pj.StatusTracker().feed(late).snapshot(at(13 * MIN))
    assert rows[SUB].bg_closed == ((ago(0), to_ts(at(close)), "other"),)
    assert rows[SUB].background is None


def test_a_waiting_notice_before_the_anchor_voids_nothing():
    """A notice older than a turn end is about an earlier rest: the turn end's grace counts (the resume case's rule)."""
    early = [e for e in reported(notice=False) if e["type"] != "run.ended" or e["run_id"] != SUB]
    early += [fn.notice_event(-3, "waiting"), da.usage(SUB, ago(-60), 4, parent=RUN), da.ended(SUB, ago(-120),
                                                                                              parent=RUN)]
    close = 120 + pj.COMPLETION_GRACE_S["other"]
    rows = pj.StatusTracker().feed(early).snapshot(at(close))
    assert rows[SUB].bg_closed == ((ago(0), to_ts(at(close)), "other"),)


def test_a_test_item_is_held_the_same_way_and_its_estimate_start_stays():
    tests = [e if e["type"] != "bg.started" or e["data"].get("item") != M1 else
             bw.bg("bg.started", M1, 0, "tests", run=SUB, parent=RUN) for e in reported()]
    rows = pj.StatusTracker().feed(tests).snapshot(at(2 * 3600))  # past the tests grace (1 h) too
    assert (rows[SUB].status, rows[SUB].background, rows[SUB].bg_tests_since) == ("idle", "tests", ago(0))


def test_the_waiting_notices_kept_are_bounded(monkeypatch):
    monkeypatch.setattr(pj, "MAX_FINISHED", 3)
    tracker = pj.StatusTracker().feed([fn.notice_event(s, "waiting") for s in (500, 400, 300, 200, 100)])
    assert tracker._agent_waiting[SUB] == [ago(300), ago(200), ago(100)]
    monkeypatch.setattr(pj, "MAX_AGENT_ENDS", 2)
    others = [fn.notice_event(50 - i, "waiting", sub=da.run_id("claude-code", 4100, f"agent-{i}")) for i in range(3)]
    tracker.feed(others)
    assert len(tracker._agent_waiting) == 2 and SUB not in tracker._agent_waiting  # the oldest newest notice goes
    assert tracker._agent_finished == {}  # "waiting" never lands among the "finished" ones


def test_a_late_hook_turn_end_after_the_notice_is_voided_too():
    """(WN review 1) The SubagentStop hook's run.ended is stamped when the collector receives it, so on a loaded PC it can
    land after the parent's notice. With nothing of the helper's own between the notice and it, it is the same turn
    end, and voided like the transcript's: before the fix it timed a fresh grace and closed m1 at +10 min 5 s."""
    late = reported(da.ended(SUB, ago(-5), parent=RUN))
    for seconds in (11 * MIN, 59 * MIN, 5 * 3600):
        assert everywhere(late, seconds) == ("idle", "other", "idle", 1, ())


def test_a_waiting_notice_before_a_real_resume_and_its_turn_end_voids_nothing():
    """The other side of the same rule: doing of the helper's own between the notice and a later turn end makes that
    turn end a new rest, whose grace counts."""
    resumed = reported(da.usage(SUB, ago(-2 * MIN), 4, parent=RUN), da.ended(SUB, ago(-3 * MIN), parent=RUN))
    close = 3 * MIN + pj.COMPLETION_GRACE_S["other"]
    rows = pj.StatusTracker().feed(resumed).snapshot(at(close))
    assert rows[SUB].bg_closed == ((ago(0), to_ts(at(close)), "other"),)


def test_the_session_s_exit_still_closes_the_held_item_on_the_board_and_in_the_family():
    """The parent session exits at +30 min: its shells go with it, voided anchors or not (projection and family.py's
    re-judgement agree)."""
    events = reported(da.ended(RUN, ago(-30 * MIN)))
    tracker = pj.StatusTracker().feed(events)
    rows = tracker.snapshot(at(31 * MIN))
    assert (rows[SUB].status, rows[SUB].background) == ("ended", None)
    assert family.open_work(rows[SUB], tracker, at(31 * MIN)) == (None, None)
    assert rows[RUN].status == "ended"


def test_staleness_and_the_cap_still_close_the_held_item():
    """Past BG_CAP_S after m1 began (6 h, also the stale time), the held item is closed, so a lost end never shows."""
    stale = reported()
    rows = pj.StatusTracker().feed(stale).snapshot(at(pj.BG_CAP_S + 2))
    assert rows[SUB].background is None
    assert everywhere(stale, pj.BG_CAP_S - 60) == ("idle", "other", "idle", 1, ())  # (just before)


# --- the classifier: this repo's test scripts are test runs, never timed --------------------------------------------------
SCRIPT_TESTS = [
    "python tools/mutation_check.py --prefix wn: --jobs 4 --timeout 900 C:/scratch/mut -- tests/test_waiting_notice.py",
    '"C:\\Users\\someone\\.venv\\Scripts\\python.exe" tools\\mutation_check.py --prefix wn: C:/scratch/m',
    '& "C:\\venv\\python.exe" tools\\mutation_check.py --jobs 4 C:/s',
    "python -u tools/mutation_check.py C:/s",
    "MC_TEST_RECORD=0 python tools/mutation_check.py --full C:/s",
    "python -m tools.mutation_check --jobs 6 C:/s",
    "tools/mutation_check.py --jobs 2 C:/s",
    "timeout 3600 python tools/mutation_check.py C:/s",
    "uv run python tools/mutation_check.py C:/s",
    "python tools/mutation_check.py C:/s -- --list",  # (after --: pytest's words, not the tool's)
    'cmd /c "set MC_TEST_RECORD=0 && python tools\\mutation_check.py --prefix wn: C:/s"',
    "bash -c 'python tools/mutation_check.py C:/s tests/test_x.py'",
    # the spare PC: a run that waits there, and the call that waits for it
    "python tools/remote_tests.py pytest -- -n 6",
    "python tools/remote_tests.py mutants --shard 1/2 --jobs 4",
    "python tools/remote_tests.py --host spare mutants --timeout 120",
    "python tools/remote_tests.py --host=spare pytest",
    "python -m tools.remote_tests pytest",
    "./tools/remote_tests.py --root D:/x pytest",
    "python tools/remote_tests.py pytest -- --detach",  # (after --: pytest's words)
    "python tools/remote_tests.py fetch --wait",
    "python tools/remote_tests.py fetch --wait --tail 40 --save C:/s/m.json",
    "python tools/remote_tests.py --host spare fetch --wa",  # (argparse's unique prefix)
    "pytest -q; python tools/mutation_check.py C:/s",  # (a line with both: the script run is most of its time)
]
SCRIPT_OTHERS = [
    "python tools/remote_tests.py sync abc123",
    "python tools/remote_tests.py setup",
    "python tools/remote_tests.py status",
    "python tools/remote_tests.py fetch",
    "python tools/remote_tests.py fetch --tail 40",
    "python tools/remote_tests.py mutants --detach --shard 1/2",
    "python tools/remote_tests.py pytest --detach",
    "python tools/remote_tests.py --host spare pytest --det",  # (argparse's unique prefix of --detach)
    "python tools/remote_tests.py --host pytest status",  # (the host's value is not the command)
    "python tools/remote_tests.py",
    "python -m tools.remote_tests sync abc",
    "python tools/mutation_check.py --list",
    "python tools/mutation_check.py --check --prefix wn:",
    "python tools/mutation_check.py --ch --prefix wn:",
    "python tools/mutation_check.py --merge a.json b.json",
    "python tools/mutation_check.py --help",
    "python tools/mutation_check.py -h",
    "python tools/mutation_check_report.py",
    "python tools/check_mutation.py",
    "cat tools/mutation_check.py",
    "python -c \"import tools.mutation_check\"",
]


@pytest.mark.parametrize("command", SCRIPT_TESTS)
def test_this_repo_s_test_script_runs_are_tests_and_untimed(command):
    assert ct.classify_command(command) == "tests"
    assert ct.classify_scope(command) == ct.SCOPE_UNTIMED  # never "suite": a mutation or remote run is far longer


@pytest.mark.parametrize("command", SCRIPT_OTHERS)
def test_quick_or_non_test_uses_of_those_scripts_stay_other(command):
    assert ct.classify_command(command) == "other"


@pytest.mark.parametrize("command, scope", [
    ("pytest --doctest-modules tools/mutation_check.py", "focused"),  # (review 5: naming the file is no script run)
    ("pytest tests/test_remote_tests_rt.py", "focused"),
    ("pytest -q", "suite"),
    ("pnpm verify", "suite"),
])
def test_a_local_test_run_keeps_its_own_scope(command, scope):
    assert ct.classify_command(command) == "tests" and ct.classify_scope(command) == scope


def test_the_runner_s_options_and_commands_are_the_ones_its_parser_has():
    """(WN review 6) The classifier copies remote_tests.py's own options; this pins them to its parser."""
    import argparse

    from tools import remote_tests
    parser = remote_tests.build_parser()
    valued = {s for a in parser._actions if a.option_strings and a.nargs != 0 for s in a.option_strings}
    assert valued == set(ct.REMOTE_VALUE_OPTIONS)
    subs = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices
    assert ct.REMOTE_RUNS <= set(subs) and "fetch" in subs
    for name in ct.REMOTE_RUNS:
        assert "--detach" in subs[name]._option_string_actions
        assert not any(o.startswith("--d") and o != "--detach" for o in subs[name]._option_string_actions)
    assert [o for o in subs["fetch"]._option_string_actions if o.startswith("--w")] == ["--wait"]
    source = (Path(__file__).resolve().parents[1] / "tools" / "mutation_check.py").read_text(encoding="utf-8")
    mut = set(re.findall(r'parser\.add_argument\("(--?[a-z-]+)"', source)) | {"-h", "--help"}
    for flag, n in ct.MUTATION_QUICK_FLAGS:  # each quick flag is the tool's, and its prefix names no other option
        assert [o for o in mut if o.startswith(flag[:n])] == [flag]


def test_the_adapter_stores_a_script_run_as_tests_with_no_scope(tmp_path):
    bw.write_main(tmp_path, [bw.call(2, 2, bw.BASH_ID, command="python tools/mutation_check.py --prefix wn: C:/s"),
                             bw.launched(3, 3, bw.BASH_ID, bw.TASK), bw.end_turn(4, 4)])
    starts = bw.bg_events(bw.events_of(tmp_path), "bg.started")
    assert [e["data"] for e in starts] == [{"item": starts[0]["data"]["item"], "label": "tests", "untimed": True}]  # (5.2 SL: said outright)


def test_the_adapter_stores_a_detached_remote_start_as_other(tmp_path):
    bw.write_main(tmp_path, [bw.call(2, 2, bw.BASH_ID, command="python tools/remote_tests.py mutants --detach"),
                             bw.launched(3, 3, bw.BASH_ID, bw.TASK), bw.end_turn(4, 4)])
    starts = bw.bg_events(bw.events_of(tmp_path), "bg.started")
    assert [e["data"]["label"] for e in starts] == ["other"] and "scope" not in starts[0]["data"]


def test_an_untimed_scope_survives_the_cursor_and_a_planted_scope_does_not():
    assert ct._bg_calls({"h:0123456789abcdef": ["2026-11-30T10:00:00.000Z", ct.SCOPE_UNTIMED]}) == \
        {"h:0123456789abcdef": ["2026-11-30T10:00:00.000Z", ct.SCOPE_UNTIMED]}
    assert ct._bg_calls({"h:0123456789abcdef": ["2026-11-30T10:00:00.000Z", "hours"]}) == {}


# --- the estimate: what it learns from ------------------------------------------------------------------------------------
def test_a_script_run_gets_no_estimate_and_never_enters_the_suite_history():
    """A local suite's estimate rests on local suites only. An open script run (no scope) gets none, and a finished
    one, hours long, adds nothing to the history a later local suite is timed from."""
    history = te.past(6201, [600, 610, 620])
    assert te.eta_of(history + te.open_run(300)) is not None  # a local suite: timed from local suites
    script_open = history + te.open_run(300)[:-1] + [te.bg("bg.started", te.OPEN, 300, scope=None)]
    assert te.eta_of(script_open) is None
    long_run = da.run_id("claude-code", 6202)
    finished = [da.started(long_run, te.ago(30000), project=te.ATLAS),
                te.bg("bg.started", "h:6202000000000001", 29000, run=long_run, scope=None),
                te.bg("bg.ended", "h:6202000000000001", 29000 - 4 * 3600, run=long_run, how="notice")]
    assert te.tracker(history + finished).tests_history() == te.tracker(history).tests_history()
    assert te.eta_of(history + finished + te.open_run(300)) == te.eta_of(history + te.open_run(300))


def test_an_untimed_helper_run_counts_as_open_but_never_as_overdue():
    tests = [e if e["type"] != "bg.started" or e["data"].get("item") != M1 else
             bw.bg("bg.started", M1, 0, "tests", run=SUB, parent=RUN) for e in reported()]  # (no scope: untimed)
    now = at(3 * 3600)
    tracker = pj.StatusTracker().feed(tests)
    rows = tracker.snapshot(now, relevant_only=True)
    fam = family.family_of(RUN, rows, family.children_of(rows), tracker, now)
    assert (fam["helpers"], fam["tests_open"], fam["next_due"], fam["over"]) == (1, 1, None, False)


def test_the_adapter_version_says_the_labels_changed():
    assert ct.ADAPTER_VERSION == "1.17.0"
