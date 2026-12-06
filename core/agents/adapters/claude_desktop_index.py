"""Claude desktop app session index adapter: Claude-Data/<profile>/claude-code-sessions/**/local_*.json -> run.info events.

The desktop app keeps one JSON file per Code-tab session. It is the only source of session-to-session family links (side
sessions, forks, start chains) and of the desktop session id that A4's click-to-jump needs. It is undocumented and app-private,
so this adapter degrades gracefully: a missing folder means "source absent" (counted, not an error).

  * Read scope: ONLY `<profile>/claude-code-sessions/<up to MAX_DEPTH folders>/local_<uuid>.json` under the Claude-Data folder.
    The profile folder itself is never listed (it holds the app's sign-in data: config.json, buddy-tokens.json, Local Storage):
    the adapter lists Claude-Data's top level to find profile names, then stats `<profile>/claude-code-sessions` directly.
    Inside claude-code-sessions, other files (scheduled-tasks.json, archived-sessions.idx, ...) may be listed but are never
    opened. Every open re-checks the scope (scope_ok), refuses links and shares DELETE. Files over MAX_BYTES are skipped.
  * Allowlist (X§9.1): sessionId, cliSessionId, model, effort, permissionMode, createdAt, lastActivityAt, completedTurns,
    isArchived, spawnedFrom.{sessionId, sideSession, wakeParent}, startChain.{depth, firstSessionId}, forkedFromSessionId,
    lastFocusedAt (5.2: when the user last switched into the chat, a time only; kept as run.info.last_focused_ts, read by
    Your turn alone: a chat opened at or after its turn end counts as seen. A non-integer, a negative, an out-of-range or
    a far-future value, past now + FOCUS_AHEAD_S, is dropped and counted as bad_focus; absent or null is simply absent).
    5.2 SY: lineageDetached, read as a flag only (a strict true; lineageDetachedBy and any other value are dropped):
    a side session moved to top level ("Detach to top level") keeps its spawnedFrom, so with the flag the adapter drops
    that parent link (and its sideSession and wakeParent), and the session is top level everywhere. Nothing new is stored.
    Titles, reports, summaries, snapshots, MCP config, paths and branches are dropped in memory and counted.
  * 5.2 WF (a click back into the Claude window): focus_now(app) records that a Claude app's window just came to the
    front (core/agents/foreground.py). At the next poll, the chat open in that app, the one with the newest lastFocusedAt
    among its sessions (the main index for "claude", the enterprise roots for "claude-3p"), gets a focus MARK at that
    moment; its run.info then carries last_focused_ts = the later of the file's value and the mark. Marks are kept in the
    adapter's persisted state (so a restart emits nothing twice), only for sessions still on disk, and dropped once the
    file's own value catches up. Only times and desktop ids: nothing from the foreground read is kept.
    A3b: with the user's titles opt-in ON (and only then), `title` is kept too, cleaned (projects.clean_title), as
    run.info.title with content_level "opt-in:title"; the event's native key then digests a SALTED hash of it, never the
    text. Turning the opt-in off empties the parse cache, so the next poll emits the sessions without it.
  * Ids: the desktop session id `local_<uuid>` is stored AS IS only if it fully matches DESKTOP_ID_RX (it is an id, not
    content; A4 builds `claude://claude.ai/epitaxy/local_<id>` from it). The file's own sessionId must equal its file name.
    `cliSessionId` (a UUID) gives the run id with the transcript adapter's rule, so all sources land on one run.
  * Events: one `run.info` per session state (deterministic id = run id + digest of what is stored), ts = lastActivityAt.
    Family links: spawnedFrom -> link "side-session", forkedFromSessionId -> link "fork" (a fork wins); parent_run_id and
    root_run_id are set in the envelope when the related session's file was seen (its cliSessionId), and the desktop ids are
    always in the data so projections can resolve links that arrive later.
"""

import hashlib
import json
import logging
import os
import re
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from .. import projects, schema
from ..cursor import Cursor
from ..redact import VERSION as REDACTION_VERSION
from ..salt import Salt
from ..sanitize import Sanitizer
from ..store import ms_to_ts, to_ts, utc_now
from . import _fileio

log = logging.getLogger("core.agents.adapters.claude_desktop_index")

