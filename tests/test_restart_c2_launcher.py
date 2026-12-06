"""Stage 5.1 C2: the collector restart job through the real launcher (docs/briefs/s5-c2-collector-restart.md; plan 3.4).

C1a's harness (temp git repos, B7's fakes, the dashboard as the launch repo) with fake restart hooks: the autostart status,
this collector's pid and creation time, the restart task's run (C2b: the helper is started by its own task, after the
request file is written) and the collector's shutdown are recorded, never real. The
next collector's start is a NEW launcher over the same store folder, with the helper's result file in a temp folder.
Nothing real is started, scheduled, waited on or asked."""
import dataclasses
import functools
import json
import os
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from core.agents import agents_settings, api, channel, collector, launch_jobs, launcher, restart_helper as rh, schema
from core.agents.launch_jobs import Breakaway
from tests.test_agents_b7 import NOW, FakeJobs, by_type  # noqa: F401
from tests.test_agents_b8b import store_view
from tests.test_jobs_c1a_launcher import TOOLS, commit as job_commit, jh, start as job_start

pytestmark = pytest.mark.timeout(120)  # real git launches; each agent git call also checks the repo's config (SG): process starts on this PC sometimes stall

TASK = "MissionControl-Agents" "Collector-0123456789ab"
RESTART_TASK = "MissionControl-Agent" "sRestart-0123456789ab"  # C2b
PID, FT = 4242, 133_000_000_000_000_000
PORT = 8766


@dataclasses.dataclass
class Status:
    registered: bool | None = True
    current: bool | None = True
    error: str | None = None
    name: str = TASK
    logon_current: bool | None = True  # C2b: the logon task alone, and the restart task beside it
    restart_name: str | None = RESTART_TASK
    restart_current: bool | None = True


class Hooks:
    """Fake restart_helper.Hooks pieces with a record of every call, over a temp result folder."""

    def __init__(self, folder: Path, *, status=None, me=(PID, FT), start_error=None, run_code=0):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.status_value = status or Status()
        self.me_value = me
        self.start_error = start_error
        self.run_code = run_code
        self.started, self.shutdowns, self.events = [], [], []
        self.on_start = None

    def status(self):
        self.events.append("status")
        if isinstance(self.status_value, BaseException):
            raise self.status_value
        return self.status_value

    def me(self):
        return self.me_value

    def run_task(self):
        """C2b: the restart task's /Run: records the request file the launcher wrote just before (as the helper would
        find it), then answers the exit code."""
        self.events.append("start")
        if self.on_start is not None:
            self.on_start()
        if self.start_error is not None:
            raise self.start_error
        self.started.append(json.loads(self.request.read_text(encoding="ascii")))
        return self.run_code

    def shutdown(self):
        self.events.append("shutdown")
        self.shutdowns.append(1)

    @property
    def result(self) -> Path:
        return self.folder / rh.RESULT_FILE

    @property
    def request(self) -> Path:
        return self.folder / rh.REQUEST_FILE

    def hooks(self) -> rh.Hooks:
        return rh.Hooks(status=self.status, me=self.me, port=PORT, pythonw=Path("C:/Py/pythonw.exe"),
                        root=Path("C:/Dash"), result_path=self.result, request_path=self.request,
                        run_task=self.run_task, shutdown=self.shutdown,
                        take_result=functools.partial(rh.read_result, self.result))


def rh_harness(tmp_path, *, hooks=None, breakaway=None, **kw):
    jobs = FakeJobs(breakaway) if breakaway is not None else None
    h = jh(tmp_path, jobs=jobs, **kw) if jobs is not None else jh(tmp_path, **kw)
    fake = hooks or Hooks(tmp_path / "store")
    h.launcher.restart = fake.hooks()
    h.fake = fake
    return h


def prepare(h, **over):
    return h.launcher.prepare({"job_id": "restart-collector", "repo": h.repo_id, "params": {}, **over})


def commit(h, prepared):
    return h.launcher.commit({"launch_id": prepared["launch_id"], "nonce": prepared["nonce"],
                              "signature": h.proof(prepared)})


def handed(h):
    status, prepared = prepare(h)
    assert status == 200, prepared
    status, answer = commit(h, prepared)
    assert status == 200, answer
    return prepared, h.record(prepared["launch_id"])


def add_record(h, *, kind="script", status="running"):
    """A launch record as the launcher keeps it (for the counts a restart is refused on)."""
    launch_id = str(uuid.uuid4())
    session = str(uuid.uuid4())
    h.launcher._records[launch_id] = launcher.Record(
        launch_id=launch_id, run_id=schema.make_run_id("script" if kind == "script" else "claude-code", session),
        session_id=session, template_id="x", template_version="0" * 64, repo_id=h.repo_id, repo_path=str(h.work),
        worktree=str(h.tmp / f"wt-{launch_id}"), branch="b", base_commit="0" * 40, model="", permission_mode="",
        may_run_commands=True, max_turns=0, wall_s=7200, status=status, kind=kind,
        in_task_job=False)  # (C2b: spawned by this version outside a task's job; None would be a pre-C2b record)
    return launch_id


