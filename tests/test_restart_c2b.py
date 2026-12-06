"""Stage 5.1 C2b (bug 1, docs/briefs/s5-c2b-task-restart.md): the restart helper is started by Task Scheduler through its
own on-demand task, so a restart works when the logon task started the collector (whose job allows no breakaway).

- autostart registers, checks, repairs and removes the second task (MemoryScheduler: nothing touches the real scheduler);
- the request file: the collector's fixed values, written atomically, read strictly once and deleted by the helper;
- the helper waits for the logon task's old instance to leave Running before /Run;
- the launcher: prepare refuses a missing or stale restart task and launched runs nested in the task's job; commit writes
  the request and runs the restart task (never a spawn), and a failed /Run keeps the collector up;
- "the collector was started by the task": a whole restart, then a second one, with the real Autostart over a
  MemoryScheduler, the helper's own code with fake waits and health, and the next collectors as new launchers.
Nothing real is started, scheduled, waited on or asked."""
import dataclasses
import functools
import json
import math
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from core.agents import api, autostart as au, launcher, restart_helper as rh, schema
from core.agents.launch_jobs import Breakaway
from tests.test_agents_autostart import SID, make_checkout, make_python
from tests.test_agents_b7 import FakeJobs, by_type
from tests.test_restart_c2_launcher import PID, FT, PORT, RESTART_TASK, TASK, Hooks, Status, add_record, commit, \
    handed, next_collector, prepare, rh_harness

pytestmark = pytest.mark.timeout(120)  # (the launcher tests use real git repos, as C2's)

NS = {"t": au.NS}
NOT_ALLOWED = Breakaway(True, 0, "not allowed")  # the logon task's job (C0 b): no breakaway
BREAKAWAYS = [NOT_ALLOWED, Breakaway(True, 0x01000000, "allowed"), Breakaway(True, 0, "silent"),
              Breakaway(False, 0, "not in a job")]


# --- autostart: the second task --------------------------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now


@pytest.fixture
def env(tmp_path):
    root = make_checkout(tmp_path)
    python = make_python(tmp_path)
    scheduler = au.MemoryScheduler()
    clock = Clock()

    def build(**over):
        kw = dict(runner=scheduler, interpreter=python, user_sid=SID, health=lambda: api.CollectorAnswer("down"),
                  user_names=lambda sid: ("HOST\\maxuser", "maxuser") if sid == SID else (),
                  sid_of=lambda name: None, sleep=clock.sleep, monotonic=clock.monotonic)
        kw.update(over)
        return au.Autostart(over.pop("root", root), **kw)

    class Env:
        pass

    e = Env()
    e.tmp, e.root, e.python, e.scheduler, e.build = tmp_path, root, python, scheduler, build
    e.name, e.restart = au.task_name(root), au.restart_task_name(root)
    return e


def creates(scheduler) -> list[str]:
    return [c[2] for c in scheduler.calls if c[0] == "/Create"]


def logon_only(e):
    """An older setup: the logon task as enable wrote it before C2b, and no restart task."""
    e.scheduler.tasks[e.name] = au.task_xml(e.build().expected())


def test_the_restart_task_name_shares_the_logon_task_s_checkout_id(env):
    assert env.restart == "MissionControl-AgentsRestart-" + env.name[-12:]
    assert rh.RESTART_TASK_RX.fullmatch(env.restart) and rh.TASK_RX.fullmatch(env.name)
    assert not rh.TASK_RX.fullmatch(env.restart) and not rh.RESTART_TASK_RX.fullmatch(env.name)


def test_enable_registers_both_tasks_and_both_must_match_for_on(env):
    outcome = env.build().enable()
    assert outcome.ok and outcome.note == "on" and creates(env.scheduler) == [env.name, env.restart]
    status = outcome.status
    assert status.state == "on" and status.current is True and status.logon_current is True and status.problems == ()
    assert (status.restart_name, status.restart_registered, status.restart_ours, status.restart_current) == (
        env.restart, True, True, True)
    assert any(line.startswith(f"register task {env.restart} (on demand only") for line in outcome.plan)


def test_the_restart_task_definition_is_parsed_back_and_checked_like_the_logon_task(env):
    env.build().enable()
    text = env.scheduler.tasks[env.restart]
    task = ET.fromstring(text)
    assert task.find("t:Triggers", NS) is None  # on demand only: no trigger of any kind
    principal = task.find("t:Principals/t:Principal", NS)
    logon = ET.fromstring(env.scheduler.tasks[env.name]).find("t:Principals/t:Principal", NS)
    for tag in ("UserId", "LogonType", "RunLevel"):  # the logon task's principal and run level
        assert principal.find(f"t:{tag}", NS).text == logon.find(f"t:{tag}", NS).text
    assert principal.find("t:UserId", NS).text == SID and principal.find("t:RunLevel", NS).text == "LeastPrivilege"
    assert principal.find("t:LogonType", NS).text == "InteractiveToken"
    settings = task.find("t:Settings", NS)
    expected = {"MultipleInstancesPolicy": "Parallel", "ExecutionTimeLimit": "PT10M", "DisallowStartIfOnBatteries": "false",
                "StopIfGoingOnBatteries": "false", "Hidden": "true", "AllowStartOnDemand": "true", "Enabled": "true"}
    assert {tag: settings.find(f"t:{tag}", NS).text for tag in expected} == expected
    assert settings.find("t:RestartOnFailure", NS) is None
    exec_ = task.find("t:Actions/t:Exec", NS)
    assert exec_.find("t:Command", NS).text == f'"{env.python}"'  # a space in the path: quoted, as the logon task's
    assert exec_.find("t:Arguments", NS).text == "-E -s -S -m core.agents.restart_helper --from-request"
    assert exec_.find("t:WorkingDirectory", NS).text == str(env.root.resolve())
    parsed = au.parse_task_xml(text)
    assert parsed == env.build().expected_restart() and parsed.triggers == 0 and parsed.instances == "Parallel"
    assert au.is_restart_ours(parsed) and not au.is_ours(parsed)
    assert au.restart_problems_of(parsed, env.build().expected_restart()) == ()
    assert au.parse_task_xml(env.scheduler.tasks[env.name]).triggers == 1  # the logon task: its one trigger


@pytest.mark.parametrize("encoding", ["utf-16", "utf-8"])
def test_the_restart_task_reads_back_from_the_pipe(env, encoding):
    text = au.restart_task_xml(env.build().expected_restart())
    assert au.parse_task_xml(au.decode_output(text.encode(encoding))) == env.build().expected_restart()


def test_an_older_setup_with_only_the_logon_task_is_out_of_date(env):
    logon_only(env)
    status = env.build().status()
    assert status.state == "stale" and status.registered is True and status.logon_current is True
    assert status.current is False and status.problems == (au.RESTART_MISSING,) and status.restart_registered is False
    assert status.as_json()["problems"] == ["restart task missing"] and status.as_json()["state"] == "stale"
    started = env.build().start(wait=False)  # "start now" runs the logon task, which is current: it still works
    assert started.ok and started.note == "started" and ["/Run", "/TN", env.name] in env.scheduler.calls
    env.scheduler.tasks[env.name] = env.scheduler.tasks[env.name].replace(">LeastPrivilege<", ">HighestAvailable<")
    assert env.build().start(wait=False).error == "autostart stale"  # a changed logon task still refuses


@pytest.mark.parametrize("action", ["repair", "enable"])
def test_repair_or_enable_registers_only_the_missing_restart_task(env, action):
    logon_only(env)
    before = env.scheduler.tasks[env.name]
    outcome = getattr(env.build(), action)()
    assert outcome.ok and outcome.changed and outcome.note == "repaired"
    assert creates(env.scheduler) == [env.restart]  # the current logon task is never replaced under its collector
    assert env.scheduler.tasks[env.name] == before and outcome.status.state == "on" and outcome.status.current is True
    assert outcome.plan[0].startswith(f"register task {env.restart}")


