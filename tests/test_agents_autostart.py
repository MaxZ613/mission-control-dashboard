"""Stage 3 A7: the start-at-logon mechanism (core/agents/autostart.py), its CLI (tools/agents_autostart.py) and the signed
switch route in server.py (docs/briefs/s3-a7-autostart.md).

Nothing here touches the real Task Scheduler, Startup folder or registry: every Autostart gets an in-memory
MemoryScheduler (or a scripted runner), and the tests that build the REAL runner prove it refuses to run under pytest.
Checkout folders, interpreters and SIDs are synthetic, in tmp_path; the checkout names contain spaces, as the real one does.
"""

import io
import json
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from as_hello import demo_hello  # 5.2 AS
from fastapi.testclient import TestClient
from helpers import make_app
from hypothesis import given, settings, strategies as hst

from core.agents import api, autostart as au
from tools import agents_autostart as cli
from tools import demo_agents as da

SID = "S-1-5-21-111111111-222222222-333333333-1001"
SID_NAMES = {"microsoftaccount\\max@example.com", "max@example.com", "azuread\\maxuser"}  # other names of SID
OTHER_SID = "S-1-5-21-111111111-222222222-333333333-1002"
KEY = bytes.fromhex("5a" * 32)
NS = {"t": au.NS}
WATCHDOG_XML = "<Repetition><Interval>PT1M</Interval>"  # 5.2 SF3 (the restart-on-failure Interval is PT1M too)


# --- fixtures -----------------------------------------------------------------------------------------------------------------
def make_checkout(base: Path, name: str = "My Project Folder") -> Path:
    root = base / name
    (root / "core" / "agents").mkdir(parents=True)
    (root / "core" / "agents" / "collector.py").write_text("# synthetic\n", encoding="utf-8")
    (root / "core" / "agents" / "restart_helper.py").write_text("# synthetic\n", encoding="utf-8")  # C2b's restart task
    return root


def make_python(base: Path, name: str = "Python 3.15") -> Path:
    exe = base / name / "pythonw.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"")
    return exe


class Health:
    """A scripted collector: health answers from a list (the last one repeats); shutdown records the call."""

    def __init__(self, states=("down",), shutdown_state="ok"):
        self.states = list(states)
        self.shutdowns = 0
        self.shutdown_state = shutdown_state

    def health(self):
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if state == "ok":
            return api.CollectorAnswer("ok", {"ok": True, "pid": 4242}, 200)
        return api.CollectorAnswer(state)

    def shutdown(self):
        self.shutdowns += 1
        if self.shutdown_state == "raise":
            raise OSError("synthetic")
        return api.CollectorAnswer(self.shutdown_state, {"ok": True}, 200)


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
    health = Health()
    clock = Clock()

    def build(**over):
        where = over.pop("root", root)
        kw = dict(runner=scheduler, interpreter=python, user_sid=SID, health=health.health, shutdown=health.shutdown,
                  user_names=lambda sid: ("HOST\\maxuser", "maxuser") if sid == SID else (),
                  sid_of=lambda name: SID if name.casefold() in SID_NAMES else None,
                  sleep=clock.sleep, monotonic=clock.monotonic)
        kw.update(over)
        return au.Autostart(where, **kw)

    class Env:
        pass

    e = Env()
    e.tmp, e.root, e.python, e.scheduler, e.health, e.clock, e.build = tmp_path, root, python, scheduler, health, clock, build
    return e


def verbs(scheduler) -> list[str]:
    return ["/List" if c[:2] == ["/Query", "/FO"] else c[0] for c in scheduler.calls]


def registered_xml(e) -> ET.Element:
    return ET.fromstring(e.scheduler.tasks[au.task_name(e.root)])


# --- names and the command ------------------------------------------------------------------------------------------------
def test_the_task_name_is_fixed_and_carries_a_per_checkout_hash(tmp_path):
    a, b = make_checkout(tmp_path, "Checkout A"), make_checkout(tmp_path, "Checkout B")
    name = au.task_name(a)
    assert name.startswith("MissionControl-AgentsCollector-") and len(name) == len(au.TASK_PREFIX) + 12
    assert all(c in "0123456789abcdef" for c in name[len(au.TASK_PREFIX):])
    assert au.task_name(b) != name  # a worktree or a test checkout never shares the real task
    assert au.task_name(a) == name  # deterministic
    # the same folder spelled differently (case, a trailing dot segment) is the same checkout
    assert au.task_name(Path(str(a).upper())) == name
    assert au.task_name(a / "core" / "..") == name
    assert " " not in name


def test_the_real_checkouts_name_is_not_a_test_checkouts(tmp_path):
    assert au.task_name(au.checkout_root()) != au.task_name(make_checkout(tmp_path))


def test_in_worktree_is_told_by_the_claude_worktrees_folder(tmp_path):
    assert au.in_worktree(tmp_path / "repo" / ".claude" / "worktrees" / "wt-1")
    assert au.in_worktree(tmp_path / "repo" / ".Claude" / "Worktrees" / "wt-1")
    assert not au.in_worktree(tmp_path / "repo")
    assert not au.in_worktree(tmp_path / "worktrees" / ".claude")


def test_the_command_runs_the_base_pythonw_with_fixed_arguments_in_the_checkout(env):
    command = env.build().expected()
    assert command.interpreter == str(env.python)
    assert command.arguments == ("-E", "-s", "-S", "-m", "core.agents.collector", "--background")
    assert command.working_dir == str(env.root.resolve())
    assert command.logon_user == SID and command.principal_user == SID and command.run_level == "LeastPrivilege"


def test_base_pythonw_is_the_base_interpreters_windowless_one():
    exe = au.base_pythonw()
    assert exe.name.casefold() == "pythonw.exe"
    assert ".venv" not in [p.casefold() for p in exe.parts]  # never the virtual environment's launcher
    assert exe.is_file()


def test_the_task_xml_quotes_nothing_but_a_spaced_program_and_escapes_every_value(tmp_path):
    root = make_checkout(tmp_path, "A & B Project 'x' (1)")
    python = make_python(tmp_path, "Program Files & Co")
    text = au.task_xml(au.expected_command(root, python, SID))
    assert text.startswith('<?xml version="1.0" encoding="UTF-16"?>')
    task = ET.fromstring(text)
    exec_ = task.find("t:Actions/t:Exec", NS)
    assert exec_.find("t:Command", NS).text == f'"{python}"'  # a space: quoted, the one place quotes belong
    assert exec_.find("t:WorkingDirectory", NS).text == str(root.resolve())  # never quoted (it would break "Start in")
    assert exec_.find("t:Arguments", NS).text == "-E -s -S -m core.agents.collector --background"
    assert "&amp;" in text and "A & B" not in text  # escaped by ElementTree
    parsed = au.parse_task_xml(text)
    assert parsed.interpreter == str(python) and parsed.working_dir == str(root.resolve())


def test_a_program_without_a_space_is_not_quoted(tmp_path):
    python = make_python(tmp_path, "Python315")
    text = au.task_xml(au.expected_command(make_checkout(tmp_path), python, SID))
    assert f"<Command>{python}</Command>" in text


def test_the_task_definition_is_per_user_least_privilege_and_restarts(env):
    env.build().enable()
    task = registered_xml(env)
    trigger = task.find("t:Triggers/t:LogonTrigger", NS)
    assert trigger.find("t:UserId", NS).text == SID  # "at logon of this user": the only logon trigger a non-admin may set
    assert trigger.find("t:Enabled", NS).text == "true"
    principal = task.find("t:Principals/t:Principal", NS)
    assert principal.find("t:UserId", NS).text == SID
    assert principal.find("t:LogonType", NS).text == "InteractiveToken"  # no stored password, no S4U
    assert principal.find("t:RunLevel", NS).text == "LeastPrivilege"
    assert "HighestAvailable" not in env.scheduler.tasks[au.task_name(env.root)]
    settings_ = task.find("t:Settings", NS)
    assert settings_.find("t:ExecutionTimeLimit", NS).text == "PT0S"  # the default (72 h) would end it
    assert settings_.find("t:RestartOnFailure/t:Count", NS).text == "3"
    assert settings_.find("t:RestartOnFailure/t:Interval", NS).text == "PT1M"
    assert settings_.find("t:MultipleInstancesPolicy", NS).text == "IgnoreNew"
    assert settings_.find("t:DisallowStartIfOnBatteries", NS).text == "false"
    assert settings_.find("t:StopIfGoingOnBatteries", NS).text == "false"
    assert settings_.find("t:Priority", NS).text == "7"
    assert task.find("t:Actions", NS).get("Context") == "Author" and principal.get("id") == "Author"


def test_the_create_call_is_an_argument_list_with_an_xml_file_that_is_removed(env):
    seen = {}
    real = env.scheduler.__call__

    def spy(args, timeout):
        if args[0] == "/Create":
            path = Path(args[args.index("/XML") + 1])
            seen[args[2]] = {"path": path, "exists": path.is_file(), "bom": path.read_bytes()[:2]}
        return real(args, timeout)

    env.build(runner=spy).enable()
    creates = [c for c in env.scheduler.calls if c[0] == "/Create"]
    names = [au.task_name(env.root), au.restart_task_name(env.root)]  # C2b: the logon task, then the restart task
    assert creates == [["/Create", "/TN", name, "/XML", str(seen[name]["path"]), "/F"] for name in names]
    for name in names:
        assert seen[name]["exists"] and seen[name]["bom"] == b"\xff\xfe"  # UTF-16 with its BOM, as schtasks expects
        assert not seen[name]["path"].exists() and not seen[name]["path"].parent.exists()  # the temp folder is gone


@settings(max_examples=200, deadline=None)
@given(hst.lists(hst.text(alphabet=hst.sampled_from(list('ab \\"\t-:.')), max_size=8), max_size=6))
def test_split_arguments_is_the_inverse_of_list2cmdline(args):
    assert au.split_arguments(subprocess.list2cmdline(args)) == tuple(args)


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-8", "oem"])
def test_task_xml_is_read_back_from_every_pipe_encoding(env, encoding):
    text = au.task_xml(env.build().expected())
    data = text.encode(encoding)
    parsed = au.parse_task_xml(au.decode_output(data))
    assert parsed == env.build().expected()
    # a pipe that adds a newline (or a BOM, then whitespace) before the declaration still parses
    assert au.parse_task_xml("\r\n" + text) == parsed
    assert au.parse_task_xml(chr(0xFEFF) + " \r\n" + text) == parsed


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16"])
def test_utf16_output_decodes_with_or_without_a_bom(encoding):
    """Expat would guess UTF-16 for the XML by itself; the CSV listing has no such help."""
    text = '"\\MissionControl-Agents' 'Collector-0123456789ab","N/A","Ready"\r\n'
    assert au.decode_output(text.encode(encoding)) == text


