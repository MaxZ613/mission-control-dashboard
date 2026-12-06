"""The git and projects widget's data (widget improvements W2, brief wi-c).

For each project the projects list serves (core/projects_list.py: only Hello-approved launch repos the collector
vouches for; a path is never taken from anywhere else), this module reads:
  * git: the branch, ahead and behind, the staged / changed / untracked / conflicted counts
    (`status --porcelain=v2 --branch --untracked-files=normal --ignore-submodules=all -z`) and the number of worktrees
    (`worktree list --porcelain -z`). Every git call goes through core/safe_git.py (no shell, an allowlisted
    environment, the repo's own programs switched off, risky configs refused), read-only, with a GIT_TIMEOUT_S timeout
    read at call time. Nothing is ever fetched;
  * open pull requests: `gh pr list` in the repo, only when gh is on PATH, the repo has a GitHub remote and git's own
    checks passed on it; at most every PR_TTL_S (its own cache, per project), with GH_TIMEOUT_S. gh starts git itself,
    so it gets safe_git.hardened_env() (the same overrides as GIT_CONFIG_COUNT/KEY_n/VALUE_n). No token is read or
    passed: gh uses its own login;
  * agents working there: the live agents board (core/agents/api.py `live`, read-only), counted per repo. A launched
    run's `run.launched` names the launch repo (`repo`) and that repo's salted project hash (`project`); every live row
    with that hash counts for the repo (desktop sessions in the same folder too), as running, waiting on you or idle.

Only fixed reasons leave this module: never git's or gh's stderr, a path, a project hash or a run id. Logs name an
exception's type only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

from core import safe_git
from core.errors import SourceUnavailable

logger = logging.getLogger(__name__)

GIT_TIMEOUT_S = 5.0  # each git call (read at call time, so tests can raise it on a loaded PC)
GH_TIMEOUT_S = 10.0
PR_TTL_S = 300.0  # gh runs at most this often per project
REFRESH_S = 30.0  # the git source's interval on the refresher
SOURCE_TIMEOUT_S = 120.0  # the whole fetch (several projects, a few git calls each, perhaps gh)
CLOSE_WAIT_S = 10.0  # at shutdown, how long the fetch in flight is waited for
FETCH_BUDGET_S = 90.0  # one fetch's time for all its git and gh calls, well inside SOURCE_TIMEOUT_S
MIN_STEP_S = 1.0  # less than this left: start nothing more
MAX_PRS = 20
MAX_TITLE = 120
MAX_BRANCH = 120
MAX_GH_OUTPUT = 1024 * 1024

STATUS_ARGS = ("status", "--porcelain=v2", "--branch", "--untracked-files=normal", "--ignore-submodules=all", "-z")
WORKTREE_ARGS = ("worktree", "list", "--porcelain", "-z")
REMOTE_ARGS = ("config", "--get-regexp", r"^remote\..*\.url$")
GH_ARGS = ("pr", "list", "--state", "open", "--json", "number,title,isDraft,headRefName", "--limit", str(MAX_PRS))

# a project's git error: a fixed set (the contract)
ERROR_NOT_A_REPO = "not a repo"
ERROR_GIT_MISSING = "git missing"
ERROR_TIMEOUT = "timeout"
ERROR_FAILED = "failed"
ERROR_UNSAFE_CONFIG = "unsafe config"  # safe_git refused the repo's config (a filter, a diff or merge driver...)
ERROR_UNSAFE_REPO = "unsafe repo"  # git's own ownership check (safe.directory)
ERRORS = (ERROR_NOT_A_REPO, ERROR_GIT_MISSING, ERROR_TIMEOUT, ERROR_FAILED, ERROR_UNSAFE_CONFIG, ERROR_UNSAFE_REPO)
_FROM_SAFE_GIT = {safe_git.REASON_NOT_A_REPO: ERROR_NOT_A_REPO, safe_git.REASON_GIT_MISSING: ERROR_GIT_MISSING,
                  safe_git.REASON_TIMEOUT: ERROR_TIMEOUT, safe_git.REASON_UNSAFE_CONFIG: ERROR_UNSAFE_CONFIG,
                  safe_git.REASON_UNSAFE_REPO: ERROR_UNSAFE_REPO}

# why a project has no PR list (never an error for the card)
PRS_GH_MISSING = "gh missing"
PRS_NO_REMOTE = "no github remote"
PRS_FAILED = "gh failed"
PRS_NOT_CHECKED = "not checked"  # git failed on the repo, or the fetch ran out of time: gh is not started
PRS_REASONS = (PRS_GH_MISSING, PRS_NO_REMOTE, PRS_FAILED, PRS_NOT_CHECKED)

# why a project has no agents counts
AGENTS_OFF = "agents off"  # the agents routes are off here (no app secret, a test app)
AGENTS_NONE = "none seen yet"  # no launch has named this repo yet, so its project hash is not known
AGENTS_UNAVAILABLE = "unavailable"  # the board could not be read
AGENTS_REASONS = (AGENTS_OFF, AGENTS_NONE, AGENTS_UNAVAILABLE)

PILLS = {"working": "running", "waiting": "waiting", "idle": "idle"}  # the board's pill -> this widget's group
# github.com over https or ssh, an ssh host alias (git@github.com-work:org/x) and ssh over 443 (ssh.github.com)
GITHUB_REMOTE = re.compile(r"(?:^|[@/])(?:ssh\.)?github\.com(?:-[\w.-]+)?(?::\d+)?[:/]", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ‪-‮⁦-⁩]")


def error_of(reason: str | None) -> str:
    """safe_git's fixed reason -> this widget's fixed error ("git failed" and anything unknown are "failed")."""
    return _FROM_SAFE_GIT.get(reason or "", ERROR_FAILED)


def clean_text(value: str, limit: int) -> str:
    """One line of at most `limit` characters, with control and bidi characters removed."""
    return _CONTROL.sub("", value).strip()[:limit]


# --- git --------------------------------------------------------------------------------------------------------------------
def parse_status(raw: bytes) -> dict:
    """`git status --porcelain=v2 --branch -z` -> {branch, detached, ahead, behind, staged, changed, untracked,
    conflicted}. `ahead` and `behind` are None without an upstream (or when it is gone). A file staged and then changed
    again counts in both staged and changed; an unmerged entry counts only as conflicted."""
    out = {"branch": None, "detached": False, "ahead": None, "behind": None, "staged": 0, "changed": 0, "untracked": 0,
           "conflicted": 0}
    fields = raw.split(b"\0")
    skip = False
    for field in fields:
        if skip:  # a rename's original path (its own NUL-separated field)
            skip = False
            continue
        if field.startswith(b"# "):
            header = field[2:].decode("utf-8", "replace")
            name, _, value = header.partition(" ")
            if name == "branch.head":
                if value == "(detached)":
                    out["detached"] = True
                else:
                    out["branch"] = clean_text(value, MAX_BRANCH) or None
            elif name == "branch.ab":
                match = re.fullmatch(r"\+(\d+) -(\d+)", value)
                if match:
                    out["ahead"], out["behind"] = int(match.group(1)), int(match.group(2))
        elif field[:2] in (b"1 ", b"2 ") and len(field) >= 4:
            index, worktree = field[2:3], field[3:4]
            out["staged"] += index != b"."
            out["changed"] += worktree != b"."
            skip = field[:2] == b"2 "
        elif field.startswith(b"u "):
            out["conflicted"] += 1
        elif field.startswith(b"? "):
            out["untracked"] += 1
    return out


def parse_worktrees(raw: bytes) -> int:
    """`git worktree list --porcelain -z` -> how many worktrees (the main one included)."""
    return sum(1 for field in raw.split(b"\0") if field.startswith(b"worktree "))


class OutOfTime(Exception):
    """The fetch's budget is spent, or the monitor is closing: start no more git or gh."""