def next_collector(h, hooks=None):
    """The next collector's launcher: a new Launcher over the same store folder (its state file), with the hooks."""
    fresh = launcher.Launcher(h.launcher.folder, settings_path=h.settings_path, dashboard=h.work, git=launcher.GitRunner(),
                              jobs=FakeJobs(), cli=lambda: None, presence=h.presence, emit=h.events.extend,
                              hash_value=h.launcher.hash_value, wall=h.clock.wall, mono=h.clock.mono,
                              start=lambda fn: fn())
    fresh.restart = (hooks or h.fake).hooks()
    return fresh


def expected_request(h, written):
    """C2b: the request file's values: this collector's own, and the wall time of the hand-off."""
    return {"pid": PID, "created": FT, "task": TASK, "result": str(h.fake.result), "port": PORT,
            "written": float(written)}


# --- prepare: the summary --------------------------------------------------------------------------------------------------
def test_the_restart_prepare_says_what_will_happen_and_starts_nothing(tmp_path):
    h = rh_harness(tmp_path)
    status, prepared = prepare(h, privacy="off")
    assert status == 200 and api.SUMMARY_RX.fullmatch(prepared["summary"]) and prepared["presence"] is True
    lines = prepared["summary"].splitlines()
    assert lines[0].startswith("Job: Restart the collector (restart-collector), version ")
    assert ("What happens: the collector stops; its logon task starts it again; running agents keep going (they are "
            "picked up again); the result shows on this run (for example: Restarted: ok, 14 s)") in lines
    assert f"Logon task: {TASK} (registered and current)" in lines
    assert (f"Helper: started by its own task, {RESTART_TASK}, outside the collector's job (registered with autostart, "
            "on demand only); it never stops anything itself") in lines  # C2b
    assert (f"The task runs: {Path('C:/Py/pythonw.exe')} -E -s -S -m core.agents.restart_helper --from-request "
            "(no window)") in lines
    assert any(f"this collector's pid {PID} (started {rh.filetime_text(FT)}), the logon task, port {PORT}, the result "
               "file" in line and "refused when over 60 s old" in line for line in lines)
    assert f"Result file: {h.fake.result}" in lines and f"Request file: {h.fake.request}" in lines
    assert all(len(line) <= 300 for line in lines)
    assert any("Runs from: " in line and "not an export at the ref" in line for line in lines)
    assert not h.fake.started and not h.fake.shutdowns and h.fake.events == ["status"]
    record = h.launcher._pending[prepared["launch_id"]].record
    assert record.kind == "script" and record.restart == {"state": "starting"} and record.job is None


def test_paths_in_the_summary_are_named_by_variable_under_semi(tmp_path):
    h = rh_harness(tmp_path)
    local = os.environ["LOCALAPPDATA"]
    status, prepared = prepare(h, privacy="semi")
    assert status == 200
    if str(h.fake.result).lower().startswith(local.lower()):
        assert local.lower() not in prepared["summary"].lower() and "%LOCALAPPDATA%" in prepared["summary"]


def test_the_restart_takes_no_params(tmp_path):
    h = rh_harness(tmp_path)
    status, answer = prepare(h, params={"minutes": 5})
    assert (status, answer["error"]) == (400, "invalid params") and not h.launcher._pending


def test_without_hooks_the_restart_is_refused_with_a_sentence(tmp_path):
    h = rh_harness(tmp_path)
    h.launcher.restart = None
    status, answer = prepare(h)
    assert (status, answer["error"], answer["message"]) == (503, "restart unavailable", launcher.RESTART_UNAVAILABLE)
    assert api.LAUNCH_MESSAGE_RX.fullmatch(answer["message"])


def test_the_restart_needs_no_toolchain_and_takes_no_run_slot(tmp_path):
    h = rh_harness(tmp_path, toolchain=None, max_runs=1)
    add_record(h, kind="agent", status="running")  # a running claude launch fills the one slot
    status, prepared = prepare(h)
    assert status == 200
    assert commit(h, prepared)[0] == 200 and h.fake.started  # the commit takes no slot either


# --- prepare: the refusals ---------------------------------------------------------------------------------------------------
def test_one_kill_on_close_run_refuses_with_its_sentence(tmp_path):
    h = rh_harness(tmp_path)
    job_start(h, "soak", params={"minutes": 5})  # a real job run through the launcher (kill-on-close)
    status, answer = prepare(h)
    assert (status, answer["error"], answer["message"]) == (
        409, "runs would stop", "1 run would be stopped by a restart: wait for it to finish.")
    assert not h.launcher._pending and "status" not in h.fake.events