def test_a_utf16_listing_without_a_bom_still_finds_the_task(env):
    env.build().enable()
    rows = "".join(f'"\\{name}","N/A","Ready"\r\n' for name in env.scheduler.tasks)
    env.scheduler.fail["/List"] = au.RunResult(0, rows.encode("utf-16-le"))
    status = env.build().status()
    assert status.registered is True and status.state == "on"


def test_a_task_without_an_exec_action_or_bad_xml_has_no_command():
    assert au.parse_task_xml("<not xml") is None
    assert au.parse_task_xml(f'<Task xmlns="{au.NS}"><Actions/></Task>') is None


def test_decode_output_never_raises_on_bytes_of_no_encoding():
    assert isinstance(au.decode_output(bytes(range(256))), str)


# --- status, enable, disable: idempotence --------------------------------------------------------------------------------
def test_status_is_off_on_a_clean_system(env):
    status = env.build().status()
    assert status.state == "off" and status.registered is False and status.current is None and status.error is None
    assert status.as_json()["name"] == au.task_name(env.root)
    assert verbs(env.scheduler) == ["/List"]  # a name not listed is not queried


def test_enable_registers_once_and_a_second_enable_changes_nothing(env):
    first = env.build().enable()
    assert first.ok and first.changed and first.note == "on" and first.status.state == "on"
    second = env.build().enable()
    assert second.ok and not second.changed and second.note == "already on"
    assert verbs(env.scheduler).count("/Create") == 2  # C2b: the logon task and the restart task, once each
    assert sorted(env.scheduler.tasks) == [au.task_name(env.root), au.restart_task_name(env.root)]


def test_disable_removes_it_once_and_a_second_disable_changes_nothing(env):
    env.build().enable()
    first = env.build().disable()
    assert first.ok and first.changed and first.note == "off" and first.status.state == "off"
    second = env.build().disable()
    assert second.ok and not second.changed and second.note == "already off"
    assert verbs(env.scheduler).count("/Delete") == 2 and env.scheduler.tasks == {}  # C2b: both tasks, once


def test_dry_runs_change_nothing_and_say_what_they_would_do(env):
    plan = env.build().enable(dry_run=True)
    assert plan.ok and not plan.changed and plan.note == "dry run" and env.scheduler.tasks == {}
    assert plan.plan[0].startswith(f"register task {au.task_name(env.root)}")
    assert any(str(env.python) in line for line in plan.plan) and any(str(env.root.resolve()) in line for line in plan.plan)
    env.build().enable()
    before = dict(env.scheduler.tasks)
    off = env.build().disable(dry_run=True)
    assert off.ok and off.plan == [f"delete task {au.task_name(env.root)}",
                                   f"delete task {au.restart_task_name(env.root)}"] and env.scheduler.tasks == before
    assert "/Create" not in verbs(env.scheduler)[verbs(env.scheduler).index("/Create") + 2:]  # (C2b: two creates)
    assert "/Delete" not in verbs(env.scheduler)


def test_status_says_the_collector_is_running_from_its_health_check(env):
    env.health.states = ["ok"]
    status = env.build().status()
    assert status.collector == "running" and status.pid == 4242
    env.health.states = ["unverified"]
    assert env.build().status().collector == "unverified"
    assert env.build(health=None).status().collector == "not_running"

    def boom():
        raise RuntimeError("synthetic")

    assert env.build(health=boom).status().collector == "unverified"  # never a crash of the switch


@pytest.mark.parametrize("answer,expected", [
    (api.CollectorAnswer("down"), ("not_running", None)),
    (None, ("unverified", None)),  # no client to ask (no app key): something may run
    (api.CollectorAnswer("ok", {"ok": True, "pid": 7}, 200), ("running", 7)),
    (api.CollectorAnswer("ok", {"ok": True}, 200), ("running", None)),
    (api.CollectorAnswer("ok", {"ok": True, "pid": True}, 200), ("running", None)),
    (api.CollectorAnswer("ok", {"ok": True, "pid": -3}, 200), ("running", None)),
    (api.CollectorAnswer("unverified", status=200), ("unverified", None)),
    (api.CollectorAnswer("error", {"error": "x"}, 500), ("unverified", None)),
])
def test_collector_state_maps_every_answer(answer, expected):
    assert au.collector_state(answer) == expected


# --- stale commands ---------------------------------------------------------------------------------------------------------
def register_with(e, **changes):
    """Register this checkout's task with a command that differs from what enable would write."""
    expected = e.build().expected()
    fields = {**expected.__dict__, **changes}
    e.scheduler.tasks[au.task_name(e.root)] = au.task_xml(au.TaskCommand(**fields))
    # C2b: with a current restart task beside it, so only the logon task's own problems show
    e.scheduler.tasks[au.restart_task_name(e.root)] = au.restart_task_xml(e.build().expected_restart())


@pytest.mark.parametrize("change,problem", [
    ({"interpreter": "C:\\Gone\\Python 3.14\\pythonw.exe"}, "interpreter missing"),
    ({"arguments": ("-m", "core.agents.collector")}, "arguments changed"),
    ({"logon_user": OTHER_SID}, "other user"),
])
def test_a_stale_command_is_flagged(env, change, problem):
    register_with(env, **change)
    status = env.build().status()
    assert status.state == "stale" and status.registered and status.current is False and problem in status.problems


def test_an_upgraded_interpreter_is_flagged_as_changed(env):
    register_with(env, interpreter=str(make_python(env.tmp, "Python 3.14")))
    assert env.build().status().problems == ("interpreter changed",)


def test_a_moved_checkout_is_flagged_as_module_missing(env):
    register_with(env, working_dir=str(env.tmp / "Old Location"))
    status = env.build().status()
    assert {"module missing", "working folder changed"} <= set(status.problems) and status.state == "stale"


def test_an_elevated_or_triggerless_task_is_flagged(env):
    name = au.task_name(env.root)
    good = au.task_xml(env.build().expected())
    env.scheduler.tasks[name] = good.replace("<RunLevel>LeastPrivilege</RunLevel>", "<RunLevel>HighestAvailable</RunLevel>")
    assert "runs elevated" in env.build().status().problems
    start, end = good.index("<Triggers>"), good.index("</Triggers>") + len("</Triggers>")
    env.scheduler.tasks[name] = good[:start] + good[end:]
    assert "no logon trigger" in env.build().status().problems


def test_enable_re_registers_a_stale_task_and_it_is_current_afterwards(env):
    register_with(env, interpreter=str(make_python(env.tmp, "Python 3.14")))
    outcome = env.build().enable()
    assert outcome.ok and outcome.changed and outcome.note == "repaired" and outcome.status.state == "on"
    assert outcome.plan[0].startswith("re-register task") and "interpreter changed" in outcome.plan[0]


def test_a_task_with_our_name_but_not_our_shape_is_never_touched(env):
    foreign = au.TaskCommand("C:\\Tools\\other.exe", ("--serve",), str(env.root), SID, SID, "LeastPrivilege")
    env.scheduler.tasks[au.task_name(env.root)] = au.task_xml(foreign)
    before = dict(env.scheduler.tasks)
    status = env.build().status()
    assert status.state == "stale" and status.ours is False and status.problems == (au.NOT_OURS,)
    for outcome in (env.build().enable(), env.build().disable(), env.build().repair()):
        assert not outcome.ok and outcome.error == au.NOT_OURS
    assert env.scheduler.tasks == before and "/Create" not in verbs(env.scheduler) and "/Delete" not in verbs(env.scheduler)


@pytest.mark.parametrize("command,ours", [
    (au.TaskCommand("C:\\P\\pythonw.exe", ("-m", "core.agents.collector"), "C:\\x"), True),
    (au.TaskCommand("C:\\P\\PythonW.EXE", ("-E", "-m", "core.agents.collector", "--x"), "C:\\x"), True),
    (au.TaskCommand("C:\\P\\python.exe", ("-m", "core.agents.collector"), "C:\\x"), False),
    (au.TaskCommand("C:\\P\\pythonw.exe", ("-m", "core.agents.other"), "C:\\x"), False),
    (au.TaskCommand("C:\\P\\pythonw.exe", ("core.agents.collector", "-m"), "C:\\x"), False),
    (au.TaskCommand("C:\\P\\pythonw.exe", (), "C:\\x"), False),
])
def test_is_ours_needs_pythonw_running_our_module(command, ours):
    assert au.is_ours(command) is ours


# --- other checkouts and repair ---------------------------------------------------------------------------------------------
def add_other(e, folder: Path, *, exists=True, interpreter=None, command=None):
    root = make_checkout(e.tmp, folder.name) if exists else folder
    cmd = command or au.expected_command(root, interpreter or e.python, SID)
    e.scheduler.tasks[au.task_name(root)] = au.task_xml(cmd)
    return au.task_name(root)


def test_status_counts_other_checkouts_tasks_and_the_dead_ones(env):
    live = add_other(env, env.tmp / "Live Worktree")
    dead = add_other(env, env.tmp / "Moved Away", exists=False)
    gone_python = add_other(env, env.tmp / "Old Python", interpreter=env.tmp / "nowhere" / "pythonw.exe")
    status = env.build().status()
    assert status.others == 3 and status.others_stale == 2 and status.state == "off"
    assert {live, dead, gone_python} <= set(env.scheduler.tasks)


def test_repair_removes_only_dead_tasks_of_our_shape_and_never_turns_autostart_on(env):
    live = add_other(env, env.tmp / "Live Worktree")
    dead = add_other(env, env.tmp / "Moved Away", exists=False)
    foreign_name = au.TASK_PREFIX + "0123456789ab"
    env.scheduler.tasks[foreign_name] = au.task_xml(
        au.TaskCommand(str(env.tmp / "missing" / "tool.exe"), ("x",), str(env.tmp / "missing"), SID, SID, "LeastPrivilege"))
    dry = env.build().repair(dry_run=True)
    assert dry.ok and dry.plan == [f"delete stale task {dead}"] and dead in env.scheduler.tasks
    outcome = env.build().repair()
    assert outcome.ok and outcome.changed and outcome.note == "repaired"
    assert dead not in env.scheduler.tasks and live in env.scheduler.tasks and foreign_name in env.scheduler.tasks
    assert au.task_name(env.root) not in env.scheduler.tasks  # off stays off
    assert outcome.status.others_stale == 0
    again = env.build().repair()
    assert again.ok and not again.changed and again.note == "nothing to repair"


def test_repair_re_registers_a_stale_own_task_and_removes_dead_ones(env):
    register_with(env, arguments=("-m", "core.agents.collector"))
    dead = add_other(env, env.tmp / "Moved Away", exists=False)
    outcome = env.build().repair()
    assert outcome.ok and outcome.note == "repaired" and outcome.status.state == "on" and dead not in env.scheduler.tasks
    assert outcome.plan[-1] == f"delete stale task {dead}"