def test_a_dry_run_on_an_older_setup_says_it_adds_the_restart_task(env):
    logon_only(env)
    plan = env.build().repair(dry_run=True)
    assert plan.ok and plan.note == "dry run" and plan.plan[0].startswith(f"register task {env.restart}")
    assert creates(env.scheduler) == [] and env.restart not in env.scheduler.tasks


def restart_xml(e, **changes):
    return au.restart_task_xml(au.TaskCommand(**{**e.build().expected_restart().__dict__, **changes}))


CHANGES = [
    ("instances", lambda e: restart_xml(e).replace("<MultipleInstancesPolicy>Parallel<",
                                                   "<MultipleInstancesPolicy>IgnoreNew<"), "settings changed"),
    ("time limit", lambda e: restart_xml(e).replace("<ExecutionTimeLimit>PT10M<", "<ExecutionTimeLimit>PT0S<"),
     "settings changed"),
    ("a logon trigger", lambda e: restart_xml(e).replace("<Principals>", "<Triggers><LogonTrigger><Enabled>true"
                                                         "</Enabled></LogonTrigger></Triggers><Principals>"),
     "settings changed"),
    ("a time trigger", lambda e: restart_xml(e).replace("<Principals>", "<Triggers><TimeTrigger><StartBoundary>"
                                                        "2026-01-01T00:00:00</StartBoundary></TimeTrigger></Triggers>"
                                                        "<Principals>"), "settings changed"),
    ("logon type", lambda e: restart_xml(e).replace(">InteractiveToken<", ">Password<"), "settings changed"),
    ("other user", lambda e: restart_xml(e, principal_user="S-1-5-21-9-9-9-1001"), "settings changed"),
    ("no user", lambda e: restart_xml(e).replace(f"<UserId>{SID}</UserId>", ""), "settings changed"),
    ("no start on battery", lambda e: restart_xml(e).replace("<DisallowStartIfOnBatteries>false<",
                                                             "<DisallowStartIfOnBatteries>true<"), "settings changed"),
    ("battery default", lambda e: restart_xml(e).replace("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>",
                                                         ""), "settings changed"),
    ("no start on demand", lambda e: restart_xml(e).replace("<AllowStartOnDemand>true<", "<AllowStartOnDemand>false<"),
     "disabled"),
    ("elevated", lambda e: restart_xml(e).replace(">LeastPrivilege<", ">HighestAvailable<"), "runs elevated"),
    ("disabled", lambda e: restart_xml(e).replace("<Enabled>true</Enabled><Hidden>", "<Enabled>false</Enabled><Hidden>"),
     "disabled"),
    ("arguments", lambda e: restart_xml(e, arguments=("-m", "core.agents.restart_helper")), "arguments changed"),
    ("interpreter changed", lambda e: restart_xml(e, interpreter=str(make_python(e.tmp, "Python 3.14"))),
     "interpreter changed"),
    ("interpreter missing", lambda e: restart_xml(e, interpreter="C:\\Gone\\Python\\pythonw.exe"), "interpreter missing"),
    ("moved checkout", lambda e: restart_xml(e, working_dir=str(e.tmp / "Old Location")), "module missing"),
    ("other checkout", lambda e: restart_xml(e, working_dir=str(make_checkout(e.tmp, "Other Checkout"))),
     "working folder changed"),
]


@pytest.mark.parametrize("what,make,problem", CHANGES, ids=[c[0] for c in CHANGES])
def test_a_changed_restart_task_is_out_of_date_and_repair_replaces_it(env, what, make, problem):
    env.build().enable()
    env.scheduler.tasks[env.restart] = make(env)
    parsed = au.parse_task_xml(env.scheduler.tasks[env.restart])
    assert problem in au.restart_problems_of(parsed, env.build().expected_restart())
    status = env.build().status()
    assert status.state == "stale" and status.logon_current is True and status.restart_current is False
    assert status.problems == (au.RESTART_CHANGED,) and status.current is False
    outcome = env.build().repair()
    assert outcome.ok and outcome.status.state == "on" and creates(env.scheduler)[-1] == env.restart


FOREIGN = [("another program", "C:\\Tools\\other.exe", ("--serve",)),
           ("pythonw running another module", None, ("-m", "someone.elses_tool")),
           ("another program running the helper", "C:\\Tools\\python.exe", ("-m", "core.agents.restart_helper"))]


@pytest.mark.parametrize("what,program,args", FOREIGN, ids=[f[0] for f in FOREIGN])
def test_a_restart_task_the_dashboard_did_not_make_is_never_overwritten_or_deleted(env, what, program, args):
    env.build().enable()
    foreign = au.restart_task_xml(au.TaskCommand(program or str(env.python), args, str(env.root), None, SID,
                                                 "LeastPrivilege"))
    env.scheduler.tasks[env.restart] = foreign
    status = env.build().status()
    assert status.restart_ours is False and status.problems == (au.RESTART_CHANGED,) and status.state == "stale"
    for action in ("enable", "repair"):
        outcome = getattr(env.build(), action)()
        assert not outcome.ok and outcome.error == au.NOT_OURS
    assert creates(env.scheduler) == [env.name, env.restart]  # only enable's own two, before the swap
    off = env.build().disable()
    assert off.ok and env.scheduler.tasks == {env.restart: foreign}  # the logon task went; the foreign one stays
    assert off.plan == [f"delete task {env.name}"]


def test_disable_removes_an_orphan_restart_task_too(env):
    env.build().enable()
    del env.scheduler.tasks[env.name]
    assert env.build().status().state == "off"
    off = env.build().disable()
    assert off.ok and off.changed and off.note == "off" and env.scheduler.tasks == {}
    assert off.plan == [f"delete task {env.restart}"]


def test_a_failed_restart_task_delete_is_reported(env):
    env.build().enable()
    real = env.scheduler.__call__

    def runner(args, timeout):
        if args[0] == "/Delete" and args[2] == env.restart:
            return au.MemoryScheduler.DENIED
        return real(args, timeout)
    off = env.build(runner=runner).disable()
    assert not off.ok and off.changed and off.error == au.ACCESS_DENIED and env.name not in env.scheduler.tasks


def test_a_fresh_enable_whose_restart_task_cannot_be_created_leaves_nothing(env):
    real = env.scheduler.__call__

    def runner(args, timeout):
        if args[0] == "/Create" and args[2] == env.restart:
            return au.MemoryScheduler.DENIED
        return real(args, timeout)
    outcome = env.build(runner=runner).enable()
    assert not outcome.ok and outcome.error == au.ACCESS_DENIED and not outcome.changed and env.scheduler.tasks == {}


def test_an_older_setup_whose_restart_task_cannot_be_created_keeps_its_logon_task(env):
    logon_only(env)
    real = env.scheduler.__call__

    def runner(args, timeout):
        if args[0] == "/Create":
            return au.MemoryScheduler.DENIED
        return real(args, timeout)
    outcome = env.build(runner=runner).repair()
    assert not outcome.ok and not outcome.changed and list(env.scheduler.tasks) == [env.name]


def test_a_fresh_enable_whose_restart_task_reads_back_wrong_is_rolled_back(env):
    real = env.scheduler.__call__

    def runner(args, timeout):
        done = real(args, timeout)
        if args[0] == "/Create" and args[2] == env.restart:
            env.scheduler.tasks[env.restart] = env.scheduler.tasks[env.restart].replace(">Parallel<", ">IgnoreNew<")
        return done
    outcome = env.build(runner=runner).enable()
    assert not outcome.ok and outcome.note == "rolled back" and env.scheduler.tasks == {}