class Budget:
    """One fetch's time left (wi-c review R1). safe_git.run makes two git calls (its config check, then the command),
    each with the timeout it is given, so a git step gets at most half of what is left; gh gets what is left. Every
    step also checks `closed`, so shutdown starts nothing more even inside one project."""

    def __init__(self, seconds: float, mono: Callable[[], float] = time.monotonic,
                 closed: threading.Event | None = None):
        self._mono = mono
        self._deadline = mono() + seconds
        self._closed = closed

    def left(self) -> float:
        if self._closed is not None and self._closed.is_set():
            raise OutOfTime("closed")
        left = self._deadline - self._mono()
        if left <= MIN_STEP_S:
            raise OutOfTime("budget")
        return left

    def git(self) -> float:
        return min(GIT_TIMEOUT_S, self.left() / 2)  # GIT_TIMEOUT_S read at call time

    def gh(self) -> float:
        return min(GH_TIMEOUT_S, self.left())


def git_info(path: str, budget: Budget | None = None) -> tuple[dict | None, str | None]:
    """(the parsed git state, None) or (None, a fixed error; "timeout" once the budget is spent). Never raises."""
    step = budget.git if budget is not None else (lambda: GIT_TIMEOUT_S)  # read at call time
    try:
        status = safe_git.run(path, list(STATUS_ARGS), step())
        if not status.ok:
            return None, error_of(status.reason)
        info = parse_status(status.out)
        worktrees = safe_git.run(path, list(WORKTREE_ARGS), step())
    except OutOfTime:
        return None, ERROR_TIMEOUT
    if not worktrees.ok:
        return None, error_of(worktrees.reason)
    info["worktrees"] = parse_worktrees(worktrees.out)
    return info, None