def test_a_dead_other_checkout_makes_the_switch_stale_until_repaired(env):
    env.build().enable()
    add_other(env, env.tmp / "Moved Away", exists=False)
    assert env.build().status().state == "stale"
    env.build().repair()
    assert env.build().status().state == "on"


# --- every failure the runner can report -----------------------------------------------------------------------------------
@pytest.mark.parametrize("verb", ["/List", "/Query", "/Create", "/Delete", "/Run"])
def test_access_denied_is_reported_and_changes_nothing(env, verb):
    if verb in ("/Query", "/Delete", "/Run"):
        env.build().enable()
    before = dict(env.scheduler.tasks)
    env.scheduler.fail[verb] = au.MemoryScheduler.DENIED
    switch = env.build()
    outcome = {"/List": switch.enable, "/Query": switch.disable, "/Create": switch.enable, "/Delete": switch.disable,
               "/Run": switch.start}[verb]()
    assert not outcome.ok and outcome.error == au.ACCESS_DENIED
    assert env.scheduler.tasks == before


def test_a_query_failure_for_a_listed_task_is_an_error_not_off(env):
    env.build().enable()
    env.scheduler.fail["/Query"] = au.RunResult(1, b"", b"ERROR: something else\r\n")
    status = env.build().status()
    assert status.state == "error" and status.error == au.SCHEDULER_FAILED and status.registered is None


def test_a_listing_failure_is_an_error(env):
    env.scheduler.fail["/List"] = au.RunResult(1, b"", b"ERROR: The Task Scheduler service is not available.\r\n")
    status = env.build().status()
    assert status.state == "error" and status.error == au.SCHEDULER_FAILED


def test_access_denied_is_found_by_its_hresult_on_any_locale(env):
    env.scheduler.fail["/List"] = au.RunResult(1, b"FEHLER: Zugriff verweigert (0x80070005)\r\n", b"")
    assert env.build().status().error == au.ACCESS_DENIED


@pytest.mark.parametrize("raised,label", [
    (au.RunnerError(au.TIMED_OUT), au.TIMED_OUT),
    (au.RunnerError(au.NO_SCHTASKS), au.NO_SCHTASKS),
    (OSError("synthetic"), au.SCHEDULER_FAILED),
    (au.RealSystemRefused(au.REFUSED_IN_TESTS), au.REFUSED_IN_TESTS),
])
def test_runner_exceptions_become_fixed_labels(env, raised, label):
    env.scheduler.fail["/List"] = raised
    status = env.build().status()
    assert status.state == "error" and status.error == label
    assert not env.build().enable().ok and not env.build().disable().ok and not env.build().repair().ok
    assert not env.build().start().ok


def test_an_unreadable_task_definition_is_an_error(env):
    env.build().enable()
    env.scheduler.tasks[au.task_name(env.root)] = "<Task><broken"
    status = env.build().status()
    assert status.state == "error" and status.error == au.UNREADABLE


def test_a_create_that_succeeds_but_does_not_match_is_reported(env):
    real = env.scheduler.__call__

    def tamper(args, timeout):
        result = real(args, timeout)
        if args[0] == "/Create":
            name = args[args.index("/TN") + 1]
            env.scheduler.tasks[name] = env.scheduler.tasks[name].replace("--background", "--other")
        return result

    outcome = env.build(runner=tamper).enable()
    assert not outcome.ok and outcome.error == "registered task does not match"
    assert outcome.note == "rolled back" and not outcome.changed and env.scheduler.tasks == {}  # no live task left
    assert "/Delete" in verbs(env.scheduler)


def test_a_mismatch_whose_rollback_fails_says_the_task_is_there(env):
    real = env.scheduler.__call__

    def tamper(args, timeout):
        result = real(args, timeout)
        if args[0] == "/Create":
            name = args[args.index("/TN") + 1]
            env.scheduler.tasks[name] = env.scheduler.tasks[name].replace("--background", "--other")
        return result

    env.scheduler.fail["/Delete"] = au.MemoryScheduler.DENIED
    outcome = env.build(runner=tamper).enable()
    assert not outcome.ok and outcome.error == "registered task does not match" and outcome.changed
    assert outcome.note != "rolled back" and env.scheduler.tasks  # reported honestly: it is still registered


def test_a_re_registered_stale_task_that_still_differs_is_on_unverified(env):
    register_with(env, arguments=("-m", "core.agents.collector"))  # stale: old arguments
    real = env.scheduler.__call__

    def tamper(args, timeout):
        result = real(args, timeout)
        if args[0] == "/Create":
            name = args[args.index("/TN") + 1]
            env.scheduler.tasks[name] = env.scheduler.tasks[name].replace("--background", "--other")
        return result

    outcome = env.build(runner=tamper).enable()
    assert outcome.ok and outcome.changed and outcome.note == "on, unverified"
    assert env.scheduler.tasks  # not deleted: the old task was already replaced


def test_a_failed_delete_during_repair_is_reported(env):
    add_other(env, env.tmp / "Moved Away", exists=False)
    env.scheduler.fail["/Delete"] = au.MemoryScheduler.DENIED
    outcome = env.build().repair()
    assert not outcome.ok and outcome.error == au.ACCESS_DENIED


@pytest.mark.machine_dependent("a ResourceWarning for an unclosed database turns up under load there (garbage collection timing); passes here")
def test_a_partly_done_repair_does_not_claim_nothing_changed(env):
    add_other(env, env.tmp / "Gone One", exists=False)
    add_other(env, env.tmp / "Gone Two", exists=False)
    real = env.scheduler.__call__
    deletes = []

    def second_delete_fails(args, timeout):
        if args[0] == "/Delete":
            deletes.append(args)
            if len(deletes) == 2:
                return au.RunResult(1, b"", b"ERROR: other\r\n")
        return real(args, timeout)


    app, _ = route_app(env, autostart=env.build(runner=second_delete_fails))
    with TestClient(app) as client:
        response = signed(client, "POST", "/api/agents/autostart", {"action": "repair"})
    detail = response.json()["detail"]
    assert response.status_code == 502 and detail["error"] == "autostart failed"
    assert "Nothing was changed" not in response.text and "Part of the change was made" in response.text
    assert detail["changed"] is True  # the UI says what did happen


def test_a_failed_change_that_changed_nothing_has_no_changed_flag(env):
    env.scheduler.fail["/Create"] = au.MemoryScheduler.DENIED
    app, _ = route_app(env)
    with TestClient(app) as client:
        response = signed(client, "POST", "/api/agents/autostart", {"action": "enable"})
    assert response.status_code == 502 and "changed" not in response.json()["detail"]


def test_a_failed_listing_during_repair_is_reported(env):
    calls = {"n": 0}
    real = env.scheduler.__call__

    def second_listing_fails(args, timeout):
        if args[:2] == ["/Query", "/FO"]:
            calls["n"] += 1
            if calls["n"] == 2:
                return au.MemoryScheduler.DENIED
        return real(args, timeout)

    outcome = env.build(runner=second_listing_fails).repair()
    assert not outcome.ok and outcome.error == au.ACCESS_DENIED


# --- disable stops the collector by its own stop path --------------------------------------------------------------------
def test_disable_stops_a_running_collector_through_its_shutdown(env):
    env.build().enable()
    env.health.states = ["ok", "ok", "ok", "down"]
    outcome = env.build().disable()
    assert outcome.ok and outcome.note == "stopped" and env.health.shutdowns == 1
    assert "stop the running collector (its signed /shutdown)" in outcome.plan


def test_disable_stops_the_collector_before_it_deletes_the_task(env):
    """The collector ends on its own stop path first; the task is deleted after, never under a running instance."""
    env.build().enable()
    env.health.states = ["ok", "ok", "down"]
    order = []
    real_run, real_shutdown = env.scheduler.__call__, env.health.shutdown

    def runner(args, timeout):
        if args[0] == "/Delete":
            order.append("delete")
        return real_run(args, timeout)

    def shutdown():
        order.append("shutdown")
        return real_shutdown()

    outcome = env.build(runner=runner, shutdown=shutdown).disable()
    assert outcome.ok and order == ["shutdown", "delete", "delete"]  # (C2b: the logon task, then the restart task)
    assert outcome.plan == ["stop the running collector (its signed /shutdown)",
                            f"delete task {au.task_name(env.root)}", f"delete task {au.restart_task_name(env.root)}"]


def test_a_failed_delete_after_the_stop_reports_the_stop_as_a_change(env):
    env.build().enable()
    env.health.states = ["ok", "ok", "down"]
    env.scheduler.fail["/Delete"] = au.MemoryScheduler.DENIED
    outcome = env.build().disable()
    assert not outcome.ok and outcome.error == au.ACCESS_DENIED and outcome.changed


# --- R1: Windows may keep the trigger's user as a name -------------------------------------------------------------------------
def test_a_trigger_user_read_back_as_the_account_name_is_current(env):
    env.scheduler.trigger_user = "HOST\\MaxUser"  # stored by name; the case differs too
    outcome = env.build().enable()
    assert outcome.ok and outcome.note == "on" and outcome.status.state == "on"
    assert "<UserId>HOST\\MaxUser</UserId>" in env.scheduler.tasks[au.task_name(env.root)]
    assert env.build().enable().note == "already on"  # idempotent: no re-register loop
    assert env.build().repair().note == "nothing to repair"


@pytest.mark.parametrize("stored", ["HOST\\someone-else", "maxuser2", "S-1-5-21-1-2-3-1002"])
def test_a_trigger_for_another_account_is_still_other_user(env, stored):
    env.scheduler.trigger_user = stored
    outcome = env.build().enable()
    assert not outcome.ok and outcome.error == "registered task does not match"
    assert outcome.note == "rolled back" and env.scheduler.tasks == {}
    found = au.parse_task_xml(au.task_xml(env.build().expected()))
    other = au.TaskCommand(**{**found.__dict__, "logon_user": stored})
    assert "other user" in au.problems_of(other, env.build().expected(), ("HOST\\maxuser", "maxuser"), env.build().sid_of)


@pytest.mark.parametrize("stored", ["MicrosoftAccount\\max@example.com", "max@example.com", "AzureAD\\MaxUser"])
def test_a_trigger_user_read_back_as_another_name_of_the_same_sid_is_current(env, stored):
    env.scheduler.trigger_user = stored  # Microsoft account, UPN, Entra ID: resolved to the SID
    outcome = env.build().enable()
    assert outcome.ok and outcome.note == "on" and outcome.status.state == "on"


