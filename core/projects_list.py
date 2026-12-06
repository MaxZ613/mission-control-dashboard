"""The projects list (widget improvements P0): the repos the git, test health and stage progress widgets report on.

The source is the launch repos the user approved with Windows Hello (the collector's agents-launch.json), read through
the agents view's `load_launch_settings` (core/agents/launcher.py `load_settings`, read-only; nothing here writes that
file). A repo is served only when every check passes (wi-a fix round F1):
  * the file was read (`status == "file"`) and carries an approval block;
  * the approval's doc hashes to its `doc_sha256` (launcher.doc_sha256, compared in constant time);
  * the repo's exact [id, path, name] is in the approved doc;
  * its path is a plain drive path (`X:\\` or `X:/`): never UNC, `\\\\?\\` or `\\\\.\\` (an SMB path would hand an NTLM
    hash to whoever runs that share the moment git touched it), never relative;
  * and the collector's last verified answer says the settings in force are approved (`settings_approved`): server.py
    cannot check the Hello signature itself (the key is the collector's), so the collector vouches. The collector down
    or unverified fails closed: no projects, reason "unverified".
`GET /api/projects` serves only each project's id and name: the PATH never leaves the backend (other backend modules
use it, through `core/safe_git.py`), and no path or name is ever logged. Never raises; every empty list has a fixed
reason.
"""

from __future__ import annotations

import hmac
import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable

logger = logging.getLogger(__name__)

SOURCE = "launch-repos"
CACHE_TTL_S = 30.0
APPROVAL_TTL_S = 30.0  # the collector's answer is asked for at most this often
REASON_AGENTS_OFF = "agents off"  # no loader: the agents routes are off here (no app secret, or a test app)
REASON_NO_REPOS = "no launch repos"  # the settings file is missing or lists no repo
REASON_UNREADABLE = "unreadable"  # the loader raised, the file is invalid, or an entry is malformed
REASON_UNAPPROVED = "unapproved"  # no approval, a doc that does not hash, no repo in it, or the collector says not approved
REASON_UNVERIFIED = "unverified"  # the collector is down, or its answer could not be verified
REASONS = (REASON_AGENTS_OFF, REASON_NO_REPOS, REASON_UNREADABLE, REASON_UNAPPROVED, REASON_UNVERIFIED)  # fixed: the contract

DRIVE_PATH = re.compile(r"[A-Za-z]:[\\/]")

Verify = Callable[[], "bool | None"]  # True: approved; False: not approved; None: down or unverified


@dataclass(frozen=True)
class Project:
    id: str  # the repo's salted project hash (the launcher's Repo.id)
    name: str  # the user's label: `names` data (masked from semi up in the UI)
    path: str  # backend only: never in an answer or a log line


@dataclass(frozen=True)
class ProjectsResult:
    projects: tuple[Project, ...]
    reason: str | None  # None when `projects` is not empty; else one of REASONS


def safe_path(path: str) -> bool:
    """A plain absolute drive path: `X:\\...` or `X:/...`, no NUL. UNC (`\\\\server`), `\\\\?\\`, `\\\\.\\`, `//server`
    and relative paths are refused."""
    return bool(DRIVE_PATH.match(path)) and "\0" not in path and not path.startswith(("\\", "/"))


def _approved_repos(settings) -> set[tuple[str, str, str]] | None:
    """The approved doc's repos, or None when there is no approval or its doc does not hash to its doc_sha256."""
    from core.agents import launcher  # read-only use of the launcher's own hash

    approved = getattr(settings, "approved", None)
    if approved is None:
        return None
    doc, digest = getattr(approved, "doc", None), getattr(approved, "doc_sha256", None)
    if not isinstance(doc, dict) or not isinstance(digest, str):
        return None
    if not hmac.compare_digest(launcher.doc_sha256(doc).encode("ascii"), digest.encode("ascii", "replace")):
        return None
    repos = doc.get("repos")
    if not isinstance(repos, list):
        return None
    return {tuple(entry) for entry in repos if isinstance(entry, list) and len(entry) == 3
            and all(isinstance(value, str) for value in entry)}


