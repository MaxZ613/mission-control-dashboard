"""Start the Mission Control agents collector at logon, or stop doing so (stage 3 A7). RUN BY THE USER.

    python tools/agents_autostart.py status
    python tools/agents_autostart.py enable  [--dry-run]
    python tools/agents_autostart.py disable [--dry-run] [--keep-running]
    python tools/agents_autostart.py repair  [--dry-run]
    python tools/agents_autostart.py start

status   is this checkout's logon task registered; does its command still run this checkout's collector with this
         Python (it goes stale after a move or a Python upgrade); is a collector running now (its health check).
enable   registers a per-user Task Scheduler task "MissionControl-AgentsCollector-<checkout hash>": at logon of this user,
         no admin, no highest privileges, the base interpreter's pythonw.exe (no window) running core.agents.collector in
         this checkout, brought back within 10 minutes if it dies. A second enable changes nothing.
disable  stops the collector the task runs through its own signed /shutdown, then deletes the task (only if it has our
         shape; --keep-running leaves the collector running). With autostart already off it changes nothing, and a
         collector started by hand is left running.
repair   re-registers a stale task, and deletes other checkouts' tasks of our shape that can no longer run.
start    starts the collector now through the registered task (it then runs on after this console closes).
--dry-run prints what would change and changes nothing.

Exit codes: 0 done (status: on and current); 1 status: off; 2 bad arguments; 3 on but stale (run repair), or a
re-register that did not read back as expected; 4 the Task Scheduler refused or failed (the line says whether anything
was left changed); 5 the collector could not be confirmed stopped (no confirmation, or it could not be verified).
Same switch as Settings -> Agents data -> "Start the collector at logon". Design: core/agents/autostart.py.
"""

import argparse
import http.client
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import autostart, channel  # noqa: E402

EXIT_OK, EXIT_OFF, EXIT_ARGS, EXIT_STALE, EXIT_FAILED, EXIT_NOT_STOPPED = 0, 1, 2, 3, 4, 5

NOTE_TEXT = {
    "already on": "already on; nothing changed",
    "already off": "already off; nothing changed (a collector started by hand is left running)",
    "on, unverified": "re-registered, but the task does not read back as expected: check status, then repair",
    "on": "on: the collector starts at your next logon",
    "off": "off: the task is removed",
    "repaired": "repaired: stale tasks were re-registered or removed",
    "nothing to repair": "nothing to repair",
    "stopped": "the running collector was stopped",
    "stop not confirmed": "the running collector did not confirm it stopped",
    "unverified collector left running": "something answers on the collector's port but could not be verified; left alone",
    "started": "started; the collector is running",
    "start requested": "start requested; the collector has not answered yet (check again with status)",
    "already running": "the collector is already running",
    "dry run": "dry run: nothing was changed",
}
ERROR_TEXT = {
    autostart.ACCESS_DENIED: "Windows refused the change (access denied); nothing was changed",
    autostart.NOT_OURS: "a task with this name was not made by the dashboard; nothing was changed",
    autostart.TIMED_OUT: "the Task Scheduler did not answer in time; nothing was changed",
    autostart.NO_SCHTASKS: "schtasks.exe was not found; nothing was changed",
    autostart.UNREADABLE: "the registered task could not be read",
    autostart.REFUSED_IN_TESTS: "the real Task Scheduler is not used under tests",
    "autostart off": "the logon task is not registered: run enable first",
    "autostart stale": "the logon task is stale: run repair first",
    "registered task does not match": "the registered task did not read back as expected",
}


class UnsignedHealth:
    """No readable app secret: the bare /health ({"ok": true}). It can only say "something answers", not that it is the
    collector, so a 200 counts as unverified."""

    def __init__(self, port: int):
        self.port = port

    def health(self):
        conn = http.client.HTTPConnection(channel.HOST, self.port, timeout=2.0)
        try:
            conn.request("GET", "/health", headers={"Host": f"127.0.0.1:{self.port}"})
            status = conn.getresponse().status
        except (OSError, http.client.HTTPException):
            return _Answer("down")
        finally:
            conn.close()
        return _Answer("unverified" if status == 200 else "down")


class _Answer:
    def __init__(self, state):
        self.state, self.body = state, None