def test_same_user_by_sid_needs_a_resolving_name(env):
    assert not au.same_user("HOST\\x", SID, (), None)
    assert not au.same_user("S-1-5-21-9", SID, (), lambda name: SID)  # a SID is compared as a SID, never looked up
    assert not au.same_user("HOST\\x", SID, (), lambda name: (_ for _ in ()).throw(OSError("synthetic")))
    assert not au.same_user("HOST\\x", SID, (), lambda name: None)
    assert au.same_user("HOST\\x", SID, (), lambda name: SID.lower())


def test_account_sid_resolves_the_current_user_read_only():
    from core.agents import winsec
    sid = winsec.current_user_sid()
    names = au.account_names(sid)
    assert au.account_sid(names[0]) == sid
    assert au.account_sid("HOST-THAT-DOES-NOT-EXIST\\nobody-at-all") is None


def test_an_unresolvable_account_accepts_only_the_sid(env):
    env.scheduler.trigger_user = "HOST\\maxuser"
    def boom(_sid):
        raise OSError("synthetic")
    outcome = env.build(user_names=boom, sid_of=boom).enable()
    assert outcome.error == "registered task does not match" and outcome.note == "rolled back"
    env.scheduler.trigger_user = None
    assert env.build(user_names=boom).enable().status.state == "on"


def test_same_user_compares_the_sid_and_the_names_without_case():
    assert au.same_user("s-1-5-21-1", "S-1-5-21-1")
    assert au.same_user("host\\alice", "S-1-5-21-1", ("HOST\\Alice", "Alice"))
    assert not au.same_user("HOST\\other", "S-1-5-21-1", ("HOST\\Alice", "", "Alice"))
    assert not au.same_user("", "S-1-5-21-1", ("",))  # an empty alias never matches an empty user


def test_account_names_resolves_the_current_user_read_only():
    from core.agents import winsec
    names = au.account_names(winsec.current_user_sid())
    assert names and "\\" in names[0] and names[0].endswith("\\" + names[1])
    assert au.account_names("S-1-5-21-1-2-3-999999") == ()  # no such account
    assert au.account_names("not a sid") == ()


def test_disable_reports_a_collector_that_does_not_go_away(env):
    env.build().enable()
    env.health.states = ["ok"]
    outcome = env.build().disable()
    assert outcome.ok and outcome.note == "stop not confirmed" and env.clock.now >= au.STOP_WAIT_S
    assert env.scheduler.tasks == {}  # the task is gone either way


@pytest.mark.parametrize("shutdown_state", ["unverified", "down", "raise"])
def test_disable_reports_a_refused_or_failed_shutdown(env, shutdown_state):
    env.build().enable()
    env.health.states = ["ok"]
    env.health.shutdown_state = shutdown_state
    outcome = env.build().disable()
    assert outcome.ok and outcome.note == "stop not confirmed" and env.health.shutdowns == 1
    assert env.clock.now == 0  # a refused stop is reported at once: no waiting for a collector that was not told to stop


def test_disable_leaves_an_unverified_listener_alone(env):
    env.build().enable()
    env.health.states = ["unverified"]
    outcome = env.build().disable()
    assert outcome.note == "unverified collector left running" and env.health.shutdowns == 0
    env.build().enable()
    assert env.build(shutdown=None).disable().note in ("unverified collector left running",)


def test_disable_with_autostart_already_off_leaves_a_hand_started_collector_alone(env):
    env.health.states = ["ok"]
    outcome = env.build().disable()
    assert outcome.ok and outcome.note == "already off" and not outcome.changed and env.health.shutdowns == 0
    assert env.build().disable(dry_run=True).plan == []


def test_disable_without_stop_keeps_the_collector_running(env):
    env.build().enable()
    env.health.states = ["ok"]
    outcome = env.build().disable(stop=False)
    assert outcome.ok and outcome.note == "off" and env.health.shutdowns == 0 and "stop" not in " ".join(outcome.plan)


def test_disable_never_ends_the_task_or_kills_by_image_name(env):
    env.build().enable()
    env.health.states = ["ok", "down"]
    env.build().disable()
    flat = [arg.casefold() for call in env.scheduler.calls for arg in call]
    assert "/end" not in flat and "taskkill" not in flat


def test_the_collector_shutdown_helper_signs_through_the_collector_client(monkeypatch):
    client = api.CollectorClient(KEY, 1)
    seen = []
    monkeypatch.setattr(client, "_call", lambda *a: seen.append(a) or "answer")
    assert au.shutdown_collector(client) == "answer"
    assert seen == [("POST", "/shutdown", {}, client.timeout_s)]

    class WithShutdown:
        def shutdown(self):
            return "own"

    assert au.shutdown_collector(WithShutdown()) == "own"


# --- start now ---------------------------------------------------------------------------------------------------------------
def test_start_runs_the_registered_task_and_waits_for_the_collector(env):
    env.build().enable()
    env.health.states = ["down", "down", "down", "ok"]
    outcome = env.build().start()
    assert outcome.ok and outcome.note == "started" and ["/Run", "/TN", au.task_name(env.root)] in env.scheduler.calls


def test_start_says_requested_when_the_collector_never_answers(env):
    env.build().enable()
    outcome = env.build().start()
    assert outcome.ok and outcome.note == "start requested" and env.clock.now >= au.START_WAIT_S
    assert env.build().start(wait=False).note == "started"


def test_start_needs_a_current_task_and_skips_a_running_collector(env):
    assert env.build().start().error == "autostart off"
    register_with(env, arguments=("-m", "core.agents.collector"))
    assert env.build().start().error == "autostart stale"
    env.build().enable()
    env.health.states = ["ok"]
    outcome = env.build().start()
    assert outcome.ok and outcome.note == "already running" and "/Run" not in verbs(env.scheduler)


def test_a_failed_run_is_reported(env):
    env.build().enable()
    env.scheduler.fail["/Run"] = au.RunResult(1, b"", b"ERROR: weird\r\n")
    assert env.build().start().error == au.SCHEDULER_FAILED
    env.scheduler.fail["/Run"] = au.RunnerError(au.TIMED_OUT)
    assert env.build().start().error == au.TIMED_OUT


# --- 5.2 SF3: start now waits for the task's old instance; the 1-minute watchdog ---------------------------------------------
class IgnoreNewTask:
    """schtasks under IgnoreNew, around a MemoryScheduler: the logon task's old instance (a collector that is exiting)
    reads Running for `exits_after` status polls, then Ready. A /Run while it still runs is accepted (exit 0, as schtasks
    says "Attempted to run") and ignored; a /Run after it starts a collector, which then answers its health. `order`
    keeps what happened: each status poll's answer and each /Run."""

    def __init__(self, scheduler, name, exits_after, clock=None):
        self.scheduler, self.name, self.left, self.clock = scheduler, name, exits_after, clock
        self.started = False
        self.order: list[str] = []
        self.run_at: list[float] = []
        self.switch = None  # set by a test: each status poll records whether the switch's lock was held
        self.locked: list[bool] = []
        if exits_after:
            scheduler.running.add(name)

    def __call__(self, args, timeout):
        if args[0] == "/Query" and "/TN" in args and "/FO" in args:
            self.order.append("running" if self.name in self.scheduler.running else "ready")
            if self.switch is not None:
                self.locked.append(self.switch._lock.locked())  # noqa: SLF001
            result = self.scheduler(args, timeout)
            if self.name in self.scheduler.running:
                self.left -= 1
                if self.left <= 0:
                    self.scheduler.running.discard(self.name)
            return result
        if args[0] == "/Run":
            ignored = self.name in self.scheduler.running
            self.started = self.started or not ignored
            self.order.append("run ignored" if ignored else "run")
            self.run_at.append(self.clock.now if self.clock else 0.0)
        return self.scheduler(args, timeout)

    def health(self):
        return api.CollectorAnswer("ok", {"ok": True, "pid": 4242}, 200) if self.started else api.CollectorAnswer("down")


def ignore_new(env, exits_after):
    env.build().enable()
    env.scheduler.calls.clear()
    return IgnoreNewTask(env.scheduler, au.task_name(env.root), exits_after, env.clock)


def test_start_now_waits_for_the_old_instance_to_leave_running_before_its_run(env):
    """The friction: the collector's watchdog exit left its task instance Running a moment, and a /Run then was ignored
    (IgnoreNew), so "start" read "start requested" and nothing came back. Now the /Run goes once the instance is gone."""
    fake = ignore_new(env, exits_after=3)
    switch = fake.switch = env.build(runner=fake, health=fake.health)
    outcome = switch.start()
    assert (outcome.ok, outcome.changed, outcome.note) == (True, True, "started")
    assert fake.order == ["running", "running", "running", "ready", "run"]
    assert fake.run_at == [3 * au.TASK_POLL_S]
    # SF3 review: the wait holds no lock, so a status read (its client gives up after 10 s) is never kept waiting
    assert fake.locked == [True] + [False] * 3 and not switch._lock.locked()  # noqa: SLF001 (the first look is quick)


def test_a_collector_that_answers_during_the_wait_is_already_running_and_gets_no_run(env):
    fake = ignore_new(env, exits_after=10**6)
    answered = lambda: api.CollectorAnswer(*(("ok", {"ok": True, "pid": 77}, 200) if len(fake.order) >= 2 else ("down",)))  # noqa: E731
    outcome = env.build(runner=fake, health=answered).start()
    assert (outcome.ok, outcome.changed, outcome.note) == (True, False, "already running")
    assert fake.order == ["running", "running"] and "/Run" not in verbs(env.scheduler)


def test_past_the_bound_the_run_goes_anyway_and_says_requested(env):
    fake = ignore_new(env, exits_after=10**6)
    outcome = env.build(runner=fake, health=fake.health).start()
    assert (outcome.ok, outcome.note) == (True, "start requested")
    polls = int(au.TASK_IDLE_WAIT_S / au.TASK_POLL_S) + 1
    assert fake.order[:polls + 1] == ["running"] * polls + ["run ignored"]
    assert set(fake.order[polls + 1:]) == {"running"}  # it never left Running: no second /Run
    assert au.TASK_IDLE_WAIT_S <= fake.run_at[0] < au.TASK_IDLE_WAIT_S + au.TASK_POLL_S
    assert env.clock.now >= au.TASK_IDLE_WAIT_S + au.START_WAIT_S


def test_an_instance_that_leaves_running_after_the_bound_gets_one_more_run(env):
    """SF3 review: the /Run at the bound was ignored; once the old instance is gone during the answer wait, one more
    /Run goes (as the restart helper resends), so the start still lands."""
    polls = int(au.TASK_IDLE_WAIT_S / au.TASK_POLL_S) + 1
    fake = ignore_new(env, exits_after=polls + 1)
    outcome = env.build(runner=fake, health=fake.health).start()
    assert (outcome.ok, outcome.note) == (True, "started")
    assert fake.order == ["running"] * polls + ["run ignored", "running", "ready", "run"]