def test_several_runs_and_a_starting_launch_count_and_claude_runs_do_not(tmp_path):
    h = rh_harness(tmp_path)
    add_record(h, kind="script", status="running")
    add_record(h, kind="script", status="stopping")
    add_record(h, kind="agent", status="starting")  # its start thread dies with the collector
    add_record(h, kind="agent", status="running")  # re-adopted after the restart: fine
    add_record(h, kind="agent", status="stopping")
    add_record(h, kind="script", status="ended")
    status, answer = prepare(h)
    assert (status, answer["message"]) == (409, "3 runs would be stopped by a restart: wait for them to finish.")
    assert launcher.restart_blocked_text(2) == "2 runs would be stopped by a restart: wait for them to finish."


def test_running_claude_launches_alone_never_block_a_restart(tmp_path):
    h = rh_harness(tmp_path)
    for _ in range(3):
        add_record(h, kind="agent", status="running")
    assert prepare(h)[0] == 200


@pytest.mark.parametrize("status", [Status(registered=False), Status(logon_current=False), Status(registered=None),
                                    Status(error="task scheduler failed"), Status(name="MissionControl-Other"),
                                    Status(name=None), OSError("schtasks"), None])
def test_autostart_off_stale_or_unknown_refuses_with_its_sentence(tmp_path, status):
    hooks = Hooks(tmp_path / "store", status=status if status is not None else object())
    h = rh_harness(tmp_path, hooks=hooks)
    got, answer = prepare(h)
    assert (got, answer["error"], answer["message"]) == (409, "autostart off", launcher.AUTOSTART_OFF)
    assert answer["message"] == "Turn on 'Start the collector at logon' first, or restart it from a Terminal tab."


@pytest.mark.parametrize("state", [Breakaway(True, launch_jobs.CREATE_BREAKAWAY_FROM_JOB, "allowed"),
                                   Breakaway(True, 0, "silent"), Breakaway(False, 0, "not in a job"),
                                   Breakaway(True, 0, "not allowed")])  # C2b: the task's job prepares too
def test_breakaway_allowed_silent_or_no_job_prepares(tmp_path, state):
    h = rh_harness(tmp_path, breakaway=state)
    assert prepare(h)[0] == 200


@pytest.mark.parametrize("me", [(None, None), (PID, None), (0, FT), (PID, 0)])
def test_an_unknown_pid_or_creation_time_is_unavailable(tmp_path, me):
    h = rh_harness(tmp_path, hooks=Hooks(tmp_path / "store", me=me))
    status, answer = prepare(h)
    assert (status, answer["error"]) == (503, "restart unavailable")


def test_a_second_restart_is_refused_while_one_is_under_way(tmp_path):
    h = rh_harness(tmp_path)
    handed(h)
    status, answer = prepare(h)
    assert (status, answer["error"], answer["message"]) == (409, "restart under way", launcher.RESTART_UNDER_WAY)


# --- commit: the hand-off ---------------------------------------------------------------------------------------------------
def test_commit_hands_off_with_exactly_the_fixed_arguments_then_shuts_down(tmp_path):
    h = rh_harness(tmp_path)
    h.fake.result.write_bytes(b"ok\n1\n")  # a result left from before: never matched to this restart

    def check_saved():
        state = json.loads((h.launcher.folder / launcher.STATE_FILE).read_text(encoding="utf-8"))
        saved = [r for r in state["records"] if r["restart"] is not None]
        assert [r["restart"] for r in saved] == [{"state": "handed"}] and not h.fake.result.exists()
    h.fake.on_start = check_saved  # the record says "handed" in the state file BEFORE the helper starts
    prepared, record = handed(h)
    assert h.fake.started == [expected_request(h, h.clock.wall())]  # C2b: written before the task's /Run
    assert h.fake.events == ["status", "status", "start", "shutdown"]  # checked at prepare and again at commit
    assert record.status == "running" and record.restart == {"state": "handed"}
    launched = by_type(h.events, "run.launched")[-1]
    assert launched["data"]["kind"] == "script" and launched["data"]["template_id"] == "restart-collector"
    assert "job" not in launched["data"] and by_type(h.events, "run.started")[-1]["data"]["script_name"] == \
        "restart-collector"
    assert not by_type(h.events, "launch.ended")


def test_the_request_holds_only_the_collector_s_own_values_and_the_helper_reads_them_back(tmp_path):
    h = rh_harness(tmp_path)
    handed(h)
    request = h.fake.started[0]
    assert set(request) == rh.REQUEST_KEYS and request["task"] == TASK and request["pid"] == PID
    rh.write_request(h.fake.request, request)  # (the fake read it at the task's run; the helper reads the same)
    args, reason = rh.read_request(h.fake.request, h.fake.folder, h.clock.wall() + 1)
    assert (args, reason) == (rh.Args(PID, FT, TASK, h.fake.result, PORT), "")


def test_a_run_started_between_prepare_and_commit_refuses_the_commit(tmp_path):
    h = rh_harness(tmp_path)
    status, prepared = prepare(h)
    add_record(h, kind="script", status="running")
    status, answer = commit(h, prepared)
    assert (status, answer["error"]) == (409, "runs would stop") and not h.fake.started and not h.fake.shutdowns