SOURCE_KIND = "claude.desktop-index"
AGENT_KIND = "claude-code"
ADAPTER_VERSION = "1.4.0"  # 1.1.0 (A3b): the opt-in title; 1.2.0 (A3d): extra roots (the enterprise install);
# 1.3.0 (5.2 focus-seen): lastFocusedAt -> run.info.last_focused_ts (5.2 WF's window marks use the same key: no new field)
# 1.4.0 (5.2 SY): lineageDetached (a flag, read only): a detached side session keeps no spawnedFrom parent (no new field)
MAX_BYTES = 2 * 1024 * 1024
MAX_DEPTH = 4  # folders below claude-code-sessions (observed: <account>/<org>/)
MAX_FILES = 5000
RACY_S = 2.0  # a cached read is not trusted while the file's mtime is this recent (same-size rewrites, S6)
REREAD_S = 60.0  # ...and every file is re-read at least this often anyway
EXTRA_EVERY_S = 30.0  # A3d: the extra roots' entries are listed and loaded at most this often (the agent-mode roots
# themselves are found every 30 s; measured: their 261 entries every 10 s cost ~0.2 % of a core); the main index: every poll
EXTRA_REREAD_S = 900.0  # A3d: ...an extra root's entry (measured: 261 agent-mode entries re-read every 60 s cost ~1.2 %
# of a core; a changed size, mtime or file index is still read at once, and a racy mtime is never trusted)
SESSIONS_DIR = "claude-code-sessions"
FOCUS_AHEAD_S = 60  # 5.2: a lastFocusedAt past now + 60 s (the app and this code share one clock) is a clock jump or a
# planted value: dropped and counted, so it can never block the real, smaller focus times that follow (the tracker keeps
# the largest; fix round F1)
FOCUS_APPS = ("claude", "claude-3p")  # 5.2 WF: foreground.APP_CLAUDE, foreground.APP_CLAUDE_3P (a test checks they match)
MARK_MAX_AGE_S = 60.0  # 5.2 WF: a requested mark not resolved within this long (the index could not be read) is dropped
SHARED_RECENT_S = 6 * 3600.0  # 5.2 WF review 1: an enterprise session active or focused this recently makes a click back
# into "claude.exe" ambiguous (the two installs share one executable), so it marks nothing
ENTERPRISE_ROOTS = ("3p:",)  # 5.2 WF review 2: the roots of the Claude-3p install (not .claude-desktop-lab's "lab:")

_SEG = r"[A-Za-z0-9_.-]{1,100}"
FILE_RX = re.compile(r"local_[0-9a-f-]{36}\.json")
SEG_RX = re.compile(_SEG)
SCOPE_RX = re.compile(rf"{_SEG}/{SESSIONS_DIR}(?:/{_SEG}){{0,{MAX_DEPTH}}}/local_[0-9a-f-]{{36}}\.json")
# A3d: the extra roots' scopes, relative to their base folder (Claude-3p, or ~/.claude-desktop-lab)
CODE_TAB_RX = re.compile(rf"{SESSIONS_DIR}(?:/{_SEG}){{0,{MAX_DEPTH}}}/local_[0-9a-f-]{{36}}\.json")
AGENT_MODE_RX = re.compile(r"local-agent-mode-sessions/[0-9a-f]{8}/[0-9a-f]{8}/local_[0-9a-f-]{36}\.json")
LAYOUTS = {"code-tab": CODE_TAB_RX, "agent-mode": AGENT_MODE_RX}

ALLOWED = frozenset({"sessionId", "cliSessionId", "model", "effort", "permissionMode", "createdAt", "lastActivityAt",
                     "completedTurns", "isArchived", "spawnedFrom", "startChain", "forkedFromSessionId",
                     "lastFocusedAt"})
ALLOWED = ALLOWED | {"lineageDetached"}  # 5.2 SY: a flag only (lineageDetachedBy is dropped)
ALLOWED_SPAWNED = frozenset({"sessionId", "sideSession", "wakeParent"})
ALLOWED_CHAIN = frozenset({"depth", "firstSessionId"})
SUGGEST_FIELDS = ("cwd", "worktreePath")  # A3c: read as text for the in-memory suggestion book only (never kept)


def scope_ok(rel: str, root: "IndexRoot | None" = None) -> bool:
    """True if the posix path relative to the Claude-Data folder (or, for an extra root, to its base folder, by that
    root's layout) is a file this adapter may open."""
    rx = SCOPE_RX if root is None else LAYOUTS[root.layout]
    return bool(rx.fullmatch(rel)) and ".." not in rel.split("/")


@dataclass(frozen=True)
class IndexRoot:
    """A3d: an extra session-index root. `layout` "code-tab": <base>/claude-code-sessions/<up to MAX_DEPTH folders>/
    local_<uuid>.json (Claude-3p's and .claude-desktop-lab's own Code tab); "agent-mode": the org folders that `orgs()`
    returns (claude_3p.RootWatch), each holding local_<uuid>.json entries. Every run from it has `agent_kind`; a cwd that
    is not a host (Windows) path suggests nothing when `host_paths_only`."""
    key: str
    base: Path
    layout: str
    agent_kind: str
    orgs: object = None  # agent-mode: () -> [claude_3p.OrgDir]
    host_paths_only: bool = True
    instance: str | None = None  # A3d: run.info.instance ("enterprise"): which install the entry belongs to