def test_a_switch_turned_off_during_the_wait_is_never_run(env):
    fake = ignore_new(env, exits_after=3)
    switch = env.build(runner=fake, health=fake.health)
    inner = fake.__call__

    def runner(args, timeout):
        if fake.order == ["running", "running"] and args[0] == "/Query" and "/FO" in args and "/TN" in args:
            del env.scheduler.tasks[au.task_name(env.root)]  # the user turned autostart off meanwhile
        return inner(args, timeout)

    switch.runner = runner
    assert switch.start().error == "autostart off"
    assert "run" not in fake.order and "/Run" not in verbs(env.scheduler)


# --- 5.2 FX2 (D9 E-L1, E-L3): start now within the app's wait; the resend re-checks the switch --------------------------
APP_WAIT_S = 45.0  # frontend/src/api/agents.ts WIPE_TIMEOUT_MS, the start route's timeout in the app


def hung_health(env, *, answers_after=None):
    """A wedged collector (its task instance Running, health connects but never answers): every check costs the client's
    whole timeout on the fake clock and says down. `answers_after`: the clock time from which it answers (a slow one)."""
    calls = []

    def health():
        calls.append(env.clock.now)
        if answers_after is not None and env.clock.now >= answers_after:
            return api.CollectorAnswer("ok", {"ok": True, "pid": 4242}, 200)
        env.clock.now += api.COLLECTOR_TIMEOUT_S
        return api.CollectorAnswer("down")

    return health, calls


@pytest.mark.parametrize("instance_running", [True, False])
def test_start_now_answers_inside_the_app_s_wait_with_a_hung_collector(env, instance_running):
    """E-L1: the review's shape: first status, the idle wait, the re-check, the answer wait and the final status each
    cost a 5 s check; that added up to about 50 s, past the app's 45 s. Now the whole start answers within the budget,
    and no health check starts that could not finish inside it."""
    fake = ignore_new(env, exits_after=10**6 if instance_running else 0)
    health, calls = hung_health(env)
    outcome = env.build(runner=fake, health=health).start()
    assert (outcome.ok, outcome.note) == (True, "start requested")
    assert env.clock.now <= au.START_BUDGET_S < APP_WAIT_S
    assert all(at + api.COLLECTOR_TIMEOUT_S <= au.START_BUDGET_S for at in calls)
    # the answer wait leaves the final status its room: it still asks the collector (down), never "unverified"
    assert outcome.status is not None and outcome.status.collector == "not_running"
    assert ("run ignored" if instance_running else "run") in fake.order  # (the /Run still went)


def test_a_slow_first_look_still_leaves_the_re_check_its_health_check(env):
    """E-L1: when the first look is slow (a slow Task Scheduler listing as well as a hung collector), the idle wait stops
    early enough that the re-check under the lock just before the /Run still asks the collector."""
    fake = ignore_new(env, exits_after=10**6)
    seen = []  # ("health", lock held) and ("run", None), in order
    switch = env.build(runner=None)

    def health():
        seen.append(("health", switch._lock.locked()))  # noqa: SLF001
        env.clock.now += api.COLLECTOR_TIMEOUT_S
        return api.CollectorAnswer("down")

    def runner(args, timeout):
        if args[:2] == ["/Query", "/FO"]:
            env.clock.now += 7.0  # the slow listing
        if args[0] == "/Run":
            seen.append(("run", None))
        return fake(args, timeout)

    switch.runner, switch.health = runner, health
    outcome = switch.start()
    assert (outcome.ok, outcome.note) == (True, "start requested")  # (the slow listings come on top of the budget)
    before_run = seen[:seen.index(("run", None))]
    assert before_run[0] == ("health", True) and before_run[-1] == ("health", True)  # (the first look, the re-check)
    assert ("health", False) in before_run  # (the idle wait asked too, outside the lock)


def test_the_budget_never_shortens_a_normal_start(env):
    """A healthy collector that takes a while to come up: the waits are the same as before the budget."""
    polls = int(au.TASK_IDLE_WAIT_S / au.TASK_POLL_S) + 1
    fake = ignore_new(env, exits_after=polls + 1)
    outcome = env.build(runner=fake, health=fake.health).start()
    assert (outcome.ok, outcome.note) == (True, "started")  # (as test_an_instance_that_leaves_running_after_the_bound)
    assert au.TASK_IDLE_WAIT_S + au.START_WAIT_S + 2 * au.HEALTH_BOUND_S <= au.START_BUDGET_S


def test_the_health_bound_is_the_health_client_s_timeout():
    assert au.HEALTH_BOUND_S == api.COLLECTOR_TIMEOUT_S


def test_the_resend_re_checks_the_switch_under_the_lock_first(env):
    """E-L3: the user turns autostart off (Hello) during the answer wait. The task is deleted today, but a disable that
    only disabled it would let the second /Run start a collector the user just turned off: the resend checks first."""
    polls = int(au.TASK_IDLE_WAIT_S / au.TASK_POLL_S) + 1
    fake = ignore_new(env, exits_after=polls + 1)
    switch = env.build(runner=fake, health=fake.health)
    inner = fake.__call__
    name = au.task_name(env.root)

    def runner(args, timeout):
        if "run ignored" in fake.order and args[:2] == ["/Query", "/TN"] and "/XML" in args:
            env.scheduler.tasks[name] = env.scheduler.tasks[name].replace(  # turned off: disabled, not deleted
                "<Enabled>true</Enabled>\n", "<Enabled>false</Enabled>\n").replace(
                "<Enabled>true</Enabled>", "<Enabled>false</Enabled>")
        return inner(args, timeout)

    switch.runner = runner
    outcome = switch.start()
    assert (outcome.ok, outcome.error) == (False, "autostart stale")
    assert fake.order.count("run") == 0 and fake.order.count("run ignored") == 1  # no second /Run


def test_a_scheduler_error_in_the_resend_re_check_skips_the_resend_and_keeps_waiting(env):
    """FX2 self-review: the first /Run went, so a Task Scheduler hiccup during the re-check is not a failed start: the
    resend is skipped (as a failed resend always was) and the answer wait goes on."""
    polls = int(au.TASK_IDLE_WAIT_S / au.TASK_POLL_S) + 1
    fake = ignore_new(env, exits_after=polls + 1)
    switch = env.build(runner=fake, health=fake.health)
    inner = fake.__call__

    def runner(args, timeout):
        if "ready" in fake.order and args[:2] == ["/Query", "/FO"]:
            return au.RunResult(1, b"", b"ERROR: weird\r\n")  # the listing fails from the re-check on
        return inner(args, timeout)

    switch.runner = runner
    outcome = switch.start()
    assert (outcome.ok, outcome.note) == (True, "start requested")
    assert "run" not in fake.order and fake.order.count("run ignored") == 1


def test_the_resend_still_goes_when_the_switch_is_unchanged_and_stops_when_a_collector_answers(env):
    polls = int(au.TASK_IDLE_WAIT_S / au.TASK_POLL_S) + 1
    fake = ignore_new(env, exits_after=polls + 1)
    assert env.build(runner=fake, health=fake.health).start().note == "started"
    assert fake.order[-1] == "run"  # (re-checked, then sent)
    fake = ignore_new(env, exits_after=polls + 1)
    answered = lambda: api.CollectorAnswer(*(("ok", {"ok": True, "pid": 7}, 200) if "ready" in fake.order else ("down",)))  # noqa: E731
    outcome = env.build(runner=fake, health=answered).start()
    assert (outcome.ok, outcome.note) == (True, "started") and fake.order.count("run") == 0  # already running: no resend


class LockHolder:
    """Another request holding the switch's lock (a status read stuck on a hung collector, or a slow disable), on its own
    thread, until `release_after` real seconds pass (None: until the test lets go)."""

    def __init__(self, lock, release_after=None):
        self.lock, self.taken, self.go = lock, threading.Event(), threading.Event()
        self.thread = threading.Thread(target=self._hold, args=(release_after,), daemon=True)

    def _hold(self, release_after):
        with self.lock:
            self.taken.set()
            self.go.wait(release_after)

    def start(self):
        self.thread.start()
        assert self.taken.wait(5)
        return self

    def stop(self):
        self.go.set()
        self.thread.join(5)


def test_start_now_s_final_status_never_waits_on_a_busy_lock_past_its_grace(env):
    """FX2 review L3: the answer wait ends at the budget, then the final status needs the lock. Another request holding
    it (a status read with the same hung collector) used to keep start waiting past the app's 45 s; now the wait ends
    LOCK_GRACE_S past the budget and the answer is the first look, with the collector "unverified"."""
    fake = ignore_new(env, exits_after=0)
    switch = env.build(runner=fake)
    t0 = env.clock.now
    holder = None

    def health():
        nonlocal holder
        if "run" in fake.order and holder is None:  # during the answer wait: someone else takes the lock, and keeps it
            holder = LockHolder(switch._lock).start()  # noqa: SLF001
            env.clock.now = t0 + au.START_BUDGET_S + au.LOCK_GRACE_S - 0.2  # (0.2 s of real wait left for the lock)
        return api.CollectorAnswer("down")

    switch.health = health
    began = time.monotonic()
    try:
        outcome = switch.start()
    finally:
        holder.stop()
    waited = time.monotonic() - began
    assert (outcome.ok, outcome.note) == (True, "start requested") and "run" in fake.order
    assert outcome.status is not None
    assert (outcome.status.collector, outcome.status.pid, outcome.status.registered) == ("unverified", None, True)
    assert 0.15 <= waited < 3.0  # (it waited out the grace in real time, then answered)
    assert au.START_BUDGET_S + au.LOCK_GRACE_S + au.HEALTH_BOUND_S < APP_WAIT_S
    assert not switch._lock.locked()  # noqa: SLF001 (start took nothing it did not give back)


def test_start_now_answers_timeout_when_the_lock_stays_busy_before_the_run(env, monkeypatch):
    """FX2 review L3: the first look waits for the lock only while a check could still fit: then "timeout", no /Run."""
    monkeypatch.setattr(au, "START_BUDGET_S", au.HEALTH_BOUND_S + 0.2)  # (0.2 s of real wait for the lock)
    fake = ignore_new(env, exits_after=0)
    switch = env.build(runner=fake, health=fake.health)
    holder = LockHolder(switch._lock).start()  # noqa: SLF001
    began = time.monotonic()
    try:
        outcome = switch.start()
    finally:
        holder.stop()
    assert (outcome.ok, outcome.error) == (False, au.TIMED_OUT)
    assert 0.15 <= time.monotonic() - began < 3.0
    assert "run" not in fake.order and "/Run" not in verbs(env.scheduler)


