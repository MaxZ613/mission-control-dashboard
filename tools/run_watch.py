"""One watcher for every long run (5.2 RW, docs/briefs/s5-2-rw-run-watch.md): exits with one plain line the moment any
run needs the planner, so the app's background monitor wakes it. It never stops or kills anything.

It reads the live progress files of the one contract (tools/run_progress.py) in the checkouts the Agents page trusts,
found by the same walk (core/agents/eta.progress_folders: the main checkout and its side-session worktrees), every
--every seconds, and exits as soon as any run:
  * ended in an error: a mirrored spare-PC run whose state is "error" (exit 1);
  * crashed: its writer's pid is gone while its file remains, and it was still writing within CRASH_RECENT_S of this
    watch's start. An older dead file (still younger than LEFTOVER_S) is reported once, on the watch's first look only,
    as having stopped before the watch began (a run that died in a PC restart, which a restarted watcher would
    otherwise never say); on later looks it is a leftover, not a run;
    for a mirrored spare-PC run the pid is the mirror's, so the line says the mirroring stopped (exit 2);
  * stalled: no movement for --stall-min (default 20) minutes: a pytest run's `moved` (its heartbeat keeps `updated`
    fresh even while one test hangs), any other run's `updated` (a planted-bug run's heartbeat goes on while one
    planted bug runs, so for it a stall means the whole process froze; its own --timeout ends a slow planted bug; a
    mirrored run's `updated` is the spare PC's last answer) (exit 3);
  * will overrun: its time still to go ends past --deadline (exit 4): the run's own `minutes_left`, else the pace
    rule of the Agents page (core/agents/eta.pace_left_s) on a pytest run's `tested` to `moved`.
A spare PC that cannot be asked at all (with --remote) is exit 5. Several problems at once: the first in that order is the line. Exit 0 once no run is left in two looks at least
EMPTY_CONFIRM_S apart while the test queue (tools/test_queue.py's slot) is free, so the gap between two queued runs is
not an end: "all runs ended", or "no run found" when it never saw one. A file untouched for run_progress.LEFTOVER_S is a long-gone run's leftover (the next run there
removes it): not a run, never a problem. A run is counted once, by its run id.

--remote also mirrors the spare PC's detached run each round (tools/remote_tests.py's Mirror, the same code as
`remote_tests.py watch`), so its error shows here like any other run's.

Usage: `python tools/run_watch.py [--stall-min 20] [--deadline 18:30] [--remote] [--every 30] [--main-only]`, in the
background. --main-only (5.2 FF) watches only the main checkout's runs (and the spare PC's with --remote), not the
builders' short runs in side-session worktrees.
Run ONE mirror per spare-PC run: `--remote` here or `remote_tests.py watch`, never both. A spare-PC run that ended in
an error keeps its file, so a restarted watcher fires on it again until `remote_tests.py fetch` brings the result.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.agents import eta  # noqa: E402 - the one finder and the liveness question
from tools import run_progress as rp  # noqa: E402 - the one contract

EXIT_ENDED, EXIT_ERROR, EXIT_CRASH, EXIT_STALL, EXIT_DEADLINE, EXIT_TOOL = 0, 1, 2, 3, 4, 5
EMPTY_CONFIRM_S = 60.0  # (fix round) no run in two looks at least this far apart before "all runs ended"
CRASH_RECENT_S = 120.0  # a dead writer counts as a crash when it last wrote this close to the watch's start, or later
EVERY_S = 30.0
STALL_MIN = 20.0
SUITE_WORDS = {rp.SUITE_PYTEST: "test run", rp.SUITE_MUTANTS: "planted-bug run", rp.SUITE_REMOTE: "spare-PC run"}
MAIN = eta.test_scope.WHERE_MAIN  # progress_folders' `where` word for a root (5.2 FF: --main-only)


def find_runs(roots, clock=time.time, main_only: bool = False) -> list[dict]:
    """Every run's body (plus `where`, the checkout word) in the trusted checkouts, once per run id, newest file first.
    Leftovers older than run_progress.LEFTOVER_S are not runs. `main_only` (5.2 FF): only the roots' own runs (a
    mirrored spare-PC run's file is there too), never the side-session worktrees' (builders' short runs)."""
    seen, runs = set(), []
    now = clock()
    for folder, where in eta.progress_folders(roots):
        if main_only and where != MAIN:
            continue
        for path, mtime, body in rp.list_files(folder):
            if body["run"] in seen or mtime < now - rp.LEFTOVER_S:
                continue
            seen.add(body["run"])
            runs.append({**body, "where": where, "path": path})
    return runs


def label(run: dict) -> str:
    where = run.get("where")
    place = "" if run["suite"] == rp.SUITE_REMOTE else (
        " in the main checkout" if where == "main" else f" in worktree {where}")
    return SUITE_WORDS[run["suite"]] + place


def last_move(run: dict) -> float:
    """When the run last moved: its `moved` (a pytest run's heartbeat, or a mirror's poll, rewrites `updated` even
    while nothing moves), else `updated`."""
    stamp = run.get("moved") or run["updated"]
    return rp.parse_ts(stamp)


def minutes_left(run: dict) -> float | None:
    """The time still to go: the run's own estimate, else the pace rule on a pytest run's `tested` to `moved`."""
    if run.get("minutes_left") is not None:
        return run["minutes_left"]
    if run.get("tested") and run.get("moved"):
        seconds = eta.pace_left_s(run["done"], run["total"], rp.parse_ts(run["moved"]) - rp.parse_ts(run["tested"]))
        return None if seconds is None else seconds / 60
    return None


def problem(run: dict, now: float, alive, stall_s: float, deadline: float | None,
            since: float | None = None, first_look: bool = False) -> tuple[int, str] | None:
    """The run's problem as (exit code, one plain line), or None while it is healthy (or a leftover: a dead writer
    whose last write is older than `since` - CRASH_RECENT_S, said once on the first look only)."""
    if run.get("state") == rp.STATE_ERROR:
        return EXIT_ERROR, f"{label(run)} ended in an error: `remote_tests.py fetch --tail 40` brings its result"
    if not alive(run["pid"]):
        if since is not None and rp.parse_ts(run["updated"]) < since - CRASH_RECENT_S:
            if not first_look:
                return None  # a leftover from before this watch, already said on its first look: not a run
            return EXIT_CRASH, (f"{label(run)} stopped before this watch began: its process is gone (a crash, a kill "
                                "or a restart of this PC)")
        if run.get("path") is not None and not Path(run["path"]).exists():
            return None  # (fix round) it ended a moment ago and removed its file: not a crash
        if run["suite"] == rp.SUITE_REMOTE:
            return EXIT_CRASH, (f"{label(run)} is no longer mirrored (its `remote_tests.py watch` stopped); the run may "
                                "go on there: `remote_tests.py fetch` tells")
        return EXIT_CRASH, f"{label(run)} stopped without finishing: its process is gone (a crash or a kill)"
    quiet = now - last_move(run)
    if quiet > stall_s:
        return EXIT_STALL, f"{label(run)} has not moved for {quiet / 60:.0f} min (limit {stall_s / 60:g})"
    left = minutes_left(run)
    if deadline is not None and left is not None and now + 60 * left > deadline:
        at = datetime.fromtimestamp(deadline).strftime("%H:%M")
        return EXIT_DEADLINE, f"{label(run)} will overrun the deadline: about {left:.0f} min left, past {at}"
    return None


def live(run: dict, alive, since: float | None) -> bool:
    """Still a run: not ended, and not a dead writer's leftover from before this watch."""
    if run.get("state") == rp.STATE_ENDED:
        return False
    return run.get("state") == rp.STATE_ERROR or alive(run["pid"]) or since is None \
        or rp.parse_ts(run["updated"]) >= since - CRASH_RECENT_S


def check(runs: list[dict], now: float, alive, stall_s: float, deadline: float | None,
          since: float | None = None, first_look: bool = False) -> tuple[int, str] | None:
    """The first problem by the order above, or None (every run healthy, or none left)."""
    found = [p for p in (problem(r, now, alive, stall_s, deadline, since, first_look) for r in runs
                         if r.get("state") != rp.STATE_ENDED) if p is not None]
    return min(found, key=lambda p: p[0]) if found else None


def parse_deadline(text: str, now: float) -> float:
    """"HH:MM" (the next such time, local: tomorrow when it has passed today, so an overnight run's morning deadline
    works) or an ISO date and time ("2026-12-03T18:30"), as epoch seconds."""
    try:
        if len(text) <= 5 and ":" in text:
            hours, minutes = (int(part) for part in text.split(":"))
            today = datetime.fromtimestamp(now).replace(hour=hours, minute=minutes, second=0, microsecond=0)
            return (today if today.timestamp() > now else today + timedelta(days=1)).timestamp()
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        raise ValueError(f"--deadline takes HH:MM or an ISO date and time, not {text!r}") from None


def queue_busy() -> bool:
    """Whether a heavy test run holds tools/test_queue.py's slot (its own status: read_slot and holder_alive). A run
    waiting for the slot writes no progress file yet; while the slot is held, one is coming."""
    try:
        from tools import test_queue
        current = test_queue.read_slot(test_queue.queue_dir(ROOT))
        return current is not None and test_queue.holder_alive(current)
    except Exception:  # noqa: BLE001 - no queue to ask: nothing waits on it
        return False


def watch(roots, *, stall_min: float = STALL_MIN, deadline: float | None = None, every_s: float = EVERY_S,
          clock=time.time, sleep=time.sleep, alive=None, mirror=None, busy=None,
          main_only: bool = False) -> tuple[int, str]:
    """Look every `every_s` until a problem or no run is left; returns (exit code, the one line). `mirror` (a
    remote_tests.Mirror) is stepped first each round while its run goes."""
    alive = alive or eta._alive
    busy = busy or queue_busy
    mirroring = mirror is not None
    since = clock()
    ever = False  # any run seen
    empty_at = None  # the first of the current empty looks
    first = True  # the first look also reports a dead writer's young file from before the watch (once)
    while True:
        if mirroring:
            mirroring = _step(mirror)
        runs = find_runs(roots, clock, main_only)
        found = check(runs, clock(), alive, 60 * stall_min, deadline, since, first)
        first = False
        if found:
            return found
        if mirroring or any(live(r, alive, since) for r in runs):
            ever, empty_at = True, None
        elif busy():
            empty_at = None  # a queued run is about to start
        elif empty_at is None:
            empty_at = clock()
        elif clock() - empty_at >= EMPTY_CONFIRM_S:
            return EXIT_ENDED, "all runs ended" if ever else "no run found"
        sleep(every_s)


def _step(mirror) -> bool:
    """One mirror round; whether its run still goes. No answer for a moment: still going (the file then stops being
    refreshed, which reads as a stall after the limit)."""
    rt = sys.modules[type(mirror).__module__]  # the Mirror's own module (a test may load it by path)
    try:
        return mirror.step() is None
    except rt.ToolError as exc:
        if exc.code != rt.EXIT_UNREACHABLE:
            raise
        return True


def main(argv=None, runner=None, sleep=time.sleep, clock=time.time, alive=None, roots=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--stall-min", type=float, default=STALL_MIN, help="minutes without movement that make a "
                        f"stall (default {STALL_MIN:g})")
    parser.add_argument("--deadline", help="HH:MM (today) or an ISO date and time: a run whose own estimate ends "
                        "later is reported")
    parser.add_argument("--every", type=float, default=EVERY_S, help=f"seconds between looks (default {EVERY_S:g})")
    parser.add_argument("--remote", action="store_true", help="also mirror the spare PC's detached run")
    parser.add_argument("--remote-root", help="with --remote: the repo on the spare PC (remote_tests.py --root)")
    parser.add_argument("--root", action="append", help="a checkout to watch (default: this repo's main checkout); "
                        "repeatable")
    parser.add_argument("--main-only", action="store_true", help="5.2 FF: watch only the checkouts' own runs (and, "
                        "with --remote, the spare PC's), not the side-session worktrees' (builders' short test runs)")
    args = parser.parse_args(argv)
    if args.stall_min <= 0 or args.every <= 0:
        parser.error("--stall-min and --every take a positive number")
    try:
        deadline = parse_deadline(args.deadline, clock()) if args.deadline else None
    except ValueError as exc:
        parser.error(str(exc))
    roots = roots or [Path(r) for r in args.root or ()] or [eta.main_checkout(ROOT)]
    mirror = None
    if args.remote:
        from tools import remote_tests as rt
        remote = rt.Remote(root=args.remote_root, runner=runner) if args.remote_root else rt.Remote(runner=runner)
        mirror = rt.Mirror(remote, roots[0], quiet=True)
    try:
        code, line = watch(roots, stall_min=args.stall_min, deadline=deadline, every_s=args.every, clock=clock,
                           sleep=sleep, alive=alive, mirror=mirror, main_only=args.main_only)
    except Exception as exc:  # a refused or failed spare-PC call: one plain line, never a traceback read as an error
        if mirror is None or not hasattr(exc, "line"):
            raise
        code, line = EXIT_TOOL, f"could not watch the spare PC: {exc.line}"
    print(line, flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
