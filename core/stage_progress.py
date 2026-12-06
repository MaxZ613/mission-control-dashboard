"""Stage progress (widget improvements W4, brief wi-e): each project's stage, sub-stage, current step and its state, read
from the project's own docs. `GET /api/stage-progress` serves it, cached for 60 s.

The projects are the Hello-approved launch repos (core/projects_list.py, `app.state.projects`); their paths are used
here only and never leave the backend. For each project:
  * **Primary: `<project>/docs/progress.md`.** Its FIRST fenced block tagged `progress` holds `key: value` lines (keys
    `stage`, `sub-stage`, `step`, `state`, `updated` and the optional `step_id`; unknown keys are ignored, the first of a
    repeated key wins). Values are cut to 80 characters with control and format characters dropped; a `state` outside
    STATES is shown as given (lower-cased like the known ones), cut to 40. At most 64 KB of the file is read.
  * **Fallback: the briefs.** The newest `docs/briefs/*.md` brief by the commit time of the commit that added it (one
    `git log --diff-filter=A` through core/safe_git.py; a brief git never committed, or every brief when git is missing
    or refuses the repo, by its file mtime, capped at now), ignoring `*-report.md`, `*-review.md` and `*-common.md`. Its step id is the stem up to the second `-`
    (`wi-c-git` -> `wi-c`); its state is `planned` (brief only), `built` (`<id>-report.md` exists) or `reviewed`
    (`<id>-review.md` exists). At most 2000 brief files are listed.
  * **The strip** (brief, report, review written?) is computed for the step whenever its id is known: the brief's own
    id, or `step_id` in progress.md. It is matched against the listing only: no path is ever built from a value.
Reads stay inside `<project>/docs/`: `docs` must be a real folder of the project (not a link or junction out of it), and
each file's resolved path must have the expected parent, so a symlink or junction never leads out. Never raises; an
error is one of a fixed set (ERRORS), and a log line names only the exception type.

The cases (brief wi-j1, so the card can tell "not set up" from broken; each a fixed value, never a path or free text):
  * `error: "no project"`: the launch repo's path is missing or not a folder.
  * `error: "no docs"`: the project has no `docs` at all: not set up (as is `error: null` with `source: "none"`, a docs
    folder holding neither progress.md nor a brief).
  * `error: "docs refused"`: `docs` is there but is not a plain folder of the project (a file, a symlink, a junction or a
    mismatched path).
  * `error: "unreadable"`: `docs` (or a file in it) could not be read.
  * `error: "no block"`: `docs/progress.md` has no ```progress block and there is no brief to fall back on.
  * `error: "progress refused"`: `docs/progress.md` is not a plain file of docs (a link out, a folder), and no brief.
  * `progress_file`, beside `source`: `"ok"` (a block was read), `"missing"`, `"no block"` or `"refused"`; null when docs
    was never looked into (no project, a refused or unreadable docs). With briefs to fall back on, a `"no block"` or
    `"refused"` file keeps `source: "briefs"` and `error: null`, and the card says what is wrong with the file.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from core import safe_git

logger = logging.getLogger(__name__)

CACHE_TTL_S = 60.0
MAX_PROGRESS_BYTES = 64 * 1024
MAX_BRIEFS = 2000
VALUE_MAX = 80
STATE_MAX = 40
KEYS = ("stage", "sub-stage", "step", "state", "updated", "step_id")
STATES = ("planned", "building", "reviewing", "done", "blocked")
BRIEF_STATES = ("planned", "built", "reviewed")
IGNORED_SUFFIXES = ("-report.md", "-review.md", "-common.md")
STEP_ID = re.compile(r"[A-Za-z0-9._-]{1,40}")
BLOCK = re.compile(r"^```progress[ \t]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
SOURCE_PROGRESS, SOURCE_BRIEFS, SOURCE_NONE = "progress", "briefs", "none"
ERROR_UNREADABLE = "unreadable"
ERROR_NO_DOCS = "no docs"
ERROR_NO_PROJECT = "no project"  # wi-j1: the project folder is missing (or not a folder)
ERROR_DOCS_REFUSED = "docs refused"  # wi-j1: docs is a file, a link, a junction or a mismatched path
ERROR_NO_BLOCK = "no block"  # wi-j1: progress.md without a ```progress block, and no brief
ERROR_PROGRESS_REFUSED = "progress refused"  # wi-j1: progress.md is a link out of docs or not a file, and no brief
ERRORS = (ERROR_UNREADABLE, ERROR_NO_DOCS, ERROR_NO_PROJECT, ERROR_DOCS_REFUSED, ERROR_NO_BLOCK,
          ERROR_PROGRESS_REFUSED)  # fixed: the contract
FILE_OK, FILE_MISSING, FILE_NO_BLOCK, FILE_REFUSED = "ok", "missing", "no block", "refused"
PROGRESS_FILES = (FILE_OK, FILE_MISSING, FILE_NO_BLOCK, FILE_REFUSED)  # fixed: the contract (`progress_file`)


class _Refused(Exception):
    """A path that leads out of `<project>/docs/` (a symlink or junction): treated as missing."""


def clean(value: str, limit: int = VALUE_MAX) -> str:
    """Control and format characters dropped (Unicode Cc and Cf: no terminal codes, no bidi overrides), trimmed, cut."""
    kept = "".join(ch for ch in value if unicodedata.category(ch) not in ("Cc", "Cf"))
    return kept.strip()[:limit]


def parse_block(text: str) -> dict[str, str] | None:
    """The first ```progress block's known keys, cleaned; None when there is no block. CRLF and a BOM are fine."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    match = BLOCK.search(text)
    if match is None:
        return None
    values: dict[str, str] = {}
    for line in match.group(1).split("\n"):
        key, sep, value = line.partition(":")
        key = key.strip().lower()
        if not sep or key not in KEYS or key in values:
            continue
        value = clean(value)
        if key == "state":
            value = value.lower()
            value = value if value in STATES else value[:STATE_MAX]
        values[key] = value
    return values


def step_id_of(stem: str) -> str:
    """A brief's step id: its stem up to the second `-` (`wi-c-git` -> `wi-c`; `notes` -> `notes`)."""
    return "-".join(stem.split("-")[:2])


@dataclass(frozen=True)
class Strip:
    brief: bool
    report: bool
    review: bool


@dataclass(frozen=True)
class Docs:
    """What one project's docs folder holds (all names, no paths)."""
    briefs: dict[str, float]  # brief file name -> its time (commit time, else mtime)
    names: frozenset[str]  # every .md file name in docs/briefs (briefs, reports, reviews)
    truncated: bool = False  # the folder held more than MAX_BRIEFS entries: only the first ones were read

    def strip(self, step_id: str) -> Strip:
        brief = any(step_id_of(name[:-3]).lower() == step_id.lower() for name in self.briefs)
        lowered = {name.lower() for name in self.names}  # as the ignore filter: `wi-b-Report.md` is a report (R4)
        return Strip(brief, f"{step_id}-report.md".lower() in lowered, f"{step_id}-review.md".lower() in lowered)


def _docs_dir(project: Path) -> tuple[Path | None, str | None]:
    """(`<project>/docs`, None) when it is a real, listable folder of the project (its resolved parent is the project);
    else (None, the fixed error): no project, no docs, docs refused or unreadable (wi-j1)."""
    # (review J1-R6) an empty or relative path would read the server's own folder: no project
    if not str(project) or not project.is_absolute() or not project.is_dir():
        return None, ERROR_NO_PROJECT  # is_dir: False for a missing path or a file; an odd failure raises: "unreadable"
    docs = project / "docs"
    try:
        os.lstat(docs)
    except FileNotFoundError:
        return None, ERROR_NO_DOCS
    except OSError as exc:
        logger.warning("stage progress: a project's docs could not be looked at (%s)", type(exc).__name__)  # (J1-R4)
        return None, ERROR_UNREADABLE
    try:
        if docs.is_symlink() or docs.is_junction() or not docs.is_dir():
            return None, ERROR_DOCS_REFUSED
        if docs.resolve(strict=True).parent != project.resolve(strict=True):
            return None, ERROR_DOCS_REFUSED
        with os.scandir(docs) as entries:  # docs is listed once: a folder that can't be listed is unreadable
            next(entries, None)
    except OSError as exc:
        logger.warning("stage progress: a project's docs could not be listed (%s)", type(exc).__name__)  # (J1-R4)
        return None, ERROR_UNREADABLE
    return docs, None


def _inside(path: Path, parent: Path) -> Path:
    """`path` resolved, when its resolved parent is `parent` resolved; else _Refused (a link out of the folder)."""
    real = path.resolve(strict=True)
    if real.parent != parent.resolve(strict=True):
        raise _Refused()
    return real


def read_progress(docs: Path) -> tuple[str, dict[str, str] | None]:
    """`docs/progress.md`'s state (one of PROGRESS_FILES) and its progress block (at most MAX_PROGRESS_BYTES read; None
    unless the state is "ok"). A link out of docs, or a path that is not a file, is "refused". OSError otherwise."""
    path = docs / "progress.md"
    try:
        real = _inside(path, docs)
    except FileNotFoundError:
        # (review J1-R3) a dangling link or junction named progress.md is there but leads nowhere: refused, not missing
        return (FILE_REFUSED if os.path.lexists(path) else FILE_MISSING), None
    except _Refused:
        return FILE_REFUSED, None
    if not real.is_file():
        return FILE_REFUSED, None
    with open(real, "rb") as handle:
        data = handle.read(MAX_PROGRESS_BYTES)
    values = parse_block(data.decode("utf-8", "replace"))
    return (FILE_NO_BLOCK, None) if values is None else (FILE_OK, values)


def commit_times(project: Path) -> dict[str, float] | None:
    """docs/briefs file name -> the commit time of the commit that ADDED it (its newest add), from one `git log` through
    safe_git; None when git is missing, refuses the repo or fails (the caller then uses mtimes). The add, not the last
    edit: a typo fix to an old brief must not make it the newest (wi-e review R2). Only files directly in docs/briefs
    count: a sub-folder's file with the same name never lends its time (R1)."""
    # --diff-merges=first-parent: a brief added only inside a merge is dated by when it landed on this branch
    answer = safe_git.run(project, ["log", "--diff-filter=A", "--no-renames", "--diff-merges=first-parent",
                                    "--format=%ct", "--name-only", "-z", "--relative", "--", "docs/briefs"])
    if not answer.ok:
        return None
    times: dict[str, float] = {}
    current: float | None = None
    for field in answer.text().split("\0"):
        field = field.strip("\n")
        if field.isdigit():
            current = float(field)
        elif field and current is not None:
            folder, _, name = field.replace("\\", "/").rpartition("/")
            if folder == "docs/briefs":
                times.setdefault(name, current)  # git log is newest first: the first time seen is the newest
    return times


def read_briefs(project: Path, docs: Path) -> Docs | None:
    """The briefs folder's listing (at most MAX_BRIEFS entries of any kind looked at, links out of it skipped; past the
    cap `truncated` says the listing is partial), or None when there is none."""
    folder = docs / "briefs"
    try:
        real_folder = _inside(folder, docs)
    except (FileNotFoundError, _Refused):
        return None
    if not real_folder.is_dir():
        return None
    files: dict[str, Path] = {}
    seen, truncated = 0, False
    with os.scandir(folder) as entries:
        for entry in entries:
            seen += 1
            if seen > MAX_BRIEFS:  # every entry counts toward the cap, not only the .md files (review R-E5)
                truncated = True
                break
            if not entry.name.lower().endswith(".md"):
                continue
            path = folder / entry.name
            try:
                real = _inside(path, folder)
            except (OSError, _Refused):
                continue
            if real.is_file():
                files[entry.name] = real
    names = frozenset(files)
    candidates = [name for name in names if not name.lower().endswith(IGNORED_SUFFIXES)]
    committed = commit_times(project) if candidates else None
    briefs: dict[str, float] = {}
    for name in candidates:
        when = committed.get(name) if committed is not None else None
        # an mtime in the future (clock skew, a copied file) would win forever: capped at now (R5)
        briefs[name] = when if when is not None else min(files[name].stat().st_mtime, time.time())
    return Docs(briefs, names, truncated)


def _date(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone().date().isoformat()


def _strip_body(strip: Strip | None) -> dict | None:
    return None if strip is None else {"brief": strip.brief, "report": strip.report, "review": strip.review}


def project_progress(project_id: str, name: str, path: str) -> dict:
    """One project's entry of the answer (no path in it). Never raises."""
    entry = {"id": project_id, "name": name, "source": SOURCE_NONE, "stage": None, "sub_stage": None, "step": None,
             "state": None, "updated": None, "strip": None, "truncated": False, "error": None, "progress_file": None}
    try:
        project = Path(path)
        docs, why = _docs_dir(project)
        if docs is None:
            entry["error"] = why
            entry["progress_file"] = FILE_MISSING if why == ERROR_NO_DOCS else None
            return entry
        file_state, block = read_progress(docs)
        entry["progress_file"] = file_state
        listing = read_briefs(project, docs)
        entry["truncated"] = listing is not None and listing.truncated
        if block is not None:
            step_id = block.get("step_id", "")
            entry.update(source=SOURCE_PROGRESS, stage=block.get("stage") or None,
                         sub_stage=block.get("sub-stage") or None, step=block.get("step") or None,
                         state=block.get("state") or None, updated=block.get("updated") or None)
            if listing is not None and STEP_ID.fullmatch(step_id):
                entry["strip"] = _strip_body(listing.strip(step_id))
            return entry
        if listing is not None and listing.briefs:
            newest = max(listing.briefs, key=lambda brief: (listing.briefs[brief], brief))
            step_id = step_id_of(newest[:-3])
            strip = listing.strip(step_id)
            state = "reviewed" if strip.review else "built" if strip.report else "planned"
            entry.update(source=SOURCE_BRIEFS, step=clean(newest[:-3]), state=state,
                         updated=_date(listing.briefs[newest]), strip=_strip_body(strip))
        elif file_state == FILE_NO_BLOCK:  # a file the planner meant to keep: broken, not unset (wi-j1)
            entry["error"] = ERROR_NO_BLOCK
        elif file_state == FILE_REFUSED:
            entry["error"] = ERROR_PROGRESS_REFUSED
        return entry
    except Exception as exc:  # noqa: BLE001 - any failure is "unreadable"; the text could name a path, so only the type
        logger.warning("stage progress: a project's docs could not be read (%s)", type(exc).__name__)
        return {**entry, "source": SOURCE_NONE, "stage": None, "sub_stage": None, "step": None, "state": None,
                "updated": None, "strip": None, "truncated": False, "error": ERROR_UNREADABLE, "progress_file": None}


def build_answer(projects_result, now: Callable[[], datetime] | None = None) -> dict:
    """The body of `GET /api/stage-progress` for a core.projects_list.ProjectsResult: ids, names and progress only."""
    moment = (now or (lambda: datetime.now(timezone.utc)))()
    return {
        "projects": [project_progress(p.id, p.name, p.path) for p in projects_result.projects],
        "reason": projects_result.reason,  # why the list is empty (the projects list's fixed reasons), else None
        "generated_at": moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


class StageProgressCache:
    """`build_answer(projects.get())`, remembered for `ttl_s` (one read at a time; thread-safe)."""

    def __init__(self, projects, ttl_s: float = CACHE_TTL_S, mono: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] | None = None):
        self._projects = projects
        self._ttl_s = ttl_s
        self._mono = mono
        self._now = now
        self._lock = threading.Lock()
        self._value: dict | None = None
        self._at = 0.0

    def get(self) -> dict:
        with self._lock:
            now = self._mono()
            if self._value is None or now - self._at >= self._ttl_s:
                self._value = build_answer(self._projects.get(), self._now)
                self._at = now
            return self._value