def test_a_lock_freed_in_time_is_waited_for_not_refused(env):
    """The bound is a bound, not a refusal: a status read that finishes soon lets start go on as before."""
    polls = int(au.TASK_IDLE_WAIT_S / au.TASK_POLL_S) + 1
    fake = ignore_new(env, exits_after=polls + 1)
    switch = env.build(runner=fake, health=fake.health)
    holder = LockHolder(switch._lock, release_after=0.1).start()  # noqa: SLF001
    try:
        outcome = switch.start()
    finally:
        holder.stop()
    assert (outcome.ok, outcome.note) == (True, "started") and fake.order[-1] == "run"


def test_the_served_status_names_the_old_watchdog_by_its_own_label(env):
    """5.2 FX2 (the SF3 follow-up): the app's status schema knows "watchdog interval old" now, so it is served as it is
    (it was served as "settings changed" until the app learned it), once, beside no other problem."""
    env.build().enable()
    name = au.task_name(env.root)
    env.scheduler.tasks[name] = env.scheduler.tasks[name].replace(WATCHDOG_XML, "<Repetition><Interval>PT10M</Interval>")
    served = env.build().status().as_json()
    assert (served["state"], served["problems"]) == ("stale", [au.WATCHDOG_OLD])
    assert not hasattr(au, "SERVED_AS")


def test_every_served_problem_label_is_in_the_app_s_list():
    path = Path(__file__).resolve().parent.parent / "frontend" / "src" / "api" / "agents.ts"
    if not path.is_file():  # the mutation tool's copy holds the Python side only
        pytest.skip("no front end in this copy")
    text = path.read_text(encoding="utf-8")
    block = text[text.index("export const AUTOSTART_PROBLEMS = ["):]
    app = set(re.findall(r'"([a-z ]+)"', block[:block.index("] as const")]))
    assert set(au.PROBLEMS) | {au.NOT_OURS} == app  # (FX2: the same list both sides, the old watchdog too)


@pytest.mark.parametrize("answer", [au.RunResult(1, b"", b"ERROR: weird\r\n"), au.RunnerError(au.TIMED_OUT),
                                    "localized", "Ready"])
def test_a_task_status_that_is_unreadable_or_not_running_never_holds_the_start(env, answer):
    fake = ignore_new(env, exits_after=0)
    name = au.task_name(env.root)

    def runner(args, timeout):
        if args[0] == "/Query" and "/FO" in args and "/TN" in args:
            fake.order.append("query")
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, au.RunResult):
                return answer
            return au.RunResult(0, f'"\\{name}","N/A","{"Wird ausgefuehrt" if answer == "localized" else answer}"\r\n'.encode())
        return fake(args, timeout)

    outcome = env.build(runner=runner, health=fake.health).start()
    assert (outcome.ok, outcome.note) == (True, "started")
    assert fake.order == ["query", "run"] and fake.run_at == [0.0]


def test_start_now_reads_only_its_own_task_s_status(env):
    fake = ignore_new(env, exits_after=0)
    other = au.TASK_PREFIX + "0" * 12
    env.scheduler.tasks[other] = env.scheduler.tasks[au.task_name(env.root)]
    env.scheduler.running.add(other)  # another checkout's collector runs: not this task's instance
    outcome = env.build(runner=fake, health=fake.health).start()
    assert outcome.note == "started" and fake.order == ["ready", "run"]
    assert [c for c in env.scheduler.calls if "/FO" in c and "/TN" in c] == [
        ["/Query", "/TN", au.task_name(env.root), "/FO", "CSV", "/NH"]]


@pytest.mark.parametrize("action", ["enable", "repair"])
def test_an_old_ten_minute_watchdog_still_starts_but_setup_and_repair_bring_the_one_minute_one(env, action):
    """A task registered before SF3 (10-minute watchdog) still runs this checkout's collector: start now and the in-app
    restart (logon_current) keep working, but it reads stale until the user re-runs the setup (or repair)."""
    env.build().enable()
    name = au.task_name(env.root)
    env.scheduler.tasks[name] = env.scheduler.tasks[name].replace(WATCHDOG_XML, "<Repetition><Interval>PT10M</Interval>")
    status = env.build().status()
    assert (status.state, status.problems, status.logon_current, status.current) == (
        "stale", (au.WATCHDOG_OLD,), True, False)
    assert env.build().start().ok and ["/Run", "/TN", name] in env.scheduler.calls
    outcome = getattr(env.build(), action)()
    assert (outcome.ok, outcome.changed, outcome.note) == (True, True, "repaired")
    assert registered_xml(env).find("t:Triggers/t:LogonTrigger/t:Repetition/t:Interval", NS).text == "PT1M"
    assert env.build().status().state == "on"


@pytest.mark.parametrize("interval", ["PT5M", "PT1H", "PT10S"])
def test_any_other_watchdog_interval_is_settings_changed_and_never_starts(env, interval):
    env.build().enable()
    name = au.task_name(env.root)
    env.scheduler.tasks[name] = env.scheduler.tasks[name].replace(WATCHDOG_XML, f"<Repetition><Interval>{interval}</Interval>")
    status = env.build().status()
    assert "settings changed" in status.problems and au.WATCHDOG_OLD not in status.problems
    assert status.logon_current is False and env.build().start().error == "autostart stale"


def test_an_old_watchdog_on_a_task_with_another_problem_is_never_runnable(env):
    register_with(env, arguments=("-m", "core.agents.collector"))
    name = au.task_name(env.root)
    env.scheduler.tasks[name] = env.scheduler.tasks[name].replace(WATCHDOG_XML, "<Repetition><Interval>PT10M</Interval>")
    status = env.build().status()
    assert set(status.problems) == {"arguments changed", au.WATCHDOG_OLD} and status.logon_current is False
    assert env.build().start().error == "autostart stale"


# --- the real runner is unreachable from tests --------------------------------------------------------------------------------
def test_the_default_runner_refuses_under_pytest_without_running_anything(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))
    with pytest.raises(au.RealSystemRefused):
        au.SchtasksRunner()(["/Query", "/FO", "CSV", "/NH"], 5)
    switch = au.Autostart(make_checkout(tmp_path), user_sid=SID)  # no runner given: the real one
    assert isinstance(switch.runner, au.SchtasksRunner) and not switch.runner.allow_in_tests
    for outcome in (switch.enable(), switch.disable(), switch.repair(), switch.start()):
        assert not outcome.ok and outcome.error == au.REFUSED_IN_TESTS
    assert switch.status().error == au.REFUSED_IN_TESTS
    assert ran == []


def test_the_guard_also_holds_in_a_child_that_only_inherits_the_test_environment(monkeypatch):
    monkeypatch.setitem(sys.modules, "pytest", None)
    monkeypatch.delitem(sys.modules, "pytest")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "x")
    assert au._under_test()


def test_with_the_explicit_opt_in_the_runner_calls_system32_schtasks_with_a_list(monkeypatch):
    seen = {}

    def fake_run(args, **kw):
        seen["args"], seen["kw"] = args, kw
        return subprocess.CompletedProcess(args, 0, b"out", b"err")

    monkeypatch.setattr(subprocess, "run", fake_run)  # still nothing real: subprocess.run is a fake here
    result = au.SchtasksRunner(allow_in_tests=True)(["/Query", "/TN", "x", "/XML"], 7)
    exe = Path(seen["args"][0])
    assert exe.name.casefold() == "schtasks.exe" and exe.parent == au.system32() and exe.is_absolute()
    assert seen["args"][1:] == ["/Query", "/TN", "x", "/XML"]
    assert seen["kw"]["timeout"] == 7 and seen["kw"].get("shell") in (None, False)
    assert seen["kw"]["creationflags"] & subprocess.CREATE_NO_WINDOW
    assert seen["kw"]["stdin"] is subprocess.DEVNULL
    assert result == au.RunResult(0, b"out", b"err")


@pytest.mark.parametrize("raised,label", [(subprocess.TimeoutExpired("x", 1), au.TIMED_OUT),
                                          (FileNotFoundError(), au.NO_SCHTASKS)])
def test_the_opted_in_runner_maps_its_failures(monkeypatch, raised, label):
    def fake_run(args, **kw):
        raise raised

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(au.RunnerError) as info:
        au.SchtasksRunner(allow_in_tests=True)(["/Query"], 1)
    assert info.value.label == label


def test_nothing_in_the_mechanism_uses_a_shell_string_or_kills_by_name():
    source = Path(au.__file__).read_text(encoding="utf-8")
    assert "shell=True" not in source and "os.system" not in source and "taskkill" not in source.casefold()
    assert '"/End"' not in source and "/IM" not in source


# --- the CLI -----------------------------------------------------------------------------------------------------------------
def run_cli(e, *argv, **over):
    out = io.StringIO()
    code = cli.main(list(argv), out=out, make=lambda env_: e.build(**over))
    return code, out.getvalue()


def test_cli_status_exit_codes_follow_the_state(env):
    code, text = run_cli(env, "status")
    assert code == cli.EXIT_OFF and text.startswith("autostart: off (task MissionControl-AgentsCollector-")
    assert "collector: not running" in text
    env.build().enable()
    env.health.states = ["ok"]
    code, text = run_cli(env, "status")
    assert code == cli.EXIT_OK and "autostart: on" in text and "collector: running (pid 4242)" in text
    register_with(env, arguments=("-m", "core.agents.collector"))
    code, text = run_cli(env, "status")
    assert code == cli.EXIT_STALE and "STALE" in text and "arguments changed" in text and "run repair" in text
    env.scheduler.fail["/List"] = au.MemoryScheduler.DENIED
    code, text = run_cli(env, "status")
    assert code == cli.EXIT_FAILED and "access denied" in text


def test_cli_enable_and_disable_with_dry_run(env):
    code, text = run_cli(env, "enable", "--dry-run")
    assert code == 0 and "would: register task" in text and "dry run: nothing was changed" in text
    assert env.scheduler.tasks == {}
    code, text = run_cli(env, "enable")
    assert code == 0 and "enable: on: the collector starts at your next logon" in text and "autostart: on" in text
    code, text = run_cli(env, "enable")
    assert code == 0 and "already on; nothing changed" in text
    code, text = run_cli(env, "disable", "--dry-run")
    assert code == 0 and "would: delete task" in text and env.scheduler.tasks
    env.health.states = ["ok"]
    code, text = run_cli(env, "disable", "--keep-running")
    assert code == 0 and "disable: off: the task is removed" in text and env.health.shutdowns == 0
    code, text = run_cli(env, "disable")
    assert code == 0 and "already off" in text and "left running" in text and env.health.shutdowns == 0
    run_cli(env, "enable")
    code, text = run_cli(env, "disable")
    assert code == cli.EXIT_NOT_STOPPED and "did not confirm" in text


