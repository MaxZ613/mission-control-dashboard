"""Build and test health (widget improvements W3, brief wi-d): `GET /api/test-health` reads each project's test-run
record, `<main checkout>/.mc/test-runs.jsonl`, written by tools/test_record_pytest.py and the frontend's reporters
(frontend/test-reporters/).

For each project of the projects list (core/projects_list.py, Hello-approved launch repos only):
  * the record's folder is the parent of git's common dir (`git rev-parse --path-format=absolute --git-common-dir`,
    through core/safe_git.py), as the writers resolve it, so a launch repo that is a worktree still finds the main
    checkout's record; when git cannot say, the project's own folder;
  * only the record's last TAIL_LINES lines are read, seeking from the end (the file may be large);
  * a bad line (not JSON, not the v1 shape, over MAX_LINE_BYTES) is skipped and counted (`bad_lines`), never echoed;
  * per suite (pytest, vitest, playwright): the last run that is over (`last`), `runs_7d`, `cut_short_7d`, `flaky` and
    `running`. A start with no end is cut short once it is STALE_START_S old or a newer run of the suite started;
    before that it is `running`. `flaky`, within the suite's last FLAKY_WINDOW finished runs: test ids a run lists in
    `flaky_ids` (Playwright: passed on a retry in that run), and test ids that failed in one run and passed in another
    on the same commit with a clean working tree in both (`dirty` false: a test fixed by an uncommitted edit is not
    flaky; a line without `dirty`, or with null, never counts). The record keeps only failing ids, so a test "passed"
    in a run that was not cut short, did not list it, kept all its failing ids, and ran at least as many tests as the
    run it failed in (a rerun of a subset is not taken as a pass of everything it left out).
The answer has each project's id and name and its suites: never a path, a commit or a line's text. Cached CACHE_TTL_S.
Never raises.

Per project (brief wi-j1, so the card can tell "not set up" from broken): `present` says the record file exists (even
empty: "recorder set up, no runs yet"); `error` is one of ERRORS: `"no project"` when the launch repo's path is missing
or not a folder, `"unreadable"` when the record exists but could not be read; else null.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from core import safe_git

logger = logging.getLogger(__name__)

SUITES = ("pytest", "vitest", "playwright")
VERSION = 1
RECORD_DIR = ".mc"
RECORD_NAME = "test-runs.jsonl"
TAIL_LINES = 200
MAX_LINE_BYTES = 8 * 1024
STALE_START_S = 2 * 3600.0
WEEK = timedelta(days=7)
FLAKY_WINDOW = 20
MAX_FLAKY = 20
MAX_FAILED_IDS = 50
MAX_ID_CHARS = 300
CACHE_TTL_S = 15.0
ROOT_TTL_S = 300.0  # the record's folder (one git question per project) is asked again at most this often
GIT_TIMEOUT_S = 10.0
COUNTS = ("passed", "failed", "errors", "skipped")
RUN_ID = re.compile(r"[0-9A-Za-z-]{1,64}")
SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
REASON_UNREADABLE = "unreadable"  # the record exists but could not be read
REASON_NO_PROJECT = "no project"  # wi-j1: the project folder is missing (or not a folder)
ERRORS = (REASON_UNREADABLE, REASON_NO_PROJECT)  # fixed: the contract (a project's `error`)


def utc_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not 10 <= len(value) <= 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def record_folder(path: str) -> Path:
    """The folder holding `.mc/`: the parent of git's common dir when that is a `.git` folder, else `path` itself."""
    answer = safe_git.run(path, ["rev-parse", "--path-format=absolute", "--git-common-dir"], timeout=GIT_TIMEOUT_S)
    if answer.ok:
        lines = answer.text().strip().splitlines()
        common = Path(lines[0]) if lines else None
        if common is not None and common.is_absolute() and common.name.lower() == ".git" and common.is_dir():
            return common.parent
    return Path(path)