def test_a_launch_starting_after_the_restart_s_checks_is_caught_under_the_lock(tmp_path, monkeypatch):
    h = rh_harness(tmp_path)
    status, prepared = prepare(h)
    real = h.launcher._restart_check

    def then_a_launch(hooks):
        plan = real(hooks)
        add_record(h, kind="agent", status="starting")  # committed by another thread just after the check
        return plan
    monkeypatch.setattr(h.launcher, "_restart_check", then_a_launch)
    status, answer = commit(h, prepared)
    assert (status, answer["error"], answer["message"]) == (409, "runs would stop", launcher.restart_blocked_text(1))
    assert not h.fake.started


def test_autostart_turned_off_between_prepare_and_commit_refuses(tmp_path):
    h = rh_harness(tmp_path)
    status, prepared = prepare(h)
    h.fake.status_value = Status(registered=False)
    status, answer = commit(h, prepared)
    assert (status, answer["error"]) == (409, "autostart off") and not h.fake.started


@pytest.mark.parametrize("change", ["task", "pid", "created"])
def test_a_changed_task_or_collector_refuses_the_commit(tmp_path, change):
    h = rh_harness(tmp_path)
    status, prepared = prepare(h)
    if change == "task":
        h.fake.status_value = Status(name="MissionControl-AgentsCollector-ffffffffffff",
                                     restart_name="MissionControl-AgentsRestart-ffffffffffff")
    else:
        h.fake.me_value = (PID + 1, FT) if change == "pid" else (PID, FT + 1)
    status, answer = commit(h, prepared)
    assert (status, answer["error"], answer["message"]) == (409, "restart changed", launcher.RESTART_CHANGED)
    assert not h.fake.started


def test_hooks_removed_before_commit_refuse(tmp_path):
    h = rh_harness(tmp_path)
    status, prepared = prepare(h)
    h.launcher.restart = None
    assert commit(h, prepared)[1]["error"] == "restart unavailable"


def test_a_failed_helper_start_ends_the_run_as_error_and_the_collector_stays_up(tmp_path):
    h = rh_harness(tmp_path, hooks=Hooks(tmp_path / "store", start_error=OSError("access denied")))
    prepared, record = handed(h)
    assert record.status == "ended" and record.end_reason == "error" and record.restart == {"state": "ended"}
    assert not h.fake.shutdowns and not by_type(h.events, "job.result")
    assert by_type(h.events, "run.ended")[-1]["data"]["outcome"] == "fail"
    assert prepare(h)[0] == 200  # not under way any more


def test_a_shutdown_that_raises_ends_the_restart_as_error_at_once(tmp_path):
    h = rh_harness(tmp_path)

    def broken():
        raise RuntimeError("queue gone")
    h.launcher.restart = dataclasses.replace(h.launcher.restart, shutdown=broken)
    prepared, record = handed(h)  # review M1: the collector stays up, so the restart ends now (never stuck "handed")
    assert h.fake.started and record.status == "ended" and record.end_reason == "error"
    assert record.restart == {"state": "ended"} and not h.launcher._restart_wait
    job_start(h, "soak", params={"minutes": 5})  # other launches go on at once
    rh.write_result(h.fake.result, "still running", 150)  # the helper's word then: dropped quietly
    h.launcher.tick()
    assert not by_type(h.events, "job.result")


def test_no_new_restart_within_the_wait_after_a_hand_off_even_when_the_record_ended_early(tmp_path):
    """Fix round L-b: the first helper may still be waiting, so a second one is not started beside it."""
    h = rh_harness(tmp_path)

    def broken():
        raise RuntimeError("queue gone")
    h.launcher.restart = dataclasses.replace(h.launcher.restart, shutdown=broken)
    prepared, record = handed(h)
    assert record.status == "ended"
    status, answer = prepare(h)
    assert (status, answer["error"], answer["message"]) == (409, "restart under way", launcher.RESTART_UNDER_WAY)
    h.clock.advance(launcher.RESTART_WAIT_S - 1)
    assert prepare(h)[0] == 409
    h.clock.advance(1)
    assert prepare(h)[0] == 200


def test_a_failed_helper_start_does_not_hold_back_the_next_restart(tmp_path):
    h = rh_harness(tmp_path, hooks=Hooks(tmp_path / "store", start_error=OSError("access denied")))
    handed(h)
    assert prepare(h)[0] == 200  # no helper was started, so none can be waiting


def test_a_collector_that_never_goes_after_the_hand_off_reads_the_helper_s_word_itself(tmp_path):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)  # shutdown asked, but this collector lives on (review M1)
    assert record.launch_id in h.launcher._restart_wait
    h.launcher.tick()
    assert record.status == "running"
    rh.write_result(h.fake.result, "still running", 150)
    h.launcher.tick()
    assert record.status == "ended" and record.outcome == "fail" and record.restart["word"] == "still running"
    assert by_type(h.events, "job.result")[-1]["data"]["word"] == "still running" and not h.fake.result.exists()
    job_start(h, "soak", params={"minutes": 5})  # ended: launches go on (a new restart waits out RESTART_WAIT_S)