def test_repair_removes_another_checkout_s_dead_restart_task_and_keeps_live_and_foreign_ones(env):
    env.build().enable()
    live = make_checkout(env.tmp, "Live Checkout")
    gone = env.tmp / "Gone Checkout"  # never created: the checkout was deleted
    for root in (live, gone):
        env.scheduler.tasks[au.restart_task_name(root)] = au.restart_task_xml(
            au.expected_restart_command(root, env.python, SID))
    foreign_name = au.restart_task_name(env.tmp / "Foreign")
    env.scheduler.tasks[foreign_name] = au.restart_task_xml(au.TaskCommand("C:\\x\\other.exe", ("-m", "x"), "", None,
                                                                           SID, "LeastPrivilege"))
    outcome = env.build().repair()
    assert outcome.ok and f"delete stale task {au.restart_task_name(gone)}" in outcome.plan
    assert au.restart_task_name(gone) not in env.scheduler.tasks
    assert au.restart_task_name(live) in env.scheduler.tasks and foreign_name in env.scheduler.tasks
    assert env.build().status().others == 0  # restart tasks are not counted as other checkouts' logon tasks


def test_run_restart_task_runs_only_this_checkout_s_restart_task(env):
    ran = []
    env.scheduler.on_run = ran.append
    switch = env.build()
    assert switch.run_restart_task() == 1  # not registered: schtasks' own failure code
    switch.enable()
    assert switch.run_restart_task() == 0 and ran == [env.restart]
    assert env.scheduler.calls[-1] == ["/Run", "/TN", env.restart]


def test_the_real_runner_refuses_the_restart_task_under_tests(env):
    with pytest.raises(au.RunnerError) as refused:
        au.Autostart(env.root, user_sid=SID).run_restart_task()
    assert refused.value.label == au.REFUSED_IN_TESTS


def test_the_memory_scheduler_answers_one_task_s_status_row(env):
    env.build().enable()
    query = ["/Query", "/TN", env.name, "/FO", "CSV", "/NH"]
    env.scheduler.running.add(env.name)
    assert rh.task_status(au.decode_output(env.scheduler(query, 1).out), env.name) == "Running"
    env.scheduler.running.discard(env.name)
    assert rh.task_status(au.decode_output(env.scheduler(query, 1).out), env.name) == "Ready"
    assert env.scheduler(["/Query", "/TN", "MissionControl-Nothing", "/FO", "CSV", "/NH"], 1).code == 1
    assert env.build().status().state == "on"  # the XML query is unchanged


def test_the_problem_labels_are_the_fixed_ones(env):
    logon_only(env)
    assert set(env.build().status().problems) <= set(au.PROBLEMS)
    assert au.RESTART_MISSING in au.PROBLEMS and au.RESTART_CHANGED in au.PROBLEMS


def test_the_trigger_user_rewrite_leaves_the_restart_task_alone(env):
    scheduler = au.MemoryScheduler(trigger_user="HOST\\maxuser")
    env.build(runner=scheduler).enable()
    assert scheduler.tasks[env.restart] == au.restart_task_xml(env.build().expected_restart())
    assert "<UserId>HOST\\maxuser</UserId>" in scheduler.tasks[env.name]


def test_the_demo_checkout_has_the_restart_helper_stand_in(tmp_path):
    from tools import demo_agents as da

    class Collector:
        stopped = False

        def health(self):
            return api.CollectorAnswer("ok", {"ok": True, "pid": 1}, 200)

        def shutdown(self):
            return api.CollectorAnswer("ok", {"ok": True}, 200)
    switch = da.demo_autostart(tmp_path, Collector())
    outcome = switch.enable()
    assert outcome.ok and outcome.status.current is True, outcome.status
    assert switch.restart_name in switch.runner.tasks and outcome.status.restart_current is True


# --- the request file --------------------------------------------------------------------------------------------------------
NOW = 1_800_000_000.0


def values(folder: Path, **over) -> dict:
    return {**rh.request_values(PID, FT, TASK, folder / rh.RESULT_FILE, PORT, NOW), **over}


def put(folder: Path, doc) -> Path:
    path = folder / rh.REQUEST_FILE
    path.write_bytes(doc if isinstance(doc, bytes) else json.dumps(doc).encode("ascii"))
    return path


def test_a_good_request_round_trips_and_is_deleted(tmp_path):
    path = tmp_path / rh.REQUEST_FILE
    rh.write_request(path, values(tmp_path))
    assert json.loads(path.read_text(encoding="ascii")) == {"pid": PID, "created": FT, "task": TASK, "port": PORT,
                                                            "result": str(tmp_path / rh.RESULT_FILE), "written": NOW}
    assert rh.read_request(path, tmp_path, NOW + 1) == (rh.Args(PID, FT, TASK, tmp_path / rh.RESULT_FILE, PORT), "")
    assert not path.exists() and os.listdir(tmp_path) == []


@pytest.mark.parametrize("age", [0, rh.REQUEST_MAX_AGE_S, -rh.REQUEST_AHEAD_S])
def test_a_request_within_its_age_is_believed(tmp_path, age):
    path = put(tmp_path, values(tmp_path))
    assert rh.read_request(path, tmp_path, NOW + age)[1] == ""


@pytest.mark.parametrize("age", [rh.REQUEST_MAX_AGE_S + 0.5, 3600, -rh.REQUEST_AHEAD_S - 0.5, -3600])
def test_a_request_too_old_or_from_the_future_is_refused_and_deleted(tmp_path, age):
    path = put(tmp_path, values(tmp_path))
    assert rh.read_request(path, tmp_path, NOW + age) == (None, "too old") and not path.exists()
    assert rh.REQUEST_MAX_AGE_S == 60


BAD_FIELDS = {
    "a missing field": lambda f: {k: v for k, v in values(f).items() if k != "port"},
    "an extra field": lambda f: {**values(f), "argv": ["x"]},
    "the restart task's name": lambda f: values(f, task=RESTART_TASK),
    "another task": lambda f: values(f, task="MissionControl-Other"),
    "a task with a tail": lambda f: values(f, task=TASK + "0"),
    "pid 0": lambda f: values(f, pid=0),
    "a negative pid": lambda f: values(f, pid=-1),
    "a pid as text": lambda f: values(f, pid=str(PID)),
    "a pid as a bool": lambda f: values(f, pid=True),
    "a pid as a float": lambda f: values(f, pid=float(PID)),
    "a pid past 32 bits": lambda f: values(f, pid=2 ** 32),
    "creation time 0": lambda f: values(f, created=0),
    "a creation time as text": lambda f: values(f, created=str(FT)),
    "a privileged port": lambda f: values(f, port=80),
    "a port past the range": lambda f: values(f, port=70000),
    "a result in another folder": lambda f: values(f, result=str(f.parent / rh.RESULT_FILE)),
    "a result under the folder": lambda f: values(f, result=str(f / "sub" / rh.RESULT_FILE)),
    "a result with another name": lambda f: values(f, result=str(f / "other.txt")),
    "a relative result": lambda f: values(f, result=rh.RESULT_FILE),
    "a result as a list": lambda f: values(f, result=[str(f / rh.RESULT_FILE)]),
    "a time as text": lambda f: values(f, written=str(NOW)),
    "a time as a bool": lambda f: values(f, written=True),
    "a time of NaN": lambda f: values(f, written=math.nan),
    "a time of infinity": lambda f: values(f, written=math.inf),
    "a list": lambda f: [values(f)],
    "a string": lambda f: "ok",
}