def test_cli_an_unverified_stop_exits_5(env):
    env.build().enable()
    env.health.states = ["unverified"]
    code, text = run_cli(env, "disable")
    assert code == cli.EXIT_NOT_STOPPED and "could not be verified" in text


def test_cli_failures_have_exit_codes_and_one_clear_line(env):
    env.scheduler.fail["/Create"] = au.MemoryScheduler.DENIED
    code, text = run_cli(env, "enable")
    assert code == cli.EXIT_FAILED and text.strip() == ("enable: failed: Windows refused the change (access denied); "
                                                       "nothing was changed")
    code, text = run_cli(env, "start")
    assert code == cli.EXIT_OFF and "run enable first" in text
    register_with(env, arguments=("-m", "core.agents.collector"))
    code, text = run_cli(env, "start")
    assert code == cli.EXIT_STALE and "run repair first" in text
    assert cli.main(["bogus"], out=io.StringIO(), make=lambda env_: env.build()) == cli.EXIT_ARGS
    assert cli.main([], out=io.StringIO(), make=lambda env_: env.build()) == cli.EXIT_ARGS


def test_cli_repair_and_start(env):
    add_other(env, env.tmp / "Moved Away", exists=False)
    code, text = run_cli(env, "status")
    assert "other checkouts' tasks: 1 (1 can no longer run" in text
    code, text = run_cli(env, "repair", "--dry-run")
    assert code == 0 and "would: delete stale task" in text
    code, text = run_cli(env, "repair")
    assert code == 0 and "repair: repaired" in text
    run_cli(env, "enable")
    env.health.states = ["down", "ok"]
    code, text = run_cli(env, "start")
    assert code == 0 and "started; the collector is running" in text


def test_cli_notes_a_worktree(env, tmp_path):
    wt = make_checkout(tmp_path / "repo" / ".claude" / "worktrees", "wt one")
    code, text = run_cli(env, "status", root=wt)
    assert "git worktree" in text


def test_cli_builds_a_signed_client_only_with_a_readable_secret(tmp_path, monkeypatch):
    env_ = {"LOCALAPPDATA": str(tmp_path)}  # no app-secret here
    client = cli.collector_client(env_)
    assert isinstance(client, cli.UnsignedHealth) and client.port == 8766
    monkeypatch.setattr(api, "load_app_key", lambda folder, check=None: KEY)
    signed_client = cli.collector_client({**env_, "MC_COLLECTOR_PORT": "9123"})
    assert isinstance(signed_client, api.CollectorClient) and signed_client.port == 9123
    switch = cli.build(env_, client=cli.UnsignedHealth(1), runner=au.MemoryScheduler(), user_sid=SID)
    assert switch.shutdown is None  # an unverified listener is never told to shut down
    assert cli.build(env_, client=signed_client, runner=au.MemoryScheduler(), user_sid=SID).shutdown is not None
    assert switch.root == cli.ROOT


def test_the_unsigned_probe_says_unverified_or_down():
    import socket
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert cli.UnsignedHealth(server.server_address[1]).health().state == "unverified"
    finally:
        server.shutdown()
        server.server_close()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    assert cli.UnsignedHealth(port).health().state == "down"


# --- the signed switch route in server.py ------------------------------------------------------------------------------------
HELLO = {"id": "6f1f2b0e-3c1d-4b7a-9a52-0c0c6d1e2f30", "nonce": "a" * 32, "signature": "QUFBQQ=="}  # 5.2 AS (shape only)


class RouteCollector:
    def __init__(self, health=None):
        self.health_ = health or Health(["ok"])
        self.hello_checks = []

    def hello_check(self, action, hello):
        """5.2 AS: the collector's gate, as a recording stand-in that accepts HELLO once per call
        (tests/test_hello_gates_as.py drives the real gate)."""
        self.hello_checks.append((action, hello))
        return api.CollectorAnswer("ok", {"ok": True, "action": action}, 200)

    def health(self):
        return self.health_.health()

    def wipe(self, include_salt):  # pragma: no cover - not used here
        raise AssertionError

    def settings(self, change):  # pragma: no cover
        raise AssertionError

    def shutdown(self):
        return self.health_.shutdown()


def route_app(e, *, autostart=..., collector=None):
    config = api.AgentsConfig(KEY, e.tmp / "agents" / "events.sqlite3", collector)
    switch = e.build(health=None, shutdown=None) if autostart is ... else autostart
    return make_app(agents=config, autostart=switch), switch


def signed(client, method, path, body=None, key=KEY, raw=None):
    data = raw if raw is not None else (b"" if body is None else json.dumps(body).encode())
    auth = api.sign_api_request(key, method, path, data)
    headers = {"X-MC-Auth": auth}
    if body is not None or raw is not None:
        headers["Content-Type"] = "application/json"
    response = client.request(method, path, content=data if (body is not None or raw is not None) else None,
                              headers=headers)
    response.verified = api.verify_api_response(key, auth, response.status_code, response.content,
                                                response.headers.get("X-MC-Auth-Response"))
    return response


def test_the_status_route_is_signed_and_reports_the_state(env):
    collector = RouteCollector(Health(["ok"]))
    app, switch = route_app(env, collector=collector)
    with TestClient(app) as client:
        response = signed(client, "GET", "/api/agents/autostart")
        assert response.status_code == 200 and response.verified
        body = response.json()
        assert body == {"ok": True, "state": "off", "registered": False, "current": None, "problems": [],
                        "collector": "running", "others": 0, "others_stale": 0, "in_worktree": False, "error": None,
                        "name": au.task_name(env.root)}
        assert str(env.root) not in response.text and str(env.python) not in response.text  # no path is served


def test_the_change_route_enables_starts_and_disables(env):
    health = Health(["down"])
    app, switch = route_app(env, collector=RouteCollector(health))
    with TestClient(app) as client:
        on = signed(client, "POST", "/api/agents/autostart", {"action": "enable"})
        assert on.status_code == 200 and on.verified
        assert on.json()["note"] == "on" and on.json()["changed"] is True and on.json()["status"]["state"] == "on"
        health.states = ["down", "ok"]
        started = signed(client, "POST", "/api/agents/autostart", {"action": "start"})
        assert started.status_code == 200 and started.json()["note"] == "started"
        health.states = ["ok", "ok", "down"]
        off = signed(client, "POST", "/api/agents/autostart", {"action": "disable", "hello": HELLO})  # (5.2 AS)
        assert off.status_code == 200 and off.json()["note"] == "stopped" and health.shutdowns == 1
        assert off.json()["status"]["state"] == "off"
        repair = signed(client, "POST", "/api/agents/autostart", {"action": "repair"})
        assert repair.status_code == 200 and repair.json()["note"] == "nothing to repair"
    assert env.scheduler.tasks == {}


def test_the_route_uses_the_collector_client_for_health_and_shutdown_when_none_is_given(env):
    health = Health(["ok"])
    app, switch = route_app(env, collector=RouteCollector(health))
    assert switch.health is not None and switch.shutdown is not None
    assert switch.health().state == "ok"
    switch.shutdown()
    assert health.shutdowns == 1
    app2, switch2 = route_app(env, collector=None)
    assert switch2.health() is None and switch2.shutdown() is None


@pytest.mark.parametrize("body", [{}, {"action": "End"}, {"action": "enable", "command": "calc.exe"},
                                  {"action": ["enable"]}, {"action": "status"}, [], "enable"])
def test_the_change_route_refuses_anything_but_one_action_word(env, body):
    app, _ = route_app(env)
    with TestClient(app) as client:
        response = signed(client, "POST", "/api/agents/autostart", body)
    assert response.status_code == 400 and response.verified and response.json()["detail"]["error"] == "invalid body"
    assert env.scheduler.calls == []  # nothing ran


def test_the_routes_refuse_unsigned_wrongly_signed_and_browser_requests(env):
    app, _ = route_app(env)
    with TestClient(app) as client:
        assert client.get("/api/agents/autostart").status_code == 401
        assert client.post("/api/agents/autostart", json={"action": "enable"}).status_code == 401
        wrong = signed(client, "POST", "/api/agents/autostart", {"action": "enable"}, key=bytes(32))
        assert wrong.status_code == 401
        tampered_auth = api.sign_api_request(KEY, "POST", "/api/agents/autostart", b'{"action":"disable"}')
        swapped = client.post("/api/agents/autostart", content=b'{"action":"enable"}',
                              headers={"X-MC-Auth": tampered_auth, "Content-Type": "application/json"})
        assert swapped.status_code == 401  # the body is bound to the signature
        evil = client.post("/api/agents/autostart", content=b'{"action":"enable"}',
                           headers={"Origin": "https://evil.example", "Content-Type": "application/json",
                                    "X-MC-Auth": api.sign_api_request(KEY, "POST", "/api/agents/autostart",
                                                                      b'{"action":"enable"}')})
        assert evil.status_code == 403
        replay_auth = api.sign_api_request(KEY, "POST", "/api/agents/autostart", b'{"action":"enable"}')
        first = client.post("/api/agents/autostart", content=b'{"action":"enable"}',
                            headers={"X-MC-Auth": replay_auth, "Content-Type": "application/json"})
        again = client.post("/api/agents/autostart", content=b'{"action":"enable"}',
                            headers={"X-MC-Auth": replay_auth, "Content-Type": "application/json"})
        assert first.status_code == 200 and again.status_code == 401  # a replay is refused
    assert verbs(env.scheduler).count("/Create") == 2  # one enable: the logon task and the restart task


def test_without_the_app_secret_the_routes_answer_503(env):
    app = make_app(agents=None, autostart=env.build())
    with TestClient(app) as client:
        assert client.get("/api/agents/autostart").status_code == 503
        assert client.post("/api/agents/autostart", json={"action": "enable"}).status_code == 503
    assert env.scheduler.calls == []


def test_without_a_switch_the_signed_routes_say_unavailable(env):
    app, _ = route_app(env, autostart=None)
    with TestClient(app) as client:
        get = signed(client, "GET", "/api/agents/autostart")
        post = signed(client, "POST", "/api/agents/autostart", {"action": "enable"})
    for response in (get, post):
        assert response.status_code == 503 and response.verified
        assert response.json()["detail"]["error"] == "autostart unavailable"


@pytest.mark.parametrize("failure,status,error", [
    (au.MemoryScheduler.DENIED, 502, "autostart denied"),
    (au.RunResult(1, b"", b"ERROR: other\r\n"), 502, "autostart failed"),
    (au.RunnerError(au.TIMED_OUT), 502, "autostart failed"),
    (au.RealSystemRefused(au.REFUSED_IN_TESTS), 503, "autostart unavailable"),
])
def test_the_change_route_maps_failures_to_fixed_errors(env, failure, status, error):
    env.scheduler.fail["/Create"] = failure
    app, _ = route_app(env)
    with TestClient(app) as client:
        response = signed(client, "POST", "/api/agents/autostart", {"action": "enable"})
    assert response.status_code == status and response.verified and response.json()["detail"]["error"] == error
    assert "ERROR" not in response.text  # never the runner's own text