def has_github_remote(path: str, timeout: float | None = None) -> bool:
    """True when a remote's URL is on github.com (read through safe_git; no remote at all is a non-zero exit)."""
    answer = safe_git.run(path, list(REMOTE_ARGS), GIT_TIMEOUT_S if timeout is None else timeout)
    return answer.ok and any(GITHUB_REMOTE.search(line.partition(" ")[2]) for line in answer.text().splitlines())


# --- gh -----------------------------------------------------------------------------------------------------------------------
class GhMissing(Exception):
    """gh is not on PATH (or could not start)."""


GhRunner = Callable[[list, str, dict, float], bytes]  # (gh's arguments, cwd, env, timeout) -> stdout; raises on failure


def gh_env() -> dict[str, str]:
    """safe_git.hardened_env() (the allowlist, no inherited GIT_* or GH_* variable, git's -c overrides as
    GIT_CONFIG_COUNT/KEY/VALUE) plus APPDATA, where gh keeps its own login (`GitHub CLI\\hosts.yml`; git reads nothing
    there), and gh's quiet switches. No token is ever put in it."""
    env = safe_git.hardened_env()
    appdata = os.environ.get("APPDATA")
    if appdata:
        env["APPDATA"] = appdata
    env.update({"GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GH_SPINNER_DISABLED": "1", "NO_COLOR": "1",
                "GH_PAGER": "cat"})
    return env