@pytest.mark.parametrize("name", sorted(BAD_FIELDS))
def test_a_request_with_a_bad_field_is_refused_and_deleted(tmp_path, name):
    path = put(tmp_path, BAD_FIELDS[name](tmp_path))
    args, reason = rh.read_request(path, tmp_path, NOW)
    assert (args, reason) in ((None, "bad field"), (None, "too old")) and not path.exists()
    if name not in ("a time of infinity",):
        assert reason == "bad field"


@pytest.mark.parametrize("raw", [b"{not json", b"\xff\xfe{}", b"", b"{" + b" " * rh.MAX_REQUEST_BYTES + b"}"])
def test_an_unreadable_request_is_refused_and_deleted(tmp_path, raw):
    path = put(tmp_path, raw)
    assert rh.read_request(path, tmp_path, NOW) == (None, "unreadable") and not path.exists()


def test_no_request_file_is_missing_and_a_folder_in_its_place_is_unreadable(tmp_path):
    assert rh.read_request(tmp_path / rh.REQUEST_FILE, tmp_path, NOW) == (None, "missing")
    (tmp_path / rh.REQUEST_FILE).mkdir()
    assert rh.read_request(tmp_path / rh.REQUEST_FILE, tmp_path, NOW) == (None, "unreadable")


def test_a_request_file_swapped_after_the_check_is_unreadable(tmp_path, monkeypatch):
    path = put(tmp_path, values(tmp_path))
    other = put(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, values(tmp_path))
    real = os.lstat

    def lstat(p, *a, **k):
        return real(other) if Path(p) == path else real(p, *a, **k)
    monkeypatch.setattr(rh.os, "lstat", lstat)
    assert rh.read_request(path, tmp_path, NOW) == (None, "unreadable") and not path.exists()


def test_write_request_is_atomic_and_leaves_no_temp_file(tmp_path, monkeypatch):
    path = tmp_path / rh.REQUEST_FILE
    seen = []
    real = os.replace

    def replace(src, dst):
        seen.append((Path(src).name, json.loads(Path(src).read_bytes())))
        assert not Path(dst).exists()  # the request appears whole, in one move
        return real(src, dst)
    monkeypatch.setattr(rh.os, "replace", replace)
    rh.write_request(path, values(tmp_path))
    assert seen == [(f"{rh.REQUEST_FILE}.tmp-{os.getpid()}", values(tmp_path))] and os.listdir(tmp_path) == [path.name]

    def refuse(src, dst):
        raise PermissionError("held")
    monkeypatch.setattr(rh.os, "replace", refuse)
    with pytest.raises(PermissionError):
        rh.write_request(path, values(tmp_path))
    assert os.listdir(tmp_path) == [path.name]  # the temp file went with the failure
    with pytest.raises(ValueError):
        rh.write_request(path, {**values(tmp_path), "result": "x" * rh.MAX_REQUEST_BYTES})


def test_a_temp_file_left_from_before_is_replaced(tmp_path):
    path = tmp_path / rh.REQUEST_FILE
    (tmp_path / f"{rh.REQUEST_FILE}.tmp-{os.getpid()}").write_bytes(b"old")
    rh.write_request(path, values(tmp_path))
    assert os.listdir(tmp_path) == [path.name]


def test_the_default_folder_is_the_collector_s_default_store_folder():
    assert rh.default_folder() == api.default_store_path().parent


# --- the helper in --from-request mode ------------------------------------------------------------------------------------------
def fake_deps(calls, *, statuses=("Ready",), new_pid=5151):
    statuses = list(statuses)
    t = [0.0]

    def clock():
        return t[0]

    def sleep(s):
        t[0] += s

    def query(task):
        calls.append(("query", task))
        return statuses.pop(0) if len(statuses) > 1 else statuses[0]
    return rh.Deps(wait=lambda pid, created, timeout: calls.append(("wait", pid, created)) or "exited", query=query,
                   run=lambda task: calls.append(("run", task)) or 0,
                   health=lambda: (new_pid, 1.0) if ("run", TASK) in calls else None, clock=clock, sleep=sleep)


def test_from_request_runs_the_restart_with_the_request_s_values_and_writes_its_word(tmp_path):
    rh.write_request(tmp_path / rh.REQUEST_FILE, values(tmp_path))
    calls = []
    assert rh.main(["--from-request"], fake_deps(calls), folder=tmp_path, now=lambda: NOW + 2, task=TASK) == 0
    assert calls[0] == ("wait", PID, FT) and ("run", TASK) in calls
    assert (tmp_path / rh.RESULT_FILE).read_bytes() == b"ok\n0\n" and not (tmp_path / rh.REQUEST_FILE).exists()


@pytest.mark.parametrize("doc", [b"{not json", {"pid": PID}, "old"])
def test_a_refused_request_still_brings_this_checkout_s_logon_task_back_then_writes_refused(tmp_path, doc):
    """Fix round M1 (a): the collector that ran the restart task may be gone already, so the helper brings this
    checkout's own logon task back (never a value from the request), then answers "refused"."""
    put(tmp_path, values(tmp_path, written=NOW - 120) if doc == "old" else doc)
    calls = []
    assert rh.main(["--from-request"], fake_deps(calls), folder=tmp_path, now=lambda: NOW, task=TASK) == 3
    assert ("run", TASK) in calls and not any(c[0] == "wait" for c in calls)  # (no pid to wait on: it is unknown)
    assert (tmp_path / rh.RESULT_FILE).read_bytes() == b"refused\n0\n"
    assert rh.read_result(tmp_path / rh.RESULT_FILE) == ("refused", 0)
    assert os.listdir(tmp_path) == []


def test_a_request_naming_another_checkout_s_logon_task_is_refused(tmp_path):
    """Review L2: the restart task runs this checkout's helper, which restarts this checkout's logon task only."""
    other = "MissionControl-AgentsCollector-ffffffffffff"
    path = put(tmp_path, values(tmp_path, task=other))
    assert rh.read_request(path, tmp_path, NOW, task=TASK) == (None, "bad field")
    put(tmp_path, values(tmp_path, task=other))
    calls = []
    assert rh.main(["--from-request"], fake_deps(calls), folder=tmp_path, now=lambda: NOW, task=TASK) == 3
    assert {c[1] for c in calls if c[0] in ("run", "query")} == {TASK}  # never the other checkout's task
    assert rh.read_result(tmp_path / rh.RESULT_FILE) == ("refused", 0)


def test_the_helper_s_own_task_is_this_checkout_s_logon_task(tmp_path, monkeypatch):
    assert rh.own_task() == au.task_name(au.checkout_root()) and rh.TASK_RX.fullmatch(rh.own_task())
    rh.write_request(tmp_path / rh.REQUEST_FILE, values(tmp_path))  # TASK: not this checkout's
    assert rh.main(["--from-request"], fake_deps([]), folder=tmp_path, now=lambda: NOW) == 3  # the default is own_task
    monkeypatch.setattr(rh, "own_task", lambda: (_ for _ in ()).throw(OSError("x")))
    rh.write_request(tmp_path / rh.REQUEST_FILE, values(tmp_path))
    assert rh.main(["--from-request"], fake_deps([]), folder=tmp_path, now=lambda: NOW) == 2


def test_no_request_still_brings_the_logon_task_back_and_writes_refused(tmp_path):
    """Fix round M1 (a): a request that never arrived (another store folder, a virtualized LOCALAPPDATA) is no reason to
    leave the collector down."""
    calls = []
    assert rh.main(["--from-request"], fake_deps(calls), folder=tmp_path, now=lambda: NOW, task=TASK) == 2
    assert ("run", TASK) in calls and rh.read_result(tmp_path / rh.RESULT_FILE) == ("refused", 0)