def tail_lines(record: Path, count: int = TAIL_LINES) -> list[bytes]:
    """The file's last `count` lines, reading at most count * (MAX_LINE_BYTES + 1) bytes from the end. A line cut by
    that window is dropped (it is longer than the limit). Raises OSError."""
    window = count * (MAX_LINE_BYTES + 1)
    with open(record, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        start = max(0, size - window)
        handle.seek(start)
        data = handle.read(window)
    lines = data.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if start > 0 and lines:
        lines.pop(0)  # the window starts mid-line
    return lines[-count:]


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 10**9 else None


def parse_line(raw: bytes) -> dict | None:
    """One record line as a checked dict, or None (a bad line). Only the fields the reader uses are kept."""
    if len(raw) + 1 > MAX_LINE_BYTES:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("v") != VERSION or value.get("suite") not in SUITES:
        return None
    run, event = value.get("run"), value.get("event")
    if not isinstance(run, str) or not RUN_ID.fullmatch(run) or event not in ("start", "end"):
        return None
    started = parse_time(value.get("started_at"))
    if started is None:
        return None
    entry = {"suite": value["suite"], "run": run, "event": event, "started": started}
    if event == "start":
        return entry
    counts = {name: _count(value.get(name)) for name in COUNTS}
    duration, exit_code, cut_short = value.get("duration_s"), value.get("exit"), value.get("cut_short")
    if any(v is None for v in counts.values()) or not isinstance(cut_short, bool):
        return None
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not 0 <= duration < 10**7:
        return None
    if isinstance(exit_code, bool) or not isinstance(exit_code, int) or not -(2**31) <= exit_code < 2**32:
        return None
    commit = value.get("commit")
    if commit is not None and not (isinstance(commit, str) and SHA.fullmatch(commit)):
        return None
    dirty = value.get("dirty")  # absent (lines before the field) reads as null: unknown
    if dirty is not None and not isinstance(dirty, bool):
        return None
    lists = {}
    for name in ("failed_ids", "flaky_ids"):
        ids = value.get(name, [])
        if not isinstance(ids, list):
            return None
        lists[name] = [node for node in ids if isinstance(node, str) and 0 < len(node) <= MAX_ID_CHARS][:MAX_FAILED_IDS]
    entry.update(counts, duration=float(duration), exit=exit_code, cut_short=cut_short, commit=commit, dirty=dirty,
                 **lists)
    return entry


def _over(run: dict) -> dict:
    """A finished or cut-short run, as served."""
    end = run.get("end")
    if end is None:  # a start with no end, counted as cut short
        return {"started_at": utc_iso(run["start"]["started"]), "finished_at": None, "duration_s": None,
                **{name: None for name in COUNTS}, "exit": None, "cut_short": True}
    return {"started_at": utc_iso(end["started"]), "finished_at": utc_iso(end["started"] + timedelta(seconds=end["duration"])),
            "duration_s": round(end["duration"], 2), **{name: end[name] for name in COUNTS}, "exit": end["exit"],
            "cut_short": end["cut_short"]}


def flaky_ids(ends: list[dict]) -> list[str]:
    """Test ids a run of `ends` (finished runs, oldest first) lists as flaky, or that failed in one and passed in
    another on the same commit, both with a clean working tree."""
    window = ends[-FLAKY_WINDOW:]
    found: list[str] = []
    for failing in reversed(window):  # newest first, so the cap keeps the recent ones
        for node in failing["flaky_ids"]:  # passed on a retry within that run
            if node not in found:
                found.append(node)
            if len(found) >= MAX_FLAKY:
                return found
        if failing["commit"] is None or failing["dirty"] is not False:
            continue
        total = sum(failing[name] for name in COUNTS)
        for node in failing["failed_ids"]:
            if node in found:
                continue
            for other in window:
                if other is failing or other["commit"] != failing["commit"] or other["cut_short"]:
                    continue
                if other["dirty"] is not False:
                    continue  # uncommitted edits (or unknown): its pass says nothing about this commit
                if len(other["failed_ids"]) < other["failed"] + other["errors"]:
                    continue  # its id list was capped (or has errors without ids): a missing id is not a pass
                if node not in other["failed_ids"] and sum(other[name] for name in COUNTS) >= total:
                    found.append(node)
                    break
            if len(found) >= MAX_FLAKY:
                return found
    return found


def suite_health(entries: list[dict], now: datetime) -> dict | None:
    """One suite's answer from its parsed lines (file order), or None when it has none."""
    if not entries:
        return None
    runs: dict[str, dict] = {}
    order: list[str] = []  # run ids by their first line
    over: list[tuple[int, dict]] = []  # (position of the line that ended it, run)
    for position, entry in enumerate(entries):
        run = runs.get(entry["run"])
        if run is None:
            run = runs[entry["run"]] = {"start": None, "end": None, "first": position}
            order.append(entry["run"])
        if entry["event"] == "start" and run["start"] is None:
            run["start"] = entry
        elif entry["event"] == "end" and run["end"] is None:
            run["end"] = entry
            over.append((position, run))
    running = None
    starts = [runs[r] for r in order if runs[r]["start"] is not None]
    for index, run in enumerate(starts):
        if run["end"] is not None:
            continue
        newer = index < len(starts) - 1  # a newer run of the suite started after it
        if newer or (now - run["start"]["started"]).total_seconds() >= STALE_START_S:
            over.append((run["first"], run))  # killed outright: cut short
        else:
            running = run
    over.sort(key=lambda item: item[0])
    served = [_over(run) for _, run in over]

    def when(run: dict) -> datetime:
        return run["end"]["started"] + timedelta(seconds=run["end"]["duration"]) if run["end"] else run["start"]["started"]

    week = [run for _, run in over if now - when(run) <= WEEK]
    ends = [run["end"] for _, run in over if run["end"] is not None]
    return {
        "last": served[-1] if served else None,
        "runs_7d": len(week),
        "cut_short_7d": sum(1 for run in week if run["end"] is None or run["end"]["cut_short"]),
        "flaky": flaky_ids(ends),
        "running": {"started_at": utc_iso(running["start"]["started"])} if running is not None else None,
    }


def empty_record(present: bool, error: str | None) -> dict:
    """A project's answer with no runs: the record file `present` or not, and the fixed `error` (or None)."""
    return {"suites": {suite: None for suite in SUITES}, "recorded": False, "present": present, "bad_lines": 0,
            "error": error}


def read_record(folder: Path, now: datetime) -> dict:
    """{suites, recorded, present, bad_lines, error} for one project's record. Never raises; never names the path."""
    record = folder / RECORD_DIR / RECORD_NAME
    try:
        lines = tail_lines(record)
    except FileNotFoundError:
        return empty_record(False, None)
    except OSError as exc:
        logger.warning("test health: a record could not be read (%s)", type(exc).__name__)
        return empty_record(True, REASON_UNREADABLE)  # it is there (a missing file is the case above), but unreadable
    bad = 0
    by_suite: dict[str, list[dict]] = {suite: [] for suite in SUITES}
    for raw in lines:
        raw = raw.rstrip(b"\r")
        if not raw.strip():
            continue
        entry = parse_line(raw)
        if entry is None:
            bad += 1
            continue
        by_suite[entry["suite"]].append(entry)
    suites = {suite: suite_health(by_suite[suite], now) for suite in SUITES}
    return {"suites": suites, "recorded": any(value is not None for value in suites.values()), "bad_lines": bad,
            "present": True, "error": None}


class TestHealth:
    """`GET /api/test-health`: the projects (a ProjectsCache's `get`) and their records, remembered for `ttl_s`.
    Thread-safe; one read at a time. `folder` resolves a project path to its record's folder (cached ROOT_TTL_S)."""

    __test__ = False  # not a pytest test class, despite the name

    def __init__(self, projects: Callable[[], object], clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 ttl_s: float = CACHE_TTL_S, mono: Callable[[], float] = time.monotonic,
                 folder: Callable[[str], Path] = record_folder, root_ttl_s: float = ROOT_TTL_S):
        self._projects = projects
        self._clock = clock
        self._ttl_s = ttl_s
        self._mono = mono
        self._folder = folder
        self._root_ttl_s = root_ttl_s
        self._lock = threading.Lock()
        self._value: dict | None = None
        self._at = 0.0
        self._folders: dict[str, tuple[float, Path]] = {}

    def _folder_of(self, path: str, now_mono: float) -> Path:
        hit = self._folders.get(path)
        if hit is None or now_mono - hit[0] >= self._root_ttl_s:
            try:
                hit = (now_mono, self._folder(path))
            except Exception as exc:  # noqa: BLE001 - only the type: the text could name the path
                logger.warning("test health: the record folder could not be found (%s)", type(exc).__name__)
                hit = (now_mono, Path(path))
            self._folders[path] = hit
        return hit[1]

    def _read(self, now_mono: float) -> dict:
        now = self._clock()
        result = self._projects()
        projects = []
        for project in getattr(result, "projects", ()):
            # wi-j1: a missing project folder is not a repo without a record; (R-J1-4) an empty or relative path (".")
            # would resolve against the server's own folder and show its record under another project's name
            if not project.path or not os.path.isabs(project.path) or not os.path.isdir(project.path):
                record = empty_record(False, REASON_NO_PROJECT)
            else:
                record = read_record(self._folder_of(project.path, now_mono), now)
            projects.append({"id": project.id, "name": project.name, **record})
        live = {project.path for project in getattr(result, "projects", ())}
        self._folders = {path: hit for path, hit in self._folders.items() if path in live}
        return {"projects": projects, "available": bool(projects), "reason": getattr(result, "reason", None),
                "generated_at": utc_iso(now)}

    def get(self) -> dict:
        with self._lock:
            now_mono = self._mono()
            if self._value is None or now_mono - self._at >= self._ttl_s:
                try:
                    self._value = self._read(now_mono)
                except Exception as exc:  # noqa: BLE001 - never raises; only the type is logged
                    logger.warning("test health: the read failed (%s)", type(exc).__name__)
                    self._value = {"projects": [], "available": False, "reason": REASON_UNREADABLE,
                                   "generated_at": utc_iso(self._clock())}
                self._at = now_mono
            return self._value