def run_gh(args: list, cwd: str, env: dict, timeout: float) -> bytes:
    """The default runner: gh from its absolute path on the allowlisted PATH, an argument list, no shell, no window,
    stdin closed, stderr dropped, stdout to a file (a grandchild holding a pipe cannot hang the wait). GhMissing when gh
    is not found or cannot start; RuntimeError for a non-zero exit; TimeoutError after `timeout` (the tree is killed)."""
    found = shutil.which("gh", path=env.get("PATH"))
    if found is None:
        raise GhMissing()
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen([os.path.abspath(found), *args], cwd=cwd, stdout=out, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL, env=env, shell=False,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError:  # gh could not start
            raise GhMissing() from None
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            safe_git.launcher._kill_tree(proc)  # by its pid, the whole tree (never by image name)
            raise TimeoutError() from None
        if code != 0:
            raise RuntimeError("gh exited non-zero")
        out.seek(0)
        return out.read(MAX_GH_OUTPUT)


def parse_prs(raw: bytes) -> list[dict]:
    """gh's JSON -> [{number, title, draft}] (at most MAX_PRS, a title cut to MAX_TITLE). ValueError when the output is
    not a list of well-formed entries. The head branch gh names is checked but not served (the card does not show it)."""
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError("not a list")
    prs = []
    for item in data[:MAX_PRS]:
        if not isinstance(item, dict):
            raise ValueError("not an object")
        number, title, draft, head = item.get("number"), item.get("title"), item.get("isDraft"), item.get("headRefName")
        if (not isinstance(number, int) or isinstance(number, bool) or number <= 0 or not isinstance(title, str)
                or not isinstance(draft, bool) or not isinstance(head, str)):
            raise ValueError("a malformed entry")
        prs.append({"number": number, "title": clean_text(title, MAX_TITLE), "draft": draft})
    return prs


@dataclass
class _PrEntry:
    at: float
    prs: list | None
    reason: str | None


class PrCache:
    """Each project's PR answer, kept for `ttl_s` (a failure too, so a broken gh is not started every 30 s)."""

    def __init__(self, runner: GhRunner = run_gh, ttl_s: float = PR_TTL_S, mono: Callable[[], float] = time.monotonic):
        self._runner = runner
        self._ttl_s = ttl_s
        self._mono = mono
        self._lock = threading.Lock()
        self._entries: dict[str, _PrEntry] = {}

    def get(self, project_id: str, path: str, budget: Budget | None = None) -> tuple[list | None, str | None]:
        """The cached answer, or a fresh one. Out of budget: (None, "not checked"), not cached, so the next fetch asks."""
        now = self._mono()
        with self._lock:
            entry = self._entries.get(project_id)
            if entry is not None and now - entry.at < self._ttl_s:
                return entry.prs, entry.reason
        try:
            prs, reason = self._fetch(path, budget)
        except OutOfTime:
            return None, PRS_NOT_CHECKED
        with self._lock:
            self._entries[project_id] = _PrEntry(now, prs, reason)
        return prs, reason

    def keep_only(self, project_ids: Iterable[str]) -> None:
        """Forget the projects that are no longer listed."""
        wanted = set(project_ids)
        with self._lock:
            for gone in set(self._entries) - wanted:
                del self._entries[gone]

    def _fetch(self, path: str, budget: Budget | None) -> tuple[list | None, str | None]:
        if not has_github_remote(path, budget.git() if budget is not None else None):
            return None, PRS_NO_REMOTE
        timeout = budget.gh() if budget is not None else GH_TIMEOUT_S  # OutOfTime leaves here, before gh starts
        try:
            raw = self._runner(list(GH_ARGS), path, gh_env(), timeout)
            return parse_prs(raw), None
        except GhMissing:
            return None, PRS_GH_MISSING
        except Exception as exc:  # noqa: BLE001 - a failing or odd gh is "gh failed"; only the type is logged
            logger.warning("git: gh pr list failed (%s)", type(exc).__name__)
            return None, PRS_FAILED


# --- agents -----------------------------------------------------------------------------------------------------------------
AgentsCounter = Callable[[Sequence[str]], dict]  # repo ids -> {repo id: (counts | None, reason | None)}


def _walk(nodes, found: list) -> None:
    for node in nodes if isinstance(nodes, list) else ():
        if isinstance(node, Mapping):
            found.append(node)
            _walk(node.get("children"), found)


def agents_by_repo(view, repo_ids: Sequence[str]) -> dict[str, tuple[dict | None, str | None]]:
    """{repo id: ({running, waiting, idle}, None) | (None, reason)} from the live board (agents_api.live at privacy off,
    read-only; the answer stays in the backend: only the counts leave). A stale row (an idle parent kept for its live
    child) is not counted, as the board does."""
    from core.agents import agents_settings
    from core.agents import api as agents_api

    ids = list(repo_ids)
    if view is None:
        return {repo: (None, AGENTS_OFF) for repo in ids}
    try:
        board = agents_api.live(view, "off")
        with view._lock:  # read-only: the launches map changes under this lock
            launches = [item.get("data") for item in list(view.state().launches.values())]
    except Exception as exc:  # noqa: BLE001 - only the type is logged
        logger.warning("git: the agents board could not be read (%s)", type(exc).__name__)
        return {repo: (None, AGENTS_UNAVAILABLE) for repo in ids}
    wanted = set(ids)
    hashes: dict[str, set[str]] = {}
    for data in launches:
        if not isinstance(data, Mapping):
            continue
        repo, project = data.get("repo"), data.get("project")
        if isinstance(repo, str) and repo in wanted and agents_settings.valid_project_hash(project):
            hashes.setdefault(repo, set()).add(project)
    rows: list = []
    for group in board.get("groups", ()):
        _walk(group.get("runs") if isinstance(group, Mapping) else None, rows)
    per_hash: dict[str, dict[str, int]] = {}
    for row in rows:
        group = PILLS.get(row.get("pill"))
        project = row.get("project_hash")
        if row.get("stale") is True or group is None or not isinstance(project, str):
            continue
        counts = per_hash.setdefault(project, {"running": 0, "waiting": 0, "idle": 0})
        counts[group] += 1
    out: dict[str, tuple[dict | None, str | None]] = {}
    for repo in ids:
        if repo not in hashes:
            out[repo] = (None, AGENTS_NONE)
            continue
        total = {"running": 0, "waiting": 0, "idle": 0}
        for project in hashes[repo]:
            for key, value in per_hash.get(project, {}).items():
                total[key] += value
        out[repo] = (total, None)
    return out


# --- the source ---------------------------------------------------------------------------------------------------------------
class GitMonitor:
    """The git source's fetcher: `fetch()` -> the body of GET /api/git (without the cache envelope). `projects` returns
    the projects list's result (app.state.projects.get); `agents` counts per repo id. Never raises for one project's
    trouble: each gets its own fixed reasons."""

    def __init__(self, projects: Callable[[], object], agents: AgentsCounter, runner: GhRunner = run_gh,
                 pr_ttl_s: float = PR_TTL_S, mono: Callable[[], float] = time.monotonic):
        self._projects = projects
        self._agents = agents
        self.prs = PrCache(runner, pr_ttl_s, mono)
        self._mono = mono
        self._closed = threading.Event()
        self._busy = threading.Lock()

    def close(self, wait_s: float = CLOSE_WAIT_S) -> bool:
        """At shutdown: no git or gh starts after this, and the fetch in flight (on the refresher's daemon thread) is
        waited for, at most `wait_s`, so no git process still sits in a project folder (the demo removes its temp repos
        right after). True when nothing was left running."""
        self._closed.set()
        if self._busy.acquire(timeout=wait_s):
            self._busy.release()
            return True
        return False

    def fetch(self) -> dict:
        with self._busy:
            if self._closed.is_set():
                raise SourceUnavailable("closed")
            return self._fetch()

    def _fetch(self) -> dict:
        result = self._projects()
        projects = list(getattr(result, "projects", ()))
        self.prs.keep_only(project.id for project in projects)
        try:
            agents = self._agents([project.id for project in projects])
        except Exception as exc:  # noqa: BLE001 - only the type is logged
            logger.warning("git: the agents counts failed (%s)", type(exc).__name__)
            agents = {}
        budget = Budget(FETCH_BUDGET_S, self._mono, self._closed)  # once spent, the projects left say "timeout"
        rows = []
        for project in projects:
            if self._closed.is_set():  # shutting down: start nothing more (this answer is not stored anyway)
                break
            info, error = git_info(project.path, budget)
            if error is None:
                prs, prs_reason = self.prs.get(project.id, project.path, budget)
            else:
                prs, prs_reason = None, PRS_NOT_CHECKED
            counts, agents_reason = agents.get(project.id, (None, AGENTS_UNAVAILABLE))
            rows.append({"id": project.id, "name": project.name, "git": info, "error": error, "prs": prs,
                         "prs_reason": prs_reason, "agents": counts, "agents_reason": agents_reason})
        return {"projects": rows, "available": bool(rows), "reason": getattr(result, "reason", None)}