@dataclass
class Batch:
    events: list
    cursor: object = None


@dataclass
class Stats:
    polls: int = 0
    source_absent: int = 0  # polls that found no claude-code-sessions folder at all
    files_seen: int = 0
    files_read: int = 0
    unchanged_files: int = 0
    skipped_large: int = 0
    skipped_extra: int = 0
    malformed: int = 0
    vanished: int = 0
    read_errors: int = 0
    scope_violations: int = 0
    dropped_fields: int = 0
    hardlinked: int = 0
    invalid_ids: int = 0  # a desktop id or cli id that fails its pattern, or a sessionId that is not the file name
    unresolved_links: int = 0
    bad_focus: int = 0  # 5.2: a lastFocusedAt that is not an epoch-ms integer in range (and at most 60 s ahead). Counted
    # once per parse, so a re-read of the same file (REREAD_S, a titles opt-in toggle emptying the cache) counts it again
    focus_requests: int = 0  # 5.2 WF: focus_now calls (a Claude window came to the front)
    focus_marks: int = 0  # 5.2 WF: ...that marked the app's open chat
    focus_no_chat: int = 0  # 5.2 WF: ...that found no session of that app with a lastFocusedAt (nothing marked)
    focus_expired: int = 0  # 5.2 WF: ...dropped unresolved after MARK_MAX_AGE_S
    focus_ambiguous: int = 0  # 5.2 WF: ..."claude" while the enterprise install was recently used (nothing marked)
    focus_uncertain: int = 0  # 5.2 WF: ...a chat made after the last switch (the open chat is unknown; nothing marked)
    bad_marks: int = 0  # 5.2 WF: a persisted mark that is not a (desktop id, ts at most FOCUS_AHEAD_S ahead): dropped
    events: Counter = field(default_factory=Counter)
    errors: Counter = field(default_factory=Counter)

    def as_counts(self, sanitizer: Sanitizer | None = None) -> dict[str, int]:
        out = {k: v for k, v in vars(self).items() if isinstance(v, int)}
        out.update({f"events.{k}": v for k, v in sorted(self.events.items())})
        out.update({f"errors.{k}": v for k, v in sorted(self.errors.items())})
        if sanitizer is not None:
            out["other_values"] = sanitizer.other
            out["redaction_hits"] = sanitizer.hits
        return out


@dataclass(frozen=True)
class _Info:
    desktop_id: str
    run_id: str
    data: dict  # schema run.info data, reduced values only
    parent: str | None  # desktop id of the parent
    link: str | None
    root: str | None
    ts: str | None
    mtime_ns: int = 0  # the file's modification time: part of the native key, so an A -> B -> A revert is a new event
    kind: str = AGENT_KIND  # the agent kind (A3d: claude-code-3p for the enterprise install's roots)
    source: str = ""  # 5.2 WF: the IndexRoot key it was read under ("" for the main index): which install it belongs to


def _desktop_id(value) -> str | None:
    return value if isinstance(value, str) and schema.DESKTOP_ID_RX.fullmatch(value) else None