def test_the_change_route_maps_refusals(env):
    app, _ = route_app(env, collector=RouteCollector())
    with TestClient(app) as client:
        off = signed(client, "POST", "/api/agents/autostart", {"action": "start"})
        assert off.status_code == 409 and off.json()["detail"]["error"] == "autostart off"
        register_with(env, arguments=("-m", "core.agents.collector"))
        stale = signed(client, "POST", "/api/agents/autostart", {"action": "start"})
        assert stale.status_code == 409 and stale.json()["detail"]["error"] == "autostart stale"
        foreign = au.TaskCommand("C:\\Tools\\other.exe", ("--serve",), str(env.root), SID, SID, "LeastPrivilege")
        env.scheduler.tasks[au.task_name(env.root)] = au.task_xml(foreign)
        theirs = signed(client, "POST", "/api/agents/autostart", {"action": "disable", "hello": HELLO})  # (5.2 AS)
        assert theirs.status_code == 409 and theirs.json()["detail"]["error"] == "autostart not ours"


def test_the_change_route_reports_a_mismatch(env):
    real = env.scheduler.__call__

    def tamper(args, timeout):
        result = real(args, timeout)
        if args[0] == "/Create":
            name = args[args.index("/TN") + 1]
            env.scheduler.tasks[name] = env.scheduler.tasks[name].replace("--background", "--x")
        return result

    app, _ = route_app(env, autostart=env.build(runner=tamper, health=None, shutdown=None))
    with TestClient(app) as client:
        response = signed(client, "POST", "/api/agents/autostart", {"action": "enable"})
    assert response.status_code == 502 and response.json()["detail"]["error"] == "autostart mismatch"


def test_the_real_server_module_wires_the_real_switch_only_when_run_as_a_script():
    source = (Path(__file__).resolve().parent.parent / "server.py").read_text(encoding="utf-8")
    assert 'autostart=agents_autostart.Autostart(ROOT) if __name__ == "__main__" else None' in source
    import server
    assert server.app.state is not None  # importing builds the app without a switch (no Task Scheduler at import)


# --- the demo server's stand-in ---------------------------------------------------------------------------------------------
def test_the_demo_switch_is_in_memory_off_and_has_one_dead_task(tmp_path):
    collector = da.DemoCollector(da.populate_demo_store(tmp_path / "demo.sqlite3"))
    switch = da.demo_autostart(tmp_path, collector)
    assert isinstance(switch.runner, au.MemoryScheduler)
    status = switch.status()
    assert status.state == "off" and status.others == 1 and status.others_stale == 1 and status.collector == "running"
    assert switch.enable().status.state == "stale"  # on, with a dead task left: Repair shows
    assert switch.repair().status.state == "on"
    off = switch.disable()
    assert off.note == "stopped" and collector.stopped and off.status.collector == "not_running"
    switch.enable()
    assert switch.start().note == "started" and not collector.stopped


# --- B9a (s4-b9 Draft 2 M2): the demo reset agents-autostart.spec.ts calls before and after its test ----------------------
def _demo_app_with_switch(tmp_path):
    from tools import demo_server
    directory = tmp_path / "demo"
    directory.mkdir()
    config = da.demo_config(directory)
    switch = da.demo_autostart(directory, config.collector)
    return demo_server.build_app("ok", directory, agents=config, autostart=switch), switch, config.collector


def _demo_signed(client, method, body=None):
    raw = b"" if body is None else json.dumps(body).encode()
    headers = {"X-MC-Auth": api.sign_api_request(api.DEMO_KEY, method, "/api/agents/autostart", raw)}
    if body is not None:
        headers["Content-Type"] = "application/json"
    return client.request(method, "/api/agents/autostart", content=raw if body is not None else None, headers=headers)


def test_the_demo_autostart_reset_puts_the_spec_start_back_on_the_same_objects(tmp_path):
    app, switch, collector = _demo_app_with_switch(tmp_path)
    scheduler, start = switch.runner, dict(switch.runner.tasks)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        before = _demo_signed(client, "GET").json()
        # the spec's own path: repair, on, off (stops the collector), on again; it ends on, with the collector stopped
        # in between, plus a planted failure the reset must also clear
        for action in ("repair", "enable", "disable", "enable"):
            body = {"action": action}
            if action == "disable":  # 5.2 AS: turning it off needs Hello (the demo's real gate, the demo key)
                body["hello"] = demo_hello(collector, "autostart_off")
            assert _demo_signed(client, "POST", body).status_code == 200, action
        scheduler.fail["/Run"] = au.MemoryScheduler.DENIED
        assert collector.stopped and switch.status().state == "on" and scheduler.calls

        assert client.post("/api/demo/agents/reset-autostart").json() == {"ok": True}
        assert switch.runner is scheduler and scheduler.tasks == start  # in place: server.py holds these objects
        assert scheduler.fail == {} and scheduler.calls == [] and not collector.stopped
        after = _demo_signed(client, "GET").json()  # what the switch's route answers is the start again
        assert after == before
        status = switch.status()
        assert status.state == "off" and status.others == 1 and status.others_stale == 1 and status.collector == "running"
        assert client.post("/api/demo/agents/reset-autostart").json() == {"ok": True}  # idempotent
        assert scheduler.tasks == start


def test_the_demo_autostart_reset_waits_for_a_running_action(tmp_path):
    collector = da.DemoCollector(da.populate_demo_store(tmp_path / "demo.sqlite3"))
    switch = da.demo_autostart(tmp_path, collector)
    switch.enable()
    with switch._lock:  # an action in progress: the reset must not change the tasks under it
        done = threading.Event()
        worker = threading.Thread(target=lambda: (da.demo_reset_autostart(switch, collector), done.set()))
        worker.start()
        assert not done.wait(0.2)
        assert switch.runner.tasks != switch.runner.demo_initial  # nothing changed under the action (backs up the wait)
    assert done.wait(5)
    worker.join(5)
    assert switch.runner.tasks == switch.runner.demo_initial


def test_the_reset_route_exists_only_for_the_demo_switch(tmp_path):
    from fastapi import FastAPI
    collector = da.DemoCollector(da.populate_demo_store(tmp_path / "demo.sqlite3"))
    config = type("Config", (), {"collector": collector})()
    plain = FastAPI()
    da.add_autostart_reset_route(plain, au.Autostart(tmp_path, runner=au.MemoryScheduler()), config)  # not the demo's
    da.add_autostart_reset_route(plain, None, config)
    da.add_autostart_reset_route(plain, da.demo_autostart(tmp_path, collector), type("Config", (), {"collector": None})())
    assert not [r for r in plain.routes if getattr(r, "path", "") == "/api/demo/agents/reset-autostart"]


# --- R3: the logon trigger repeats as a watchdog ------------------------------------------------------------------------------
def test_the_logon_trigger_repeats_as_a_watchdog_until_logoff(env):
    env.build().enable()
    trigger = registered_xml(env).find("t:Triggers/t:LogonTrigger", NS)
    tags = [child.tag.split("}")[1] for child in trigger]
    assert tags == ["Repetition", "Enabled", "UserId", "Delay"]  # Windows' own export order
    repetition = trigger.find("t:Repetition", NS)
    assert repetition.find("t:Interval", NS).text == au.WATCHDOG_INTERVAL == "PT1M"
    assert repetition.find("t:Duration", NS) is None  # no duration: it repeats until logoff
    assert repetition.find("t:StopAtDurationEnd", NS).text == "false"
    settings = registered_xml(env).find("t:Settings", NS)
    assert settings.find("t:MultipleInstancesPolicy", NS).text == "IgnoreNew"  # a repetition is a no-op while it runs


# --- fix round: a task that won't run never reads as "on" -------------------------------------------------------------------------
@pytest.mark.parametrize("old,new,label", [
    ("<Enabled>true</Enabled><Hidden>", "<Enabled>false</Enabled><Hidden>", "disabled"),
    ("<Enabled>true</Enabled><UserId>", "<Enabled>false</Enabled><UserId>", "disabled"),
    ("<LogonType>InteractiveToken</LogonType>", "<LogonType>Password</LogonType>", "settings changed"),
    ("<Repetition><Interval>PT1M</Interval>", "<Repetition><Interval>PT12H</Interval>", "settings changed"),
    ("<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", "<ExecutionTimeLimit>PT72H</ExecutionTimeLimit>", "settings changed"),
])
def test_a_task_that_will_not_run_is_stale_and_repair_fixes_it(env, old, new, label):
    env.build().enable()
    name = au.task_name(env.root)
    text = env.scheduler.tasks[name]
    assert text.count(old) == 1
    env.scheduler.tasks[name] = text.replace(old, new)
    status = env.build().status()
    assert status.state == "stale" and label in status.problems and not status.current
    assert env.build().start().error == "autostart stale"
    assert env.build().repair().note == "repaired" and env.build().status().state == "on"


def test_the_principal_of_another_user_is_settings_changed(env):
    found = au.parse_task_xml(au.task_xml(env.build().expected()))
    other = au.TaskCommand(**{**found.__dict__, "principal_user": "S-1-5-21-9-9-9-1001"})
    assert "settings changed" in au.problems_of(other, env.build().expected())
    named = au.TaskCommand(**{**found.__dict__, "principal_user": "HOST\\maxuser"})
    assert au.problems_of(named, env.build().expected(), ("HOST\\maxuser",)) == ()


def test_absent_enabled_flags_default_to_true_and_a_missing_watchdog_is_settings_changed(env):
    text = au.task_xml(env.build().expected())
    without = text.replace("<Enabled>true</Enabled>", "")
    parsed = au.parse_task_xml(without)
    assert parsed.task_enabled == "true" and parsed.trigger_enabled == "true"
    no_watchdog = au.parse_task_xml(text.replace(WATCHDOG_XML, "<Repetition>"))
    assert no_watchdog.repetition is None
    assert "settings changed" in au.problems_of(no_watchdog, env.build().expected())


def test_the_written_task_reads_back_with_every_run_field(env):
    parsed = au.parse_task_xml(au.task_xml(env.build().expected()))
    assert (parsed.task_enabled, parsed.trigger_enabled, parsed.logon_type, parsed.repetition, parsed.time_limit) == (
        "true", "true", "InteractiveToken", au.WATCHDOG_INTERVAL, "PT0S")
    assert au.problems_of(parsed, env.build().expected()) == ()