def test_no_request_never_replaces_a_result_already_there(tmp_path):
    """Fresh review L4: the task run by hand (no request) while a real restart's word waits is never overwritten."""
    rh.write_result(tmp_path / rh.RESULT_FILE, "ok", 14)
    assert rh.main(["--from-request"], fake_deps([]), folder=tmp_path, now=lambda: NOW, task=TASK) == 2
    assert rh.read_result(tmp_path / rh.RESULT_FILE) == ("ok", 14)
    put(tmp_path, b"{not json")  # a refused request does answer (its own restart is the one waiting)
    rh.write_result(tmp_path / rh.RESULT_FILE, "ok", 14)
    assert rh.main(["--from-request"], fake_deps([]), folder=tmp_path, now=lambda: NOW, task=TASK) == 3
    assert rh.read_result(tmp_path / rh.RESULT_FILE) == ("refused", 0)


class Answers:
    """A fake world for recover(): the old collector answers `old_for` health calls, then nothing until a /Run (of
    the task) whose start counts (`ignored` /Runs are dropped, as IgnoreNew drops them), then a new collector."""

    def __init__(self, old_for=3, ignored=0, statuses=("Ready",)):
        self.old_for, self.ignored, self.statuses = old_for, ignored, list(statuses)
        self.calls, self.t, self.started = [], 0.0, False

    def deps(self):
        def health():
            self.calls.append(("health",))
            if self.old_for > 0:
                self.old_for -= 1
                return (PID, 100.0)
            return (7777, 0.5) if self.started else None

        def run(task):
            self.calls.append(("run", task))
            if self.ignored > 0:
                self.ignored -= 1
            else:
                self.started = True
            return 0

        def query(task):
            self.calls.append(("query", task))
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return rh.Deps(wait=lambda *a: self.calls.append(("wait",)) or "exited", query=query, run=run, health=health,
                       clock=lambda: self.t, sleep=lambda s: setattr(self, "t", self.t + s))


def test_recover_waits_for_the_old_collector_to_stop_answering_then_runs_the_logon_task():
    world = Answers(old_for=4)
    rh.recover(TASK, world.deps())
    kinds = [c[0] for c in world.calls]
    assert kinds[:5] == ["health"] * 5 and kinds.index("run") > kinds.index("query") and world.started
    assert ("wait",) not in world.calls and world.t == 4 * rh.POLL_S  # (it waited exactly while the old one answered)


def test_recover_waits_out_the_exit_budget_for_an_old_instance_still_ending():
    """Fresh review M1: a collector stops answering early in its stop and may hold its task instance through a long
    checkpoint: the old instance may stay Running for what is left of EXIT_WAIT_S, and the /Run that counts comes after."""
    world = Answers(old_for=2, statuses=["Running"] * 200 + ["Ready"])  # Running for 100 s after health stopped
    starts = []
    deps = world.deps()
    real_run = deps.run

    def run(task):
        starts.append(world.t)
        return real_run(task)
    rh.recover(TASK, dataclasses.replace(deps, run=run))
    assert world.started and starts[0] >= 100 and starts[0] < rh.EXIT_WAIT_S + 1


def test_recover_leaves_a_collector_that_still_answers_alone():
    world = Answers(old_for=10 ** 6)
    rh.recover(TASK, world.deps())
    assert not any(c[0] in ("run", "query") for c in world.calls)
    assert rh.EXIT_WAIT_S <= world.t <= rh.EXIT_WAIT_S + rh.POLL_S


def test_recover_never_raises():
    def broken(*_a):
        raise OSError("x")
    rh.recover(TASK, rh.Deps(wait=broken, query=broken, run=broken, health=broken, clock=lambda: 0.0, sleep=broken))


@pytest.mark.parametrize("ignored", [1, 3])
def test_a_run_ignored_while_the_old_instance_lived_on_is_resent_until_a_new_collector_answers(ignored):
    """Fix round M1 (b): the old instance still reads Running past the bound (or its status can't be read): /Run goes
    anyway and again every RESEND_S; the first ones are ignored (IgnoreNew), a later one starts the new collector."""
    world = Answers(old_for=0, ignored=ignored, statuses=["Running"])
    word, _seconds = rh.restart(PID, FT, TASK, world.deps())
    runs = [c for c in world.calls if c[0] == "run"]
    assert word == "ok" and len(runs) == ignored + 1 and all(c == ("run", TASK) for c in runs)