def test_a_collector_that_never_goes_and_gets_no_word_ends_the_restart_as_lost(tmp_path):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    h.clock.advance(launcher.RESTART_WAIT_S)
    h.launcher.tick()
    assert record.status == "ended" and record.end_reason == "lost" and prepare(h)[0] == 200


def test_the_collector_s_wait_outlasts_the_helper_s_own_bounds():
    helper_total = rh.EXIT_WAIT_S + rh.TASK_WAIT_S + 2 * rh.RUN_TIMEOUT_S + rh.HEALTH_WAIT_S + rh.HEALTH_TIMEOUT_S
    assert rh.EXIT_WAIT_S == 150 and launcher.RESTART_WAIT_S == 360 and helper_total < launcher.RESTART_WAIT_S


def test_a_collector_started_with_its_own_port_or_secret_folder_refuses(tmp_path):
    h = rh_harness(tmp_path)
    h.launcher.restart = dataclasses.replace(h.launcher.restart, default_setup=False)
    status, answer = prepare(h)
    assert (status, answer["error"], answer["message"]) == (
        409, "own setup", "This collector was started with its own port, store or secret folder; restart it from a Terminal tab.")
    assert not h.launcher._pending


def test_while_handed_nothing_new_starts_and_the_restart_cannot_be_stopped(tmp_path):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    status, soak = h.launcher.prepare({"job_id": "soak", "repo": h.repo_id, "params": {"minutes": 5}},
                                      app_port=lambda: 51234)
    assert status == 200
    status, answer = job_commit(h, soak)
    assert (status, answer["error"], answer["message"]) == (409, "restarting", launcher.RESTARTING)
    status, answer = h.launcher.stop({"launch_id": record.launch_id})
    assert (status, answer["error"]) == (409, "not stoppable") and record.stop_by is None
    h.launcher.tick()  # the old collector's own ticks never end it (it has no process to watch)
    assert record.status == "running"


def test_the_snapshot_shows_the_restart_state(tmp_path):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    item = next(i for i in h.launcher.snapshot()["launches"] if i["launch_id"] == record.launch_id)
    assert item["restart"] == {"state": "handed"} and item["kind"] == "script" and item["job"] is None
    assert all(i["restart"] is None for i in h.launcher.snapshot()["launches"] if i["launch_id"] != record.launch_id)


# --- the next collector's start: the result file ------------------------------------------------------------------------------
def test_a_valid_result_after_the_start_ends_the_restart_with_job_result(tmp_path):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    fresh = next_collector(h)
    fresh.start()
    again = fresh._records[record.launch_id]
    assert again.status == "running" and record.launch_id in fresh._restart_wait  # waiting: the helper writes later
    rh.write_result(h.fake.result, "ok", 14)  # the helper, once the new collector answered
    fresh.tick()
    assert again.status == "ended" and again.outcome == "success" and again.end_reason == "completed"
    assert again.restart == {"state": "done", "word": "ok", "seconds": 14} and not h.fake.result.exists()
    result = by_type(h.events, "job.result")
    assert len(result) == 1 and result[0]["data"] == {"launch_id": record.launch_id, "word": "ok", "seconds": 14}
    assert result[0]["run_id"] == record.run_id and result[0]["agent"]["kind"] == "script"
    assert result[0]["content_level"] == "none"
    assert by_type(h.events, "run.ended")[-1]["data"]["outcome"] == "success"
    assert not by_type(h.events, "eval.score") and not fresh._restart_wait


@pytest.mark.parametrize("word", ["still running", "task failed", "no health"])
def test_a_failure_word_found_at_start_ends_the_restart_as_failed(tmp_path, word):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    rh.write_result(h.fake.result, word, 61)
    fresh = next_collector(h)
    fresh.start()
    again = fresh._records[record.launch_id]
    assert again.status == "ended" and again.outcome == "fail" and again.restart["word"] == word
    assert by_type(h.events, "job.result")[-1]["data"]["word"] == word and not h.fake.result.exists()


@pytest.mark.parametrize("raw", [b"fine\n1\n", b"ok\n99999\n", b"ok" * 40, b"\x00\x01", b"ok\n14"])
def test_a_malformed_oversized_or_unknown_result_is_unreadable_and_deleted(tmp_path, raw):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    h.fake.result.write_bytes(raw)
    fresh = next_collector(h)
    fresh.start()
    again = fresh._records[record.launch_id]
    assert again.restart == {"state": "done", "word": "unreadable", "seconds": None} and again.outcome == "fail"
    assert by_type(h.events, "job.result")[-1]["data"] == {"launch_id": record.launch_id, "word": "unreadable"}
    assert not h.fake.result.exists()