class ClaudeDesktopIndexAdapter:
    def __init__(self, root: Path, salt: Salt, *, clock=utc_now, max_bytes: int = MAX_BYTES, wall=time.time,
                 mono=time.monotonic, titles=None, suggest=None, extra_roots=()):
        self.root = Path(root)  # the Claude-Data folder (injectable)
        self.extra_roots = tuple(extra_roots)  # A3d: [IndexRoot], the enterprise install's index folders
        # A3c: suggest(project_hash, folder) -> None, the collector's in-memory suggestion book. The session's `cwd` and
        # `worktreePath` are read for it ONLY, as text: hashed like a transcript cwd, never opened, stored or put in an event.
        self.suggest = suggest
        self.launch_fold = None  # wi-p: projects.LaunchFold (the collector's): a worktree path suggests its launch repo
        self.salt = salt
        self.clock = clock
        self.max_bytes = max_bytes
        self.sanitizer = Sanitizer(salt)
        self.stats = Stats()
        self._cache: dict[str, tuple] = {}  # rel -> (stat signature, parsed reduced info, read at); memory only
        self.state_id = salt.cursor_id(f"{SOURCE_KIND}:state")
        self._reemit: set[str] = set()  # run ids whose current run.info must be emitted again (after a wipe)
        self.wall, self.mono = wall, mono
        self._extra = None  # A3d: (due, the extra roots' listing, the titles switch, their loaded entries)
        self.titles = titles or (lambda: False)  # A3b: the user's titles opt-in; OFF by default
        self._titles_on = False  # the opt-in the cached parses were made under
        self._reemit_all = False  # after a title purge: every session's current run.info once more (A3b)
        self._pending: dict[str, tuple] = {}  # 5.2 WF: app kind -> (its mark's ts, when it was asked: epoch s), to resolve
        self._marks: dict[str, str] = {}  # 5.2 WF: desktop id -> its focus mark (a ts); also in the persisted state

    def focus_now(self, app: str, at: float | None = None) -> bool:
        """5.2 WF: a Claude app's window just came to the front. The chat open in it is marked focused at `at` (epoch
        seconds: the wall time the watch's dwell ended (5.2 WD); None: now) at the next poll, which the collector
        runs at once. `app`: "claude" or "claude-3p" (anything else: ignored, False). An `at` past now + FOCUS_AHEAD_S
        (a clock jump) is ignored too."""
        if app not in FOCUS_APPS:
            return False
        now = self.clock().timestamp()
        when = now if at is None else at
        if not isinstance(when, (int, float)) or when > now + FOCUS_AHEAD_S or when != when:
            return False
        self.stats.focus_requests += 1
        # (the mark's time, when it was asked for): fix round 1, a request expires on the second, not on the click time
        self._pending[app] = (to_ts(datetime.fromtimestamp(when, timezone.utc)), now)
        if app == "claude-3p":
            self._extra = None  # the enterprise roots are listed and loaded again at that poll (they are cached 30 s)
        return True

    def forget_emitted(self, run_ids=()) -> None:
        """After a wipe: emit the current run.info again for these runs only (the collector passes the LIVE runs). Every
        other session stays wiped: what was emitted is in the persisted state, which a wipe keeps (S4)."""
        self._reemit = set(run_ids)
        self._extra = None  # the extra roots are loaded again at the next poll

    def titles_purged(self) -> None:
        """A3b: the collector purged every stored title. The next poll emits every session's current run.info again,
        so turning titles on again (even before that poll) brings the titles back: the store fills a purged one in."""
        self._reemit_all = True
        self._cache.clear()
        self._extra = None  # A3d: the extra roots' cached entries may hold titles too

    # --- discovery ---------------------------------------------------------------------------------------------------------
    @staticmethod
    def _entries(path) -> list:
        try:
            with os.scandir(path) as it:
                return sorted(it, key=lambda e: e.name)
        except OSError:
            return []

    @staticmethod
    def _real_dir(entry_or_path) -> bool:
        try:
            st = os.lstat(entry_or_path.path if hasattr(entry_or_path, "path") else entry_or_path)
        except OSError:
            return False
        return not _fileio.is_link(st) and os.path.isdir(entry_or_path.path if hasattr(entry_or_path, "path")
                                                         else entry_or_path)

    def discover(self) -> list[tuple[str, str]]:
        """[(rel, path)] of local_*.json files in scope. Never lists a profile folder's own contents."""
        found: list[tuple[str, str]] = []
        any_sessions = False
        for profile in self._entries(self.root):
            if not SEG_RX.fullmatch(profile.name) or not self._real_dir(profile):
                continue
            sessions = os.path.join(profile.path, SESSIONS_DIR)  # stat it directly: the profile folder is never listed
            if not self._real_dir(sessions):
                continue
            any_sessions = True
            stack = [(sessions, f"{profile.name}/{SESSIONS_DIR}", 0)]
            while stack:
                folder, rel, depth = stack.pop()
                for entry in self._entries(folder):
                    if not SEG_RX.fullmatch(entry.name):
                        continue
                    child = f"{rel}/{entry.name}"
                    if FILE_RX.fullmatch(entry.name):
                        try:
                            if entry.is_file(follow_symlinks=False):
                                found.append((child, entry.path))
                        except OSError:
                            pass
                    elif depth < MAX_DEPTH and self._real_dir(entry):
                        stack.append((entry.path, child, depth + 1))
        if not any_sessions:
            self.stats.source_absent += 1
        found.sort()
        if len(found) > MAX_FILES:
            self.stats.skipped_extra += len(found) - MAX_FILES
            found = found[:MAX_FILES]
        return found

    def discover_extra(self) -> list[tuple[str, str, "IndexRoot"]]:
        """A3d: [(rel, path, root)] of local_*.json files under the extra roots, rel relative to the root's base. An
        agent-mode org folder is listed for names only (it also holds memory, settings and session folders, which are
        never opened); a Code-tab folder is walked like Claude-Data's, at most MAX_DEPTH folders deep."""
        found: list[tuple[str, str, IndexRoot]] = []
        for root in self.extra_roots:
            if root.layout == "agent-mode":
                for org in (root.orgs() if root.orgs is not None else []):
                    if not _fileio.chain_ok(org.chain):
                        continue
                    for entry in self._entries(org.path):
                        rel = f"{org.rel}/{entry.name}"
                        if FILE_RX.fullmatch(entry.name) and scope_ok(rel, root):
                            try:
                                if entry.is_file(follow_symlinks=False):
                                    found.append((rel, entry.path, root))
                            except OSError:
                                pass
                continue
            sessions = os.path.join(root.base, SESSIONS_DIR)
            if not self._real_dir(root.base) or not self._real_dir(sessions):
                continue
            stack = [(sessions, SESSIONS_DIR, 0)]
            while stack:
                folder, rel, depth = stack.pop()
                for entry in self._entries(folder):
                    if not SEG_RX.fullmatch(entry.name):
                        continue
                    child = f"{rel}/{entry.name}"
                    if FILE_RX.fullmatch(entry.name):
                        try:
                            if entry.is_file(follow_symlinks=False):
                                found.append((child, entry.path, root))
                        except OSError:
                            pass
                    elif depth < MAX_DEPTH and self._real_dir(entry):
                        stack.append((entry.path, child, depth + 1))
        return sorted(found, key=lambda f: (f[2].key, f[0]))

    def _open(self, rel: str, path, root: "IndexRoot | None" = None):
        if not scope_ok(rel, root):
            self.stats.scope_violations += 1
            raise PermissionError("outside the read scope")
        if root is not None:  # A3d (review R5): every folder from the root's base down to the file, again, before the open
            parts = rel.split("/")[:-1]
            if not _fileio.chain_ok([Path(root.base), *(Path(root.base).joinpath(*parts[:i + 1])
                                                        for i in range(len(parts)))]):
                self.stats.scope_violations += 1
                raise PermissionError("a link or junction on the path")
        _fileio.lstat_file(path)
        return _fileio.open_shared_read(path)

    # --- reading -----------------------------------------------------------------------------------------------------------
    def _load(self, rel: str, path, root: "IndexRoot | None" = None) -> _Info | None:
        try:
            before = _fileio.lstat_file(path)
        except FileNotFoundError:
            self.stats.vanished += 1
            return None
        except OSError as error:
            self.stats.read_errors += 1
            log.warning("desktop index stat error: %s", type(error).__name__)
            return None
        signature = (before.st_size, before.st_mtime_ns, before.st_dev, before.st_ino)
        key = rel if root is None else f"{root.key}|{rel}"
        cached = self._cache.get(key)
        # trust the cache only for the same signature, an mtime older than RACY_S (a same-size rewrite in one clock tick
        # keeps the signature) and a read less than REREAD_S ago (S6)
        if cached is not None and cached[0] == signature and self.wall() - before.st_mtime_ns / 1e9 >= RACY_S \
                and self.mono() - cached[2] < (REREAD_S if root is None else EXTRA_REREAD_S):
            self.stats.unchanged_files += 1
            return cached[1]
        info = None
        if before.st_nlink > 1:  # a hard link: another name for some other file
            self.stats.hardlinked += 1
        elif before.st_size > self.max_bytes:
            self.stats.skipped_large += 1
        else:
            info = self._read(rel, path, before.st_mtime_ns, root)
            if info is not None and root is not None:
                info = replace(info, source=root.key)  # 5.2 WF: which install it was read under
        self._cache[key] = (signature, info, self.mono())
        return info

    def _read(self, rel: str, path, mtime_ns: int = 0, root: "IndexRoot | None" = None) -> _Info | None:
        try:
            with self._open(rel, path, root) as handle:
                raw = handle.read(self.max_bytes + 1)
        except FileNotFoundError:
            self.stats.vanished += 1
            return None
        except OSError as error:
            self.stats.read_errors += 1
            log.warning("desktop index read error: %s", type(error).__name__)
            return None
        if len(raw) > self.max_bytes:
            self.stats.skipped_large += 1
            return None
        self.stats.files_read += 1
        try:
            doc = json.loads(raw, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            self.stats.malformed += 1
            return None
        del raw
        if not isinstance(doc, dict):
            self.stats.malformed += 1
            return None
        if self.suggest is not None:
            self._suggest(doc, root)
        allowed = ALLOWED | {"title"} if self._titles_on else ALLOWED
        self.stats.dropped_fields += sum(1 for key in doc if key not in allowed)
        kept = {key: doc[key] for key in allowed if key in doc}  # titles (unless opted in), reports, snapshots dropped HERE
        del doc
        if root is None:
            return self._parse(rel, kept, mtime_ns)
        return self._parse(rel, kept, mtime_ns, root.agent_kind, root.instance)

    def _suggest(self, doc: dict, root: "IndexRoot | None" = None) -> None:
        """A3c: each folder the session names (cwd, worktreePath) -> its project hash (projects.project_key, the fold
        included: a side session's worktree names its project) -> the suggestion book. Text only, then dropped.
        A3d: under an extra root, only a host (Windows) path suggests anything (an agent-mode VM folder names nothing)."""
        for key in SUGGEST_FIELDS:
            value = doc.get(key)
            if root is not None and root.host_paths_only and not projects.host_path(value):
                continue
            value = projects.launch_repo_path(value, self.launch_fold)  # wi-p: a MissionControl worktree -> its repo
            folder = projects.project_key(value) if isinstance(value, str) else None
            if folder is not None:
                self.suggest(self.salt.hash(folder), value)

    def _parse(self, rel: str, rec: dict, mtime_ns: int = 0, kind: str = AGENT_KIND,
               instance: str | None = None) -> _Info | None:
        san = self.sanitizer
        desktop_id = _desktop_id(rec.get("sessionId"))
        cli = rec.get("cliSessionId")
        cli = cli.lower() if isinstance(cli, str) else None
        if desktop_id is None or rel.rsplit("/", 1)[-1] != f"{desktop_id}.json" or cli is None \
                or not schema.UUID_RX.fullmatch(cli):
            self.stats.invalid_ids += 1
            return None
        spawned = rec.get("spawnedFrom") if isinstance(rec.get("spawnedFrom"), dict) else {}
        chain = rec.get("startChain") if isinstance(rec.get("startChain"), dict) else {}
        self.stats.dropped_fields += sum(1 for k in spawned if k not in ALLOWED_SPAWNED)
        self.stats.dropped_fields += sum(1 for k in chain if k not in ALLOWED_CHAIN)
        fork = _desktop_id(rec.get("forkedFromSessionId"))
        spawn = _desktop_id(spawned.get("sessionId"))
        for raw, ok in ((rec.get("forkedFromSessionId"), fork), (spawned.get("sessionId"), spawn),
                        (chain.get("firstSessionId"), _desktop_id(chain.get("firstSessionId")))):
            if raw is not None and ok is None:
                self.stats.invalid_ids += 1
        if san.flag(rec.get("lineageDetached")) is True:
            spawn = None  # 5.2 SY: moved to top level ("Detach to top level"): no side-session parent, wherever it came from
        parent, link = (fork, "fork") if fork else ((spawn, "side-session") if spawn else (None, None))
        root = _desktop_id(chain.get("firstSessionId"))
        data = {
            "desktop_id": desktop_id,
            "model": san.text(rec.get("model"), schema.MODEL_RX, "model"),
            "effort": san.enum(rec.get("effort"), schema.EFFORT, "effort"),
            "permission_mode": san.enum(rec.get("permissionMode"), schema.PERMISSION_MODE, "permission_mode"),
            "archived": san.flag(rec.get("isArchived")),
            "completed_turns": san.integer(rec.get("completedTurns")),
            "created_ts": ms_to_ts(rec.get("createdAt")),
            "last_activity_ts": ms_to_ts(rec.get("lastActivityAt")),
            "last_focused_ts": self._focus(rec.get("lastFocusedAt")),
            "parent_desktop_id": parent, "parent_link": link, "root_desktop_id": root,
            "chain_depth": san.integer(chain.get("depth"), 0, 1000),
            "side_session": san.flag(spawned.get("sideSession")) if spawn else None,
            "wake_parent": san.flag(spawned.get("wakeParent")) if spawn else None,
            "instance": instance,  # A3d: set by the root (never read from the file)
        }
        if self._titles_on and "title" in rec:
            title, hits = projects.clean_title(rec.get("title"))
            san.hits += hits
            data["title"] = title
        data = {k: v for k, v in data.items() if v is not None}
        ts = data.get("last_activity_ts") or data.get("created_ts")
        return _Info(desktop_id, schema.make_run_id(kind, cli), data, parent, link, root, ts, mtime_ns, kind)

    def _focus(self, value) -> str | None:
        """5.2: lastFocusedAt (epoch ms) as a ts, or None. Absent or null: None, not counted. Anything else that is not an
        integer in the store's range (store.MIN_TS on: a negative is out of it) and at most now + FOCUS_AHEAD_S (a bool, a
        float, a string, a negative, a far-future or out-of-range one): None, counted as bad_focus."""
        if value is None:
            return None
        ok = type(value) is int and value <= (self.clock().timestamp() + FOCUS_AHEAD_S) * 1000
        ts = ms_to_ts(value) if ok else None
        if ts is None:
            self.stats.bad_focus += 1
        return ts

    # --- polling -------------------------------------------------------------------------------------------------------------
    def poll(self, get_cursor=None, *, force_flush: bool = False):
        """Yield at most one Batch(run.info events, state cursor) per poll. The state (persisted with the events, kept by a
        wipe) holds the native key last emitted per desktop session, so only a CHANGE is emitted, and a wipe stays wiped."""
        self.stats.polls += 1
        get_cursor = get_cursor or (lambda cursor_id: None)
        try:
            cur = get_cursor(self.state_id)
            last = dict((cur.extra.get("last") or {}) if cur else {})
            before = {"last": last}
            if cur and cur.extra.get("focus"):
                before["focus"] = cur.extra.get("focus")
            self._load_marks(before.get("focus"))
            entries = self._poll()
            reemit, reemit_all = self._reemit, self._reemit_all
            # A3d (the idle budget, measured: 261 entries built and validated every 10 s cost ~0.65 % of one core): the
            # change key is computed first; an event is built only for an entry that changed (or must be re-emitted)
            fresh = [self._event(*entry) for entry in entries
                     if reemit_all or last.get(entry[0].desktop_id) != entry[1] or entry[0].run_id in reemit]
            state = {"last": {entry[0].desktop_id: entry[1] for entry in entries}}  # only sessions still on disk
            if self._marks:
                state["focus"] = dict(sorted(self._marks.items()))  # 5.2 WF: kept with the events (a restart keeps them)
            self._reemit, self._reemit_all = set(), False  # cleared only once built (review L4: a failure keeps them)
        except Exception as error:
            self.stats.errors[type(error).__name__] += 1
            log.warning("desktop index poll error: %s", type(error).__name__)
            return
        if fresh or state != before:
            yield Batch(fresh, Cursor(self.state_id, SOURCE_KIND, "-", 0, 0, "-", 0, 0, state))

    def _poll(self) -> list[tuple]:
        """[(info, change key, envelope, now)] for every entry on disk; no event is built here."""
        titles = bool(self.titles())
        if titles != self._titles_on:  # the opt-in changed: every cached parse was made under the other rule
            self._titles_on = titles
            self._cache.clear()
        listing = [(rel, path, None) for rel, path in self.discover()]
        now_mono = self.mono()
        if self.extra_roots and (self._extra is None or now_mono >= self._extra[0] or titles != self._extra[2]):
            extra = self.discover_extra()
            room = max(0, MAX_FILES - len(listing))
            if len(extra) > room:
                self.stats.skipped_extra += len(extra) - room
                extra = extra[:room]
            extra_infos = []
            for rel, path, root in extra:
                self.stats.files_seen += 1
                info = self._load(rel, path, root)
                if info is not None:
                    extra_infos.append(info)
            self._extra = (now_mono + EXTRA_EVERY_S, extra, titles, extra_infos)
        extra, extra_infos = (self._extra[1], self._extra[3]) if self.extra_roots and self._extra else ([], [])
        live_keys = {rel if root is None else f"{root.key}|{rel}" for rel, _, root in listing + extra}
        for key in list(self._cache):
            if key not in live_keys:
                del self._cache[key]
        infos: list[_Info] = []
        for rel, path, root in listing:
            self.stats.files_seen += 1
            info = self._load(rel, path, root)
            if info is not None:
                infos.append(info)
        self._resolve_marks(infos, extra_infos)
        infos += extra_infos
        self._prune_marks(infos, {rel.rsplit("/", 1)[-1][:-len(".json")] for rel, _p, _r in listing + extra})
        by_desktop = {info.desktop_id: info.run_id for info in infos}
        now = to_ts(self.clock())
        out = []
        for info in infos:
            mark = self._marks.get(info.desktop_id)
            if mark is not None:  # 5.2 WF: the later of the file's focus and the window mark (a copy: the cache is shared)
                info = replace(info, data={**info.data, "last_focused_ts": mark})
            parent_run = by_desktop.get(info.parent) if info.parent else None
            root_run = by_desktop.get(info.root) if info.root else None
            if (info.parent and parent_run is None) or (info.root and root_run is None):
                self.stats.unresolved_links += 1
            link = info.link if parent_run else None
            envelope = {"parent": parent_run, "link": link, "root": root_run or info.run_id}
            reduced = dict(info.data)
            if reduced.get("title") is not None:
                reduced["title"] = self.salt.hash(reduced["title"])  # the digest never sees the text (A3b)
            digest = hashlib.sha256(json.dumps([reduced, envelope], sort_keys=True).encode()).hexdigest()[:16]
            key = f"{info.mtime_ns}:{digest}"  # S3: change-sensitive (a revert to an earlier state is a new event)
            out.append((info, key, envelope, now))
        return out

    # --- 5.2 WF: the window marks ------------------------------------------------------------------------------------------
    def _load_marks(self, persisted) -> None:
        """Merge the persisted marks (the state cursor's "focus") into memory, the later time winning. A value that is not
        a desktop id -> ts at most FOCUS_AHEAD_S ahead is dropped and counted (a planted or clock-jumped state)."""
        if not isinstance(persisted, dict):
            return
        limit = to_ts(datetime.fromtimestamp(self.clock().timestamp() + FOCUS_AHEAD_S, timezone.utc))
        for desktop_id, ts in persisted.items():
            if _desktop_id(desktop_id) is None or not isinstance(ts, str) or not schema.TS_RX.fullmatch(ts) \
                    or ts > limit:
                self.stats.bad_marks += 1
                continue
            if ts > self._marks.get(desktop_id, ""):
                self._marks[desktop_id] = ts

    def _resolve_marks(self, main: list, extra: list) -> None:
        """Each pending focus_now: the app's open chat (the newest file lastFocusedAt among its sessions, the desktop id
        breaking a tie) gets a mark at the request's time. "claude": the main index; "claude-3p": the enterprise roots."""
        if not self._pending:
            return
        now = self.clock().timestamp()
        for app, (at, asked) in sorted(self._pending.items()):
            if now - asked > MARK_MAX_AGE_S:
                self.stats.focus_expired += 1
                continue
            if app == "claude" and self._enterprise_recent(extra, now):
                self.stats.focus_ambiguous += 1  # review 1: the same claude.exe may be the enterprise window
                continue
            pool = main if app == "claude" else [i for i in extra if i.source.startswith(ENTERPRISE_ROOTS)]
            pool = [i for i in pool if i.data.get("archived") is not True]  # review 3: an archived chat is not open
            focused = [(i.data["last_focused_ts"], i.desktop_id) for i in pool if i.data.get("last_focused_ts")]
            if not focused:
                self.stats.focus_no_chat += 1
                continue
            newest, open_chat = max(focused)
            if any(i.data.get("created_ts", "") > newest and i.data.get("parent_link") != "side-session" for i in pool):
                self.stats.focus_uncertain += 1  # review 3: a chat made after the last switch may be the one on screen
                continue
            if at > self._marks.get(open_chat, ""):
                self._marks[open_chat] = at
            self.stats.focus_marks += 1
        self._pending = {}

    @staticmethod
    def _enterprise_recent(extra: list, now: float) -> bool:
        """Review 1: the enterprise install runs the same claude.exe as the main app (A3d: Claude-3p holds no executable),
        so a "claude" window may be either. While any enterprise session was active or focused within SHARED_RECENT_S,
        a click back is ambiguous and marks nothing (Your turn shows when in doubt)."""
        limit = to_ts(datetime.fromtimestamp(now - SHARED_RECENT_S, timezone.utc))
        return any(i.data.get("instance") == "enterprise"
                   and max(i.data.get("last_activity_ts") or "", i.data.get("last_focused_ts") or "") >= limit
                   for i in extra)

    def _prune_marks(self, infos: list, on_disk: set) -> None:
        """A mark is kept only for a session still on disk (review 7: a file that failed to load this poll keeps its
        mark) whose file's own focus is older than it (else it says nothing)."""
        if not self._marks:
            return
        own = {i.desktop_id: i.data.get("last_focused_ts") or "" for i in infos}
        self._marks = {d: ts for d, ts in self._marks.items() if d in on_disk and ts > own.get(d, "")}

    def _event(self, info, key: str, envelope: dict, now: str) -> dict:
        event = schema.build_event(
            "run.info", agent_kind=info.kind, native_key=f"{info.run_id}:{key}", ts=info.ts or now,
            observed_ts=now, run_id=info.run_id, data=dict(info.data), source_kind=SOURCE_KIND,
            adapter_version=ADAPTER_VERSION, attribution="record", parent_run_id=envelope["parent"],
            root_run_id=envelope["root"], link=envelope["link"], redaction_version=REDACTION_VERSION,
            content_level=schema.TITLE_LEVEL if info.data.get("title") is not None else "none")
        self.stats.events["run.info"] += 1
        return event


def _reject_constant(_name):
    raise ValueError("non-finite number")