def read_projects(loader: Callable[[], object] | None, verify: Verify | None = None) -> ProjectsResult:
    """The projects and why there are none. Never raises. A log line names only the exception type. `verify` asks the
    collector whether the settings in force are approved; without one, nothing can be verified (fail closed)."""
    if loader is None:
        return ProjectsResult((), REASON_AGENTS_OFF)
    try:
        settings = loader()
        status = getattr(settings, "status", None)
        if status == "invalid":  # launcher.load_settings never raises: a bad file is "invalid"
            return ProjectsResult((), REASON_UNREADABLE)
        listed = []
        for repo in getattr(settings, "repos", ()):
            values = (getattr(repo, "id", None), getattr(repo, "name", None), getattr(repo, "path", None))
            if not all(isinstance(value, str) and value for value in values):
                logger.warning("projects: a launch repo entry is malformed")
                return ProjectsResult((), REASON_UNREADABLE)
            listed.append(Project(*values))
        if not listed:
            return ProjectsResult((), REASON_NO_REPOS)
        if status != "file":
            return ProjectsResult((), REASON_UNAPPROVED)
        approved = _approved_repos(settings)
        if approved is None:
            return ProjectsResult((), REASON_UNAPPROVED)
        projects = [p for p in listed if (p.id, p.path, p.name) in approved and safe_path(p.path)]
        if not projects:
            return ProjectsResult((), REASON_UNAPPROVED)
        verdict = verify() if verify is not None else None
    except Exception as exc:  # noqa: BLE001 - any failure is "unreadable"; the text could name a path, so only the type
        logger.warning("projects: the launch settings could not be read (%s)", type(exc).__name__)
        return ProjectsResult((), REASON_UNREADABLE)
    if verdict is None:
        return ProjectsResult((), REASON_UNVERIFIED)
    if verdict is not True:
        return ProjectsResult((), REASON_UNAPPROVED)
    return ProjectsResult(tuple(projects), None)


def load_projects(loader: Callable[[], object] | None, verify: Verify | None = None) -> list[Project]:
    """The projects, or [] when any check fails. Never raises."""
    return list(read_projects(loader, verify).projects)


def answer(result: ProjectsResult) -> dict:
    """The body of `GET /api/projects`: ids and names only (never the path)."""
    return {
        "projects": [{"id": project.id, "name": project.name} for project in result.projects],
        "source": SOURCE,
        "available": bool(result.projects),
        "reason": result.reason,
    }


class CollectorApproval:
    """`verify` for read_projects: the collector's verified `/launch/list` answer (CollectorClient.launches, over the
    signed channel server.py already holds), remembered for APPROVAL_TTL_S. `collector` is a getter (the client can
    appear after start, when a missing app secret turns up). True only for a verified 200 that says
    `settings_approved: true`; a verified "false" is False; no collector, down, unverified or an error is None."""

    def __init__(self, collector: Callable[[], object | None], ttl_s: float = APPROVAL_TTL_S,
                 mono: Callable[[], float] = time.monotonic):
        self._collector = collector
        self._ttl_s = ttl_s
        self._mono = mono
        self._lock = threading.Lock()
        self._value: bool | None = None
        self._at: float | None = None

    def _ask(self) -> bool | None:
        client = self._collector()
        if client is None or not hasattr(client, "launches"):
            return None
        answer_ = client.launches()
        if getattr(answer_, "state", None) != "ok" or not isinstance(getattr(answer_, "body", None), dict):
            return None
        return answer_.body.get("settings_approved") is True

    def __call__(self) -> bool | None:
        with self._lock:
            now = self._mono()
            if self._at is None or now - self._at >= self._ttl_s:
                try:
                    self._value = self._ask()
                except Exception as exc:  # noqa: BLE001 - a failing client is "unverified"; only the type is logged
                    logger.warning("projects: the collector check failed (%s)", type(exc).__name__)
                    self._value = None
                self._at = now
            return self._value


class ProjectsCache:
    """`read_projects(loader, verify)`, remembered for `ttl_s` (one read at a time; thread-safe). Other backend modules
    (the git widget) read the paths through `get()`."""

    def __init__(self, loader: Callable[[], object] | None, ttl_s: float = CACHE_TTL_S,
                 mono: Callable[[], float] = time.monotonic, verify: Verify | None = None):
        self._loader = loader
        self._verify = verify
        self._ttl_s = ttl_s
        self._mono = mono
        self._lock = threading.Lock()
        self._value: ProjectsResult | None = None
        self._at = 0.0

    def get(self) -> ProjectsResult:
        with self._lock:
            now = self._mono()
            if self._value is None or now - self._at >= self._ttl_s:
                self._value = read_projects(self._loader, self._verify)
                self._at = now
            return self._value