@pytest.mark.parametrize("found", [("bogus", 5), ("ok", 99999), ("ok", -1), ("ok", "5"), ("ok", True), ("ok",), "ok"])
def test_a_reader_answer_outside_the_words_or_bounds_is_stored_as_unreadable(tmp_path, found):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    fresh = next_collector(h)
    fresh.restart = dataclasses.replace(fresh.restart, take_result=lambda: found)
    fresh.start()
    again = fresh._records[record.launch_id]
    assert again.restart == {"state": "done", "word": "unreadable", "seconds": None} and again.outcome == "fail"


def test_a_result_with_no_matching_record_is_dropped_quietly(tmp_path):
    h = rh_harness(tmp_path)
    rh.write_result(h.fake.result, "ok", 3)
    before = len(h.events)
    fresh = next_collector(h)
    fresh.start()
    assert not h.fake.result.exists() and not by_type(h.events[before:], "job.result")


def test_a_late_result_after_the_wait_ended_is_dropped_too(tmp_path):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    fresh = next_collector(h)
    fresh.start()
    h.clock.advance(launcher.RESTART_WAIT_S - 1)
    fresh.tick()
    assert fresh._records[record.launch_id].status == "running"
    h.clock.advance(1)
    fresh.tick()
    again = fresh._records[record.launch_id]
    assert again.status == "ended" and again.end_reason == "lost" and again.restart == {"state": "ended"}
    rh.write_result(h.fake.result, "ok", 200)
    fresh.tick()  # nothing waits: not even read now (the next start deletes it)
    assert not by_type(h.events, "job.result")
    next_collector(h).start()
    assert not h.fake.result.exists() and not by_type(h.events, "job.result")


def test_a_handed_restart_older_than_the_wait_is_lost_at_once_at_the_next_start(tmp_path):
    """Fix round M-a: the wait is counted from the run's start, so a collector back late does not wait again."""
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    h.clock.advance(launcher.RESTART_WAIT_S + 1)
    rh.write_result(h.fake.result, "ok", 20)  # a word found that late is not matched to it either
    fresh = next_collector(h)
    fresh.start()
    again = fresh._records[record.launch_id]
    assert again.status == "ended" and again.end_reason == "lost" and not fresh._restart_wait
    assert not by_type(h.events, "job.result") and not h.fake.result.exists()


def test_a_handed_restart_re_adopted_part_way_waits_only_the_rest(tmp_path):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    h.clock.advance(100)
    fresh = next_collector(h)
    fresh.start()
    assert fresh._restart_wait[record.launch_id] == pytest.approx(h.clock.mono() + launcher.RESTART_WAIT_S - 100)
    h.clock.advance(launcher.RESTART_WAIT_S - 101)
    fresh.tick()
    assert fresh._records[record.launch_id].status == "running"
    h.clock.advance(1)
    fresh.tick()
    assert fresh._records[record.launch_id].end_reason == "lost"


def test_a_re_adopted_restart_blocks_only_a_second_restart_not_other_launches(tmp_path):
    """Fix round M-a: "restarting" (every commit refused) belongs to the collector that handed the restart off."""
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    fresh = next_collector(h)
    fresh.start()
    assert fresh._records[record.launch_id].status == "running"
    h.launcher = fresh
    fresh.toolchain = lambda **_needs: TOOLS
    job_start(h, "soak", params={"minutes": 5})  # the new collector takes launches while it waits for the word
    status, answer = prepare(h)
    assert (status, answer["error"]) == (409, "restart under way")


def test_a_restart_the_collector_never_handed_over_is_lost_at_the_next_start(tmp_path):
    h = rh_harness(tmp_path)
    status, prepared = prepare(h)
    record = h.launcher._pending[prepared["launch_id"]].record
    record.status = "starting"  # as if the collector died between the commit's save and the hand-off
    h.launcher._records[record.launch_id] = record
    h.launcher._save_state()
    rh.write_result(h.fake.result, "ok", 2)
    fresh = next_collector(h)
    fresh.start()
    again = fresh._records[record.launch_id]
    assert again.end_reason == "lost" and not by_type(h.events, "job.result") and not h.fake.result.exists()


def test_the_file_is_deleted_on_every_path_even_without_a_launcher_record(tmp_path):
    h = rh_harness(tmp_path)
    for raw in (b"ok\n1\n", b"garbage", b""):
        h.fake.result.write_bytes(raw)
        next_collector(h).start()
        assert not h.fake.result.exists()


def test_a_waiting_restart_reads_the_file_on_ticks_only_while_it_waits(tmp_path):
    h = rh_harness(tmp_path)
    reads = []
    fresh = next_collector(h)
    fresh.restart = dataclasses.replace(fresh.restart, take_result=lambda: reads.append(1))
    fresh.start()
    fresh.tick()
    fresh.tick()
    assert reads == [1]  # once at the start; nothing waits, so the ticks never touch the folder