def collector_client(env=None):
    """A signed client when the app secret is readable (the user's own, user-only file), else the unsigned probe."""
    from core.agents import api
    env = os.environ if env is None else env
    raw = env.get("MC_COLLECTOR_PORT", "")
    port = int(raw) if raw.isascii() and raw.isdigit() and 1024 <= int(raw) <= 65535 else channel.DEFAULT_PORT
    try:
        key = api.load_app_key(api.default_secret_dir(env))
    except api.SecretUnavailable:
        return UnsignedHealth(port)
    return api.CollectorClient(key, port)


def build(env=None, **overrides) -> autostart.Autostart:
    client = overrides.pop("client", None) or collector_client(env)
    return autostart.Autostart(ROOT, health=client.health,
                               shutdown=(lambda: autostart.shutdown_collector(client))
                               if not isinstance(client, UnsignedHealth) else None, **overrides)


def describe(status: autostart.Status) -> list[str]:
    lines = []
    if status.error is not None:
        lines.append(f"autostart: unknown ({ERROR_TEXT.get(status.error, status.error)})")
    elif not status.registered:
        lines.append(f"autostart: off (task {status.name} is not registered)")
    elif status.current:
        lines.append(f"autostart: on (task {status.name}); its command runs this checkout's collector")
    else:
        lines.append(f"autostart: STALE (task {status.name}): {', '.join(status.problems)}; run repair")
    if status.others:
        lines.append(f"other checkouts' tasks: {status.others} ({status.others_stale} can no longer run; repair removes "
                     "those)")
    running = {"running": "running", "not_running": "not running",
               "unverified": "something answers on its port but could not be verified"}[status.collector]
    lines.append(f"collector: {running}" + (f" (pid {status.pid})" if status.pid else ""))
    if status.in_worktree:
        lines.append("note: this checkout is a git worktree; a logon task would run this worktree's code")
    return lines


def main(argv=None, *, env=None, out=None, make=None) -> int:
    out = out or sys.stdout
    parser = argparse.ArgumentParser(prog="python tools/agents_autostart.py",
                                     description="Start the agents collector at logon (per user, no admin).")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    for name in ("enable", "repair"):
        sub.add_parser(name).add_argument("--dry-run", action="store_true")
    off = sub.add_parser("disable")
    off.add_argument("--dry-run", action="store_true")
    off.add_argument("--keep-running", action="store_true")
    sub.add_parser("start")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exit_:
        return EXIT_ARGS if exit_.code else EXIT_OK
    switch = (make or build)(env)

    def say(line: str) -> None:
        print(line, file=out)

    if args.command == "status":
        status = switch.status()
        for line in describe(status):
            say(line)
        return {"on": EXIT_OK, "off": EXIT_OFF, "stale": EXIT_STALE}.get(status.state, EXIT_FAILED)
    if args.command == "enable":
        outcome = switch.enable(dry_run=args.dry_run)
    elif args.command == "repair":
        outcome = switch.repair(dry_run=args.dry_run)
    elif args.command == "disable":
        outcome = switch.disable(dry_run=args.dry_run, stop=not args.keep_running)
    else:
        outcome = switch.start()
    for line in outcome.plan if getattr(args, "dry_run", False) else ():
        say(f"would: {line}")
    if not outcome.ok:
        reason = ERROR_TEXT.get(outcome.error, outcome.error)
        if outcome.error == "registered task does not match":
            reason += ("; the new task was removed again" if outcome.note == "rolled back"
                       else "; the task is still registered: run disable")
        say(f"{args.command}: failed: {reason}")
        if outcome.error in ("autostart off", "autostart stale", "registered task does not match"):
            return EXIT_STALE if outcome.error != "autostart off" else EXIT_OFF
        return EXIT_FAILED
    say(f"{args.command}: {NOTE_TEXT.get(outcome.note, outcome.note)}")
    if outcome.status is not None and not getattr(args, "dry_run", False):
        for line in describe(outcome.status):
            say(line)
    if outcome.note in ("stop not confirmed", "unverified collector left running"):
        return EXIT_NOT_STOPPED  # the collector may still be running
    if outcome.note == "on, unverified":
        return EXIT_STALE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