def test_the_helper_s_worst_case_stays_within_the_collector_s_wait():
    """Fix round M1: every outside call takes its whole timeout (each schtasks call RUN_TIMEOUT_S, each health call
    HEALTH_TIMEOUT_S) and nothing ever answers: the restart, and the recovery after a refused request, both end within
    the collector's RESTART_WAIT_S (so the next collector still reads the word)."""
    t = [0.0]

    def slow(seconds, value):
        def call(*_a):
            t[0] += seconds
            return value
        return call
    deps = rh.Deps(wait=lambda pid, created, timeout: (t.__setitem__(0, t[0] + timeout), "exited")[1],
                   query=slow(rh.RUN_TIMEOUT_S, "Running"), run=slow(rh.RUN_TIMEOUT_S, 0),
                   health=slow(rh.HEALTH_TIMEOUT_S, None), clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
    word, seconds = rh.restart(PID, FT, TASK, deps)
    # (the collector's wait counts from the run's start: the helper may start up to REQUEST_MAX_AGE_S after the request)
    assert word == "still running" and seconds + rh.REQUEST_MAX_AGE_S < launcher.RESTART_WAIT_S
    t[0] = 0.0
    runs = []

    def health_old(*_a):  # the old collector answers for most of the exit wait, then is gone
        t[0] += rh.HEALTH_TIMEOUT_S
        return (PID, 1.0) if t[0] < rh.EXIT_WAIT_S - 10 else None
    rh.recover(TASK, dataclasses.replace(deps, health=health_old, run=lambda task: (runs.append(t[0]),
                                                                                     t.__setitem__(0, t[0] + rh.RUN_TIMEOUT_S), 0)[2]))
    assert runs and runs[0] > rh.EXIT_WAIT_S - 10 and t[0] + rh.REQUEST_MAX_AGE_S < launcher.RESTART_WAIT_S
    assert rh.DEFAULT_PORT == 8766 and rh.RESEND_S == 5


def test_no_default_folder_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(rh, "default_folder", lambda: None)
    assert rh.main(["--from-request"], fake_deps([])) == 2
    monkeypatch.setattr(rh, "default_folder", lambda: (_ for _ in ()).throw(OSError("x")))
    assert rh.main(["--from-request"], fake_deps([])) == 2


def test_from_request_with_anything_after_it_is_bad_arguments(tmp_path):
    rh.write_request(tmp_path / rh.REQUEST_FILE, values(tmp_path))
    assert rh.main(["--from-request", str(tmp_path)], fake_deps([]), folder=tmp_path, now=lambda: NOW) == 2
    assert (tmp_path / rh.REQUEST_FILE).exists()  # (that is not the request mode: the file is not read)


def test_the_argv_mode_still_works(tmp_path):
    argv = rh.helper_argv(Path("C:/P/pythonw.exe"), PID, FT, TASK, tmp_path / rh.RESULT_FILE, PORT)[6:]
    assert rh.main(argv, fake_deps([])) == 0 and rh.read_result(tmp_path / rh.RESULT_FILE) == ("ok", 0)


def test_a_refused_word_is_read_and_served_like_the_others():
    assert "refused" in rh.WORDS and "refused" in schema.RESTART_WORD and set(schema.RESTART_WORD) == set(rh.RESULT_WORDS)
    assert api.c2_restart_view({"state": "done", "word": "refused", "seconds": 0})["word"] == "refused"


def test_the_helper_waits_for_the_logon_task_to_leave_running_before_run(env):
    """With a MemoryScheduler: the old instance is Running for three polls (its collector is still ending), then Ready;
    /Run comes only after it left Running."""
    env.build().enable()
    scheduler = env.scheduler
    scheduler.running.add(env.name)
    polls = []

    def query(task):
        polls.append(task)
        if len(polls) == 4:
            scheduler.running.discard(env.name)
        done = scheduler(["/Query", "/TN", task, "/FO", "CSV", "/NH"], 1)
        return rh.task_status(au.decode_output(done.out), task)

    def run(task):
        assert env.name not in scheduler.running  # never while the old instance runs
        return scheduler(["/Run", "/TN", task], 1).code
    t = [0.0]
    deps = rh.Deps(wait=lambda *a: "exited", query=query, run=run, health=lambda: (5151, 0.5), clock=lambda: t[0],
                   sleep=lambda s: t.__setitem__(0, t[0] + s))
    assert rh.restart(PID, FT, env.name, deps)[0] == "ok"
    assert len(polls) == 4 and scheduler.calls[-1] == ["/Run", "/TN", env.name]


# --- the launcher: prepare and commit ------------------------------------------------------------------------------------------
def test_a_collector_in_the_task_s_job_prepares_and_commits_through_the_restart_task(tmp_path):
    h = rh_harness(tmp_path, breakaway=NOT_ALLOWED)
    prepared, record = handed(h)
    assert h.launcher.jobs.spawned == [] and h.fake.events == ["status", "status", "start", "shutdown"]
    assert h.fake.started == [{"pid": PID, "created": FT, "task": TASK, "result": str(h.fake.result), "port": PORT,
                               "written": h.clock.wall()}]
    assert record.status == "running" and record.restart == {"state": "handed"}
    assert not hasattr(launcher, "no_breakaway_text")
    lines = prepared["summary"].splitlines()
    assert any(line.startswith(f"Helper: started by its own task, {RESTART_TASK}, outside the collector's job")
               for line in lines) and all(len(line) <= 300 for line in lines)
    assert ("It waits up to 150 s for this collector to exit and up to 30 s for the logon task's old instance to end, "
            "starts the logon task once, then waits up to 60 s for a signed answer from a new collector") in lines


@pytest.mark.parametrize("status", [Status(restart_current=False), Status(restart_current=None),
                                    Status(restart_name=None), Status(restart_name="MissionControl-Other"),
                                    Status(restart_name="MissionControl-AgentsRestart-ffffffffffff"),
                                    Status(restart_name=TASK)])
def test_a_missing_or_stale_restart_task_refuses_before_hello(tmp_path, status):
    h = rh_harness(tmp_path, hooks=Hooks(tmp_path / "store", status=status))
    got, answer = prepare(h)
    assert (got, answer["error"], answer["message"]) == (409, "restart task", launcher.RESTART_TASK_STALE)
    assert answer["message"] == ("Autostart's restart task is missing or out of date: turn autostart off and on (or "
                                 "Repair it) in Settings, then restart.")
    assert api.LAUNCH_MESSAGE_RX.fullmatch(answer["message"]) and not h.launcher._pending and not h.fake.started


def test_an_off_logon_task_still_gets_the_autostart_sentence_first(tmp_path):
    h = rh_harness(tmp_path, hooks=Hooks(tmp_path / "store", status=Status(registered=False, restart_current=False)))
    assert prepare(h)[1]["message"] == launcher.AUTOSTART_OFF


def nested(h, status="running", in_task_job=True):
    """An agent launch record; `in_task_job`: started by a collector whose job allows no breakaway (the logon task's)."""
    launch_id = add_record(h, kind="agent", status=status)
    h.launcher._records[launch_id].in_task_job = in_task_job
    return launch_id


@pytest.mark.parametrize("statuses,count", [(["running"], 1), (["running", "stopping"], 2), (["running"] * 3, 3)])
def test_in_the_task_s_job_a_live_launched_run_refuses_with_the_count(tmp_path, statuses, count):
    h = rh_harness(tmp_path, breakaway=NOT_ALLOWED)
    for status in statuses:
        nested(h, status)
    nested(h, "ended")  # an ended run never counts
    nested(h, in_task_job=False)  # nor one re-adopted from a collector in another job (review M1)
    got, answer = prepare(h)
    assert (got, answer["error"], answer["message"]) == (409, "runs keep the task", launcher.restart_nested_text(count))
    assert api.LAUNCH_MESSAGE_RX.fullmatch(answer["message"]) and not h.launcher._pending


def test_the_nested_sentences():
    """Fix round L3: "this collector's job" (a collector started another way can be in a no-breakaway job too)."""
    assert launcher.restart_nested_text(1) == ("1 agent run or loop proposer shares this collector's job, so a restart "
                                               "now could leave the collector down: wait for it to finish.")
    assert launcher.restart_nested_text(2) == ("2 agent runs or loop proposers share this collector's job, so a restart "
                                               "now could leave the collector down: wait for them to finish.")
    for n in (1, 2, 40):
        assert api.LAUNCH_MESSAGE_RX.fullmatch(launcher.restart_nested_text(n))


@pytest.mark.parametrize("breakaway", BREAKAWAYS, ids=[b.state for b in BREAKAWAYS])
def test_a_record_saved_before_c2b_counts_in_every_collector(tmp_path, breakaway):
    """Fix round L1 (and the fresh review's L2): a record without the flag (saved before C2b) may have been launched by
    a task-started collector and may be re-adopted by any collector: unknown counts as nested everywhere (the safe side,
    once, until such runs end)."""
    h = rh_harness(tmp_path, breakaway=breakaway)
    nested(h, in_task_job=None)
    assert prepare(h)[1]["message"] == launcher.restart_nested_text(1)
    assert launcher.Record.__dataclass_fields__["in_task_job"].default is None  # (a record without the key loads so)



@pytest.mark.parametrize("breakaway", BREAKAWAYS, ids=[b.state for b in BREAKAWAYS])
def test_runs_outside_the_task_s_job_never_block_whatever_this_collector_s_job(tmp_path, breakaway):
    """Review M1, one way: a task-started collector re-adopted the runs of a Terminal-started one (each in its own job,
    not in the task's): they don't keep the task Running, so a second restart goes ahead."""
    h = rh_harness(tmp_path, breakaway=breakaway)
    nested(h, in_task_job=False)
    nested(h, "stopping", in_task_job=False)
    assert prepare(h)[0] == 200


@pytest.mark.parametrize("breakaway", BREAKAWAYS, ids=[b.state for b in BREAKAWAYS])
def test_runs_in_the_task_s_job_block_whatever_this_collector_s_job(tmp_path, breakaway):
    """Review M1, the other way: runs a task-started collector launched, re-adopted by a collector started some other
    way, still keep the logon task's instance Running."""
    h = rh_harness(tmp_path, breakaway=breakaway)
    nested(h)
    assert prepare(h)[1]["message"] == launcher.restart_nested_text(1)


@pytest.mark.parametrize("breakaway,flag", [(NOT_ALLOWED, True), (Breakaway(True, 0x01000000, "allowed"), False),
                                            (Breakaway(True, 0, "silent"), False), (Breakaway(False, 0, "not in a job"), False)])
def test_a_launch_records_whether_it_sits_in_the_task_s_job_and_the_next_collector_keeps_it(tmp_path, breakaway, flag):
    from tests.test_agents_b7 import H
    h = H(tmp_path, jobs=FakeJobs(breakaway))
    prepared, _ = h.launch()
    record = h.record(prepared["launch_id"])
    assert record.status == "running" and record.in_task_job is flag
    again = launcher.Launcher(h.store_dir / launcher.LAUNCH_DIR, settings_path=h.settings_path, dashboard=h.dash,
                              git=launcher.GitRunner(), jobs=FakeJobs(), cli=lambda: None, presence=h.presence,
                              emit=h.events.extend, hash_value=h.launcher.hash_value, wall=h.clock.wall,
                              mono=h.clock.mono, start=lambda fn: fn())
    again._load_state()  # (what start() reads first)
    assert again._records[prepared["launch_id"]].in_task_job is flag  # saved with the record


def test_in_the_task_s_job_a_starting_launch_gets_the_runs_would_stop_sentence(tmp_path):
    h = rh_harness(tmp_path, breakaway=NOT_ALLOWED)
    add_record(h, kind="agent", status="starting")
    assert prepare(h)[1]["message"] == launcher.restart_blocked_text(1)


def test_a_launched_run_alive_after_the_commit_s_re_check_is_caught_under_the_lock(tmp_path, monkeypatch):
    h = rh_harness(tmp_path, breakaway=NOT_ALLOWED)
    status, prepared = prepare(h)
    real = h.launcher._restart_check

    def then_a_run(hooks):
        plan = real(hooks)
        nested(h)  # started by another thread just after the check
        return plan
    monkeypatch.setattr(h.launcher, "_restart_check", then_a_run)
    status, answer = commit(h, prepared)
    assert (status, answer["error"], answer["message"]) == (409, "runs keep the task", launcher.restart_nested_text(1))
    assert not h.fake.started and not h.fake.request.exists()


@pytest.mark.parametrize("change", ["result", "port", "pythonw"])
def test_a_changed_value_between_the_summary_and_the_commit_refuses(tmp_path, change):
    h = rh_harness(tmp_path)
    status, prepared = prepare(h)
    over = {"result": {"result_path": tmp_path / "elsewhere" / rh.RESULT_FILE}, "port": {"port": PORT + 1},
            "pythonw": {"pythonw": Path("C:/Other/pythonw.exe")}}[change]
    h.launcher.restart = dataclasses.replace(h.launcher.restart, **over)
    status, answer = commit(h, prepared)
    assert (status, answer["error"]) == (409, "restart changed") and not h.fake.started


@pytest.mark.parametrize("code", [1, -1, 0x80070005])
def test_a_failed_run_of_the_restart_task_fails_the_run_and_the_collector_stays_up(tmp_path, code):
    h = rh_harness(tmp_path, hooks=Hooks(tmp_path / "store", run_code=code))
    prepared, record = handed(h)
    assert record.status == "ended" and record.end_reason == "error" and record.restart == {"state": "ended"}
    assert not h.fake.shutdowns and h.fake.events[-1] == "start" and not h.fake.request.exists()
    assert by_type(h.events, "run.ended")[-1]["data"]["outcome"] == "fail" and not by_type(h.events, "job.result")
    assert not h.launcher._restart_wait and prepare(h)[0] == 200  # not held back: no helper was started


@pytest.mark.parametrize("label", [au.REFUSED_IN_TESTS, au.NO_SCHTASKS, au.ACCESS_DENIED, au.SCHEDULER_FAILED])
def test_a_restart_task_that_cannot_run_at_all_fails_the_same_way(tmp_path, label):
    h = rh_harness(tmp_path, hooks=Hooks(tmp_path / "store", start_error=au.RunnerError(label)))
    prepared, record = handed(h)
    assert record.end_reason == "error" and not h.fake.shutdowns and not h.fake.request.exists()
    assert prepare(h)[0] == 200  # no helper was started: the next restart is not held back


def test_a_run_that_timed_out_holds_back_the_next_restart_for_the_wait(tmp_path):
    """Review L3: schtasks gave no answer in time, so the task may have started the helper (which may have read the
    request): the collector stays up, the run ends as error, and no second helper is started within the wait."""
    assert launcher.RUN_TIMED_OUT == au.TIMED_OUT
    h = rh_harness(tmp_path, hooks=Hooks(tmp_path / "store", start_error=au.RunnerError(au.TIMED_OUT)))
    prepared, record = handed(h)
    assert record.end_reason == "error" and not h.fake.shutdowns and not h.fake.request.exists()
    got, answer = prepare(h)
    assert (got, answer["error"]) == (409, "restart under way")
    h.clock.advance(launcher.RESTART_WAIT_S + 1)
    assert prepare(h)[0] == 200


def test_a_request_that_cannot_be_written_never_runs_the_task(tmp_path):
    h = rh_harness(tmp_path)
    h.launcher.restart = dataclasses.replace(h.launcher.restart, request_path=tmp_path / "gone" / rh.REQUEST_FILE)
    prepared, record = handed(h)
    assert record.end_reason == "error" and "start" not in h.fake.events and not h.fake.shutdowns


def test_a_restart_task_removed_between_the_summary_and_the_commit_refuses(tmp_path):
    h = rh_harness(tmp_path)
    status, prepared = prepare(h)
    h.fake.status_value = Status(restart_current=False)
    status, answer = commit(h, prepared)
    assert (status, answer["error"]) == (409, "restart task") and not h.fake.started


def test_a_refused_word_ends_the_restart_as_failed(tmp_path):
    h = rh_harness(tmp_path)
    prepared, record = handed(h)
    rh.write_result(h.fake.result, rh.REFUSED, 0)
    fresh = next_collector(h)
    fresh.start()
    again = fresh._records[record.launch_id]
    assert again.status == "ended" and again.outcome == "fail" and again.restart["word"] == "refused"
    assert by_type(h.events, "job.result")[-1]["data"] == {"launch_id": record.launch_id, "word": "refused",
                                                           "seconds": 0}


# --- "the collector was started by the task": a whole restart, then another ------------------------------------------------
class TaskWorld:
    """The real Autostart over a MemoryScheduler for a synthetic checkout; the logon task's instance is "Running" while
    its collector lives. Running the restart task records that Task Scheduler started the helper (it runs later, when
    the test lets the old collector go); running the logon task starts a "new collector" (a new pid)."""

    def __init__(self, tmp_path: Path):
        self.root = make_checkout(tmp_path, "Task Checkout")
        python = make_python(tmp_path, "Python 3.15")
        self.scheduler = au.MemoryScheduler(on_run=self.on_run)
        self.auto = au.Autostart(self.root, runner=self.scheduler, interpreter=python, user_sid=SID,
                                 health=lambda: api.CollectorAnswer("down"), user_names=lambda sid: (),
                                 sid_of=lambda name: None, sleep=lambda s: None, monotonic=lambda: 0.0)
        assert self.auto.enable().ok
        self.pid = PID
        self.helpers = 0  # restart task runs not yet handled
        self.scheduler.running.add(self.auto.name)  # this collector was started by the logon task

    def on_run(self, name):
        if name == self.auto.restart_name:
            self.helpers += 1
        elif name == self.auto.name:
            self.pid += 1000  # a new collector, from the logon task
            self.scheduler.running.add(name)

    def run_helper(self, folder: Path, now: float) -> int:
        """Task Scheduler's helper: the real --from-request mode, its outside calls faked over this world."""
        assert self.helpers == 1
        self.helpers = 0
        old = self.pid
        self.scheduler.running.discard(self.auto.name)  # the old collector exited: its instance ends
        t = [0.0]

        def query(task):
            done = self.scheduler(["/Query", "/TN", task, "/FO", "CSV", "/NH"], 1)
            return rh.task_status(au.decode_output(done.out), task)
        deps = rh.Deps(wait=lambda pid, created, timeout: "exited" if pid == old else "not that process", query=query,
                       run=lambda task: self.scheduler(["/Run", "/TN", task], 1).code,
                       health=lambda: (self.pid, 0.5) if self.pid != old else None, clock=lambda: t[0],
                       sleep=lambda s: t.__setitem__(0, t[0] + s))
        return rh.main(["--from-request"], deps, folder=folder, now=lambda: now, task=self.auto.name)

    def hooks(self, fake: Hooks) -> rh.Hooks:
        def run_task():
            fake.events.append("start")
            return self.auto.run_restart_task()
        return dataclasses.replace(fake.hooks(), status=self.auto.status, run_task=run_task,
                                   me=lambda: (self.pid, FT + self.pid))


def collector_after(h, world, fake):
    fresh = next_collector(h)
    fresh.jobs = FakeJobs(NOT_ALLOWED)  # the new collector runs in the logon task's job too
    fresh.restart = world.hooks(fake)
    return fresh


def test_the_collector_started_by_the_task_restarts_and_restarts_again(tmp_path):
    world = TaskWorld(tmp_path)
    fake = Hooks(tmp_path / "store")
    h = rh_harness(tmp_path, breakaway=NOT_ALLOWED, hooks=fake)
    h.launcher.restart = world.hooks(fake)
    pids = [world.pid]
    for turn in (1, 2):
        status, prepared = prepare(h)
        assert status == 200, prepared
        assert f"Helper: started by its own task, {world.auto.restart_name}" in prepared["summary"]
        status, answer = commit(h, prepared)
        assert status == 200, answer
        record = h.record(prepared["launch_id"])
        assert record.restart == {"state": "handed"} and h.launcher.jobs.spawned == []  # never a spawn
        runs = [c for c in world.scheduler.calls if c[0] == "/Run"]
        assert runs[-1] == ["/Run", "/TN", world.auto.restart_name]  # the collector runs only the restart task
        assert fake.request.exists() and fake.shutdowns == [1] * turn
        assert world.run_helper(fake.folder, h.clock.wall() + 3) == 0  # the old collector has gone; Task Scheduler's
        assert not fake.request.exists()  # helper read the request (and deleted it), then ran the logon task
        assert world.scheduler.calls[-1] == ["/Run", "/TN", world.auto.name] and world.pid != pids[-1]
        pids.append(world.pid)
        h.clock.advance(20)
        fresh = collector_after(h, world, fake)
        fresh.start()
        again = fresh._records[record.launch_id]
        assert again.status == "ended" and again.outcome == "success", again
        assert again.restart == {"state": "done", "word": "ok", "seconds": 0}
        assert by_type(h.events, "job.result")[-1]["data"]["launch_id"] == record.launch_id
        h.launcher = fresh  # the next turn restarts the collector the task brought back
    assert len(set(pids)) == 3 and len([c for c in world.scheduler.calls if c[:3] == ["/Run", "/TN",
                                                                                      world.auto.restart_name]]) == 2


def test_an_older_setup_refuses_before_hello_until_repaired(tmp_path):
    world = TaskWorld(tmp_path)
    del world.scheduler.tasks[world.auto.restart_name]  # the setup from before C2b: the logon task only
    fake = Hooks(tmp_path / "store")
    h = rh_harness(tmp_path, breakaway=NOT_ALLOWED, hooks=fake)
    h.launcher.restart = world.hooks(fake)
    status, answer = prepare(h)
    assert (status, answer["error"], answer["message"]) == (409, "restart task", launcher.RESTART_TASK_STALE)
    assert not any(c[0] == "/Run" for c in world.scheduler.calls) and not h.launcher._pending
    assert world.auto.repair().ok
    assert prepare(h)[0] == 200


def test_a_stale_restart_task_refuses_before_hello(tmp_path):
    world = TaskWorld(tmp_path)
    text = world.scheduler.tasks[world.auto.restart_name]
    world.scheduler.tasks[world.auto.restart_name] = text.replace(">Parallel<", ">IgnoreNew<")
    fake = Hooks(tmp_path / "store")
    h = rh_harness(tmp_path, breakaway=NOT_ALLOWED, hooks=fake)
    h.launcher.restart = world.hooks(fake)
    assert prepare(h)[1]["message"] == launcher.RESTART_TASK_STALE


# --- fix round H1: loop proposers in the task's job ---------------------------------------------------------------------------
def proposer_world(tmp_path, breakaway):
    from tests.loop_wiring_harness import LH, RunJobs, idle_proposer
    h = LH(tmp_path / "h", jobs=RunJobs(breakaway))
    run_id = h.start_loop()
    h.drive(run_id, propose=idle_proposer,
            until=lambda: any(c["role"] == "propose" and c["status"] == "running" for c in h.run(run_id).children.values()))
    child = next(c for c in h.run(run_id).children.values() if c["role"] == "propose")
    return h, run_id, child


@pytest.mark.parametrize("breakaway,flag", [(NOT_ALLOWED, True), (Breakaway(True, 0x01000000, "allowed"), False)])
def test_a_running_proposer_in_the_task_s_job_refuses_a_restart_before_hello(tmp_path, breakaway, flag):
    h, run_id, child = proposer_world(tmp_path, breakaway)
    assert child["in_task_job"] is flag
    with h.launcher._lock:
        assert h.launcher._restart_blockers() == 0  # a running proposer is no blocker (its job outlives the collector)
        assert h.wiring.nested_count() == int(flag)
    fake = Hooks(tmp_path / "store-r")
    if flag:
        with pytest.raises(launcher.LaunchError) as refused:
            h.launcher._restart_check(fake.hooks())
        assert (refused.value.status, refused.value.error, refused.value.message) == (
            409, "runs keep the task", launcher.restart_nested_text(1))
    else:
        assert h.launcher._restart_check(fake.hooks()).task == TASK


def test_the_proposer_s_flag_is_saved_and_a_proposer_saved_before_c2b_loads_as_unknown(tmp_path):
    from core.agents import loop_wiring
    from tests.loop_wiring_harness import state_doc
    h, run_id, child = proposer_world(tmp_path, NOT_ALLOWED)
    saved = next(r for r in state_doc(h)["loops"]["runs"] if r["run_id"] == run_id)
    assert saved["children"][child["key"]]["in_task_job"] is True
    old = json.loads(json.dumps(saved))
    for c in old["children"].values():
        del c["in_task_job"]  # a state file written before C2b
    run = loop_wiring._run_from(old)
    assert run is not None and run.children[child["key"]]["in_task_job"] is None
    bad = json.loads(json.dumps(saved))
    bad["children"][child["key"]]["in_task_job"] = "yes"
    assert loop_wiring._run_from(bad) is None
    h.wiring.runs[run_id] = run
    with h.launcher._lock:
        assert h.wiring.nested_count() == 1  # unknown counts (the safe side)
    run.children[child["key"]]["in_task_job"] = False
    with h.launcher._lock:
        assert h.wiring.nested_count() == 0


def test_a_flagged_proposer_re_adopted_by_a_collector_outside_the_task_s_job_still_counts(tmp_path):
    """Fresh review L7: the flag is the proposer's own (saved), never this collector's job: a Terminal-started collector
    (breakaway allowed) that re-adopts it still refuses."""
    from core.agents import loop_wiring
    from tests.loop_wiring_harness import state_doc
    h, run_id, child = proposer_world(tmp_path, NOT_ALLOWED)
    saved = next(r for r in state_doc(h)["loops"]["runs"] if r["run_id"] == run_id)
    h.launcher.jobs = FakeJobs(Breakaway(True, 0x01000000, "allowed"))
    h.launcher._breakaway = None
    h.wiring.runs[run_id] = loop_wiring._run_from(json.loads(json.dumps(saved)))
    with pytest.raises(launcher.LaunchError) as refused:
        h.launcher._restart_check(Hooks(tmp_path / "store-r").hooks())
    assert refused.value.message == launcher.restart_nested_text(1)