# --- what is served: the same at every privacy level ---------------------------------------------------------------------------
def test_job_result_reaches_the_run_detail_and_launches_the_same_at_every_privacy_level(tmp_path):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    fresh = next_collector(h)
    fresh.start()
    rh.write_result(h.fake.result, "ok", 14)
    fresh.tick()
    view = store_view(tmp_path / "view", h.events)
    view.load_launch_settings = lambda: launcher.load_settings(h.settings_path)
    details = {level: api.run_detail(view, record.run_id, level) for level in api.PRIVACY_LEVELS}
    assert all(d["launch"]["restart"] == {"state": "done", "word": "ok", "seconds": 14} for d in details.values())
    answer = api.CollectorAnswer("ok", fresh.snapshot(), 200)
    for level in api.PRIVACY_LEVELS:
        item = next(i for i in api.launches(view, level, answer, now=NOW)["launches"]
                    if i["launch_id"] == record.launch_id)
        assert item["restart"] == {"state": "done", "word": "ok", "seconds": 14}


def test_the_restart_view_keeps_only_fixed_values():
    assert api.c2_restart_view({"state": "done", "word": "ok", "seconds": 14}) == {"state": "done", "word": "ok",
                                                                                   "seconds": 14}
    assert api.c2_restart_view({"state": "x", "word": "Traceback", "seconds": 99999, "text": "C:\\secret"}) == {
        "state": None, "word": None, "seconds": None}
    assert api.c2_restart_view({"word": "ok", "seconds": True}) == {"state": None, "word": "ok", "seconds": None}
    assert api.c2_restart_view(None) is None and api.c2_restart_view("ok") is None


def test_the_options_list_the_restart_job_as_special_and_the_api_keeps_it(tmp_path):
    h = rh_harness(tmp_path)
    options = h.launcher.options({"repo": h.repo_id})[1]
    found = {j["id"]: j for j in options["jobs"]}["restart-collector"]
    assert found == {"id": "restart-collector", "title": "Restart the collector", "version": found["version"],
                     "env": "real", "where": "special", "special": "collector-restart", "params": []}
    served = api.c1a_job_options(options["jobs"])
    assert {j["id"]: j for j in served}["restart-collector"]["special"] == "collector-restart"
    assert {j["id"] for j in served} == {"soak", "full-tests", "restart-collector"}
    for bad in ({**found, "params": [{"name": "x", "type": "bool", "default": True}]}, {**found, "env": "sandbox"},
                {**found, "special": "reboot"}, {**found, "where": "export"}, {**found, "title": "<b>"}):
        assert api.c1a_job_options([bad]) == []


def test_an_agent_can_ask_for_a_restart_and_approving_it_is_the_same_prepare(tmp_path):
    h = rh_harness(tmp_path)
    from tests.test_agents_b8c import on
    on(h)
    status, asked = h.launcher.request_launch({"job": "restart-collector", "repo": h.repo_id})
    assert status == 200 and asked["state"] == "open", asked
    status, prepared = h.launcher.prepare({"request_id": asked["request_id"], "privacy": "full"})
    assert status == 200 and "What happens: the collector stops" in prepared["summary"], prepared
    status, answer = h.launcher.request_launch({"job": "restart-collector", "repo": h.repo_id, "params": {"x": "1"}})
    assert answer == {"error": "not an option"} and status != 200


# --- the collector's side ------------------------------------------------------------------------------------------------------
class FakeAuto:
    def __init__(self):
        self.calls = 0

    def status(self):
        self.calls += 1
        return Status()

    def run_restart_task(self):  # C2b
        return 0


def test_restart_hooks_carry_only_this_collector_s_values_and_read_its_folder(tmp_path):
    made = collector.Collector(None, {}, settings=agents_settings.AgentsSettings())
    auto = FakeAuto()
    hooks = collector.restart_hooks(made, tmp_path, 8899, auto=auto, created=lambda pid: 77)
    assert hooks.result_path == tmp_path / rh.RESULT_FILE and hooks.port == 8899
    assert hooks.request_path == tmp_path / rh.REQUEST_FILE  # C2b: beside the result file
    assert hooks.me() == (os.getpid(), 77) and hooks.run_task == auto.run_restart_task  # C2b: autostart's own task
    assert hooks.status() == Status() and auto.calls == 1
    assert hooks.pythonw.name.lower() == "pythonw.exe" and (hooks.root / "core" / "agents" / "collector.py").is_file()
    assert hooks.take_result() is None
    rh.write_result(hooks.result_path, "no health", 60)
    assert hooks.take_result() == ("no health", 60) and not hooks.result_path.exists()


def test_the_restart_s_shutdown_is_the_collector_s_normal_stop(tmp_path):
    made = collector.Collector(None, {}, settings=agents_settings.AgentsSettings())
    hooks = collector.restart_hooks(made, tmp_path, 8766, auto=FakeAuto(), created=lambda pid: 1)
    future = hooks.shutdown()
    command = made.commands.get_nowait()
    assert command.name == "shutdown" and command.future is future
    assert made._command(command) == (200, {"ok": True}) and made.stop.wait(5)


def test_default_setup_is_the_default_port_the_default_secret_folder_and_the_default_store_folder_only(tmp_path):
    made = collector.Collector(None, {}, settings=agents_settings.AgentsSettings())
    env = {"LOCALAPPDATA": str(tmp_path)}
    default_dir = api.default_secret_dir(env)
    store = api.default_store_path(env).parent  # C2b: the helper reads the request file in the default store folder
    build = functools.partial(collector.restart_hooks, made, store, auto=FakeAuto(), created=lambda pid: 1, env=env)
    assert build(channel.DEFAULT_PORT, default_dir).default_setup is True
    assert build(channel.DEFAULT_PORT, Path(str(default_dir).upper())).default_setup is True  # Windows paths: no case
    assert build(channel.DEFAULT_PORT + 1, default_dir).default_setup is False
    assert build(channel.DEFAULT_PORT, tmp_path / "elsewhere").default_setup is False
    assert build(channel.DEFAULT_PORT, None).default_setup is False
    no_local = functools.partial(collector.restart_hooks, made, store, auto=FakeAuto(), created=lambda pid: 1, env={})
    assert no_local(channel.DEFAULT_PORT, default_dir).default_setup is False
    elsewhere = functools.partial(collector.restart_hooks, made, tmp_path / "other store", auto=FakeAuto(),
                                  created=lambda pid: 1, env=env)
    assert elsewhere(channel.DEFAULT_PORT, default_dir).default_setup is False  # C2b: another store folder
    upper = functools.partial(collector.restart_hooks, made, Path(str(store).upper()), auto=FakeAuto(),
                              created=lambda pid: 1, env=env)
    assert upper(channel.DEFAULT_PORT, default_dir).default_setup is True


class FakeServer:
    """Stands in for the channel server in the collector's start-up (no socket is opened)."""

    def __init__(self, port, routes):
        self.port, self.routes_by_path, self.counters = port, {}, {}

    def serve_forever(self, poll_interval=0.5):
        pass

    serve = serve_forever  # 5.2 CH: the collector runs serve(), and stops it with a bounded stop()

    def shutdown(self):
        pass

    def stop(self, timeout=None):
        return True

    def server_close(self):
        pass


class FakeWatchdog:
    """5.2 CH: the channel watchdog, not needed with a fake server."""

    def __init__(self, server):
        pass

    def run(self, stop, on_stuck, tick_s=None, on_error=None):
        pass


def test_the_collector_sets_the_hooks_before_the_launcher_starts(tmp_path, monkeypatch):
    """The collector's real start-up (a temp store, a one-pass run, the channel server and the launcher faked): the
    launcher's monitor starts only after the restart hooks are on it, built from this collector's port and secret
    folder; a failure building them leaves the launcher running without them."""
    seen = []

    class FakeLauncher:
        restart = None

    built = []
    monkeypatch.setattr(collector.channel, "ChannelServer", FakeServer)
    monkeypatch.setattr(collector.channel, "AcceptWatchdog", FakeWatchdog)
    monkeypatch.setattr(collector, "build_launcher", lambda *a: built.append(FakeLauncher()) or built[-1])
    monkeypatch.setattr(collector, "wire_owned_sessions", lambda adapters, launcher: None)
    monkeypatch.setattr(collector, "restart_hooks",
                        lambda c, folder, port, secret_dir: ("hooks", Path(folder), port, Path(secret_dir)))
    monkeypatch.setattr(collector, "run_launch_monitor", lambda c, launcher: seen.append(launcher.restart))
    store = tmp_path / "agents" / "test-events.sqlite3"
    argv = ["--once", "--store", str(store), "--secret-dir", str(tmp_path / "mc"), "--port", "8899",
            "--claude-dir", str(tmp_path / "claude"), "--claude-data-dir", str(tmp_path / "data")]
    env = {"LOCALAPPDATA": str(tmp_path), "MC_ANTIGRAVITY_DIR": str(tmp_path / "ag")}
    assert collector.main(argv, env=env) == collector.EXIT_OK
    assert seen == [("hooks", store.parent, 8899, tmp_path / "mc")]

    def broken(*args):
        raise OSError("no base pythonw")
    monkeypatch.setattr(collector, "restart_hooks", broken)
    seen.clear()
    assert collector.main(argv, env=env) == collector.EXIT_OK
    assert seen == [None]  # no restart from the app, but the launcher still runs


def test_the_real_restart_hooks_never_run_a_task_under_tests(tmp_path):
    """C2b: the real hooks run the restart task through autostart's real runner, which refuses under tests."""
    from core.agents import autostart
    made = collector.Collector(None, {}, settings=agents_settings.AgentsSettings())
    hooks = collector.restart_hooks(made, tmp_path, 8766, auto=autostart.Autostart(tmp_path, user_sid="S-1-5-21-1"),
                                    created=lambda pid: 1)
    with pytest.raises(autostart.RunnerError) as refused:
        hooks.run_task()
    assert refused.value.label == autostart.REFUSED_IN_TESTS
