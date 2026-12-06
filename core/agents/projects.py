"""Stage 3 A3b: what a project IS, as pure string functions (nothing here touches the file system).

A project is identified by the salted hash of its folder's CANONICAL text (`project_key`), never by the folder itself:
  * canonical: on a Windows-shaped path, `/` and `\\` are the same separator, repeated separators collapse, a trailing one
    goes, and case is folded; so `C:\\P\\x`, `c:/p/x/` and `C:\\\\P\\X` are one project. A POSIX path only collapses and
    strips separators (its case matters);
  * folded: a folder at any depth below `<root>\\.claude\\worktrees\\<name>` (the desktop app's side sessions) is the
    project `<root>`, so a side session shares its project's hash and label. The `.claude` and `worktrees` names match
    case-insensitively on Windows;
  * unusable (no project): a relative, current-drive-rooted (`\\x`) or drive-relative (`C:x`) path, or one with a `.` or
    `..` segment (what it names depends on links and the file system, which are never consulted: no path is resolved,
    opened or followed), a control character, or more than MAX_PATH_CHARS;
  * neither the path nor the worktree name is ever stored or logged: only `salt.hash(project_key(...))` is.

wi-p: MissionControl's own worktrees (the launcher's `mc-<id>` and a loop's `loop-<run>-<seq>`) sit outside every repo, at
`<worktrees root>\\h-<16 hex>\\<name>`, where `h-<16 hex>` is the launch repo's id with the colon a hyphen
(launcher.repo_dir_name). A `LaunchFold` knows that root and, through a callable, the current launch repos by folder id;
`launch_repo_path` turns a path at any depth below `<root>\\h-<id>\\<name>` into that repo's own folder, so the session
gets the repo's project (the same hash and label as the repo, and the launcher's run.launched `project`). The root and
each path are compared as canonical segments, exactly as above (case folded and separators collapsed on a Windows path,
case kept on a POSIX one). An id no launch repo has, the root itself, an h-folder with no name below it, a segment that is
not `h-` and 16 hex, or a sibling root sharing a prefix: the path is left as it is.

wi-q: a loop's eval and grader sessions run in `<store folder>\\launch\\loops\\<run id>\\work` (or below it). A `LoopFold`
(carried by the LaunchFold as `loops`) turns such a path into the loop repo's folder, so the session gets the loop row's
own project (loop_wiring._project_label hashes that same folder). Same segment rules; an unknown run id, a segment that is
not a UUID, the run folder itself, a sibling of `work`, a look-alike root or anything outside: left as it is.

Antigravity names its workspace as a `file://` URI (`workspace_uris` in its DB, `workspaceUris` in a subagent file):
`workspace_path` decodes the first one to the same kind of path, so a Claude session and an Antigravity run in the same
folder share one project. The value is hashed in memory, never opened, listed or stored.

Titles (`clean_title`): the opt-in `C` field. Control and format characters go, whitespace collapses, the text is cut to
TITLE_MAX characters, and secret-shaped parts are replaced (redaction). A title is never logged.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import unquote, urlsplit

from .redact import redact
from .schema import UUID_RX

MAX_PATH_CHARS = 4096
TITLE_MAX = 80
_DRIVE_RX = re.compile(r"[A-Za-z]:")
_ABS_DRIVE_RX = re.compile(r"[A-Za-z]:([\\/]|$)")  # match: a drive letter, then a separator or nothing (`C:` is a root)
_BAD_ESCAPE_RX = re.compile(r"%(?![0-9A-Fa-f]{2})")
_WIN_SEP_RX = re.compile(r"[\\/]+")
_POSIX_SEP_RX = re.compile(r"/+")
WORKTREES = (".claude", "worktrees")  # the side-session folder: <root>\.claude\worktrees\<name>


def _windows_shaped(text: str) -> bool:
    return bool(_DRIVE_RX.match(text)) or text.startswith(("\\\\", "//")) or "\\" in text


def _segments(text: str, fold: bool = True) -> tuple[str, list[str], str] | None:
    """(prefix, segments, separator) of a path, case folded on Windows (unless `fold` is False: A3c's suggestion keeps the
    folder's own case); None for something that is not a usable path."""
    if not isinstance(text, str) or not text or len(text) > MAX_PATH_CHARS:
        return None
    if any(unicodedata.category(c) in ("Cc", "Cf") for c in text):
        return None  # a control or invisible format character is not part of a folder name we trust
    if _windows_shaped(text):
        unc = text.startswith(("\\\\", "//"))
        if not unc and not _ABS_DRIVE_RX.match(text):
            return None  # relative (`a\b`), rooted on the current drive (`\a`) or drive-relative (`C:a`): no project
        parts = [p for p in _WIN_SEP_RX.split(text) if p]
        prefix, parts, sep = ("\\\\" if unc else "", [p.casefold() for p in parts] if fold else parts, "\\")
    elif text.startswith("/"):
        prefix, parts, sep = "/", [p for p in _POSIX_SEP_RX.split(text) if p], "/"
    else:
        return None  # a relative path names no project
    if any(p in (".", "..") for p in parts):
        return None  # what such a path names depends on links and the file system, which are never consulted
    return prefix, parts, sep


def _join(prefix: str, parts: list[str], sep: str) -> str:
    if sep == "\\" and not prefix and len(parts) == 1 and _DRIVE_RX.fullmatch(parts[0]):
        return parts[0] + "\\"  # a drive root keeps its separator
    return prefix + sep.join(parts)


def root_parts(prefix: str, parts: list[str]) -> int:
    """How many leading segments are the path's root, not folders: 0 under `/`, 1 for a drive (`c:`), 2 for a UNC
    `//server/share` (the server and the share)."""
    if prefix == "\\\\":
        return 2
    return 1 if parts and _DRIVE_RX.fullmatch(parts[0]) else 0


def worktree_root(parts: list[str], first: int = 1) -> int | None:
    """The index of the first `.claude` of a `.claude/worktrees/<name>` run with a name after it, at index `first` or
    later, or None. (`_segments` has already refused a path with a `.` or `..` segment.) The caller passes
    root_parts + 1: a worktree directly under a drive root, `/` or a UNC share has no project folder to fold into, so it
    stays its own project (fix round 4)."""
    for i in range(first, len(parts) - 2):
        if parts[i] == WORKTREES[0] and parts[i + 1] == WORKTREES[1] and parts[i + 2]:
            return i
    return None


def project_key_info(path) -> tuple[str | None, bool]:
    """(project_key(path), whether a side-session worktree was folded away)."""
    split = _segments(path)
    if split is None:
        return None, False
    prefix, parts, sep = split
    if not parts:
        return (prefix or None), False
    root = worktree_root(parts, root_parts(prefix, parts) + 1)
    if root is not None:
        parts = parts[:root]
    return _join(prefix, parts, sep), root is not None


def folded_root(path) -> tuple[str, list[str]] | None:
    """A3c: (prefix, segments) of the folder project_key hashes for `path` (the same checks, the same worktree fold), in
    the folder's OWN case, for a name suggestion. None when project_key would give no project. Pure string work."""
    split = _segments(path, fold=False)
    if split is None:
        return None
    prefix, parts, sep = split
    folded = [p.casefold() for p in parts] if sep == "\\" else parts
    root = worktree_root(folded, root_parts(prefix, parts) + 1)
    return prefix, (parts[:root] if root is not None else parts)


def host_path(path) -> bool:
    """A3d: True for an absolute Windows path on this computer's side (a drive path `C:\\x` or a UNC path), which is
    what a host folder looks like. An agent-mode session runs in a VM whose own folders are POSIX paths (`/sessions/...`);
    those name no project of the user's (pure string work: nothing is opened)."""
    return isinstance(path, str) and (bool(_ABS_DRIVE_RX.match(path)) or path.startswith(("\\\\", "//")))


def project_key(path) -> str | None:
    """The canonical text a project is hashed from: the folded, canonical form of a folder path. None when the value is
    not a usable absolute path (the run then has no project)."""
    return project_key_info(path)[0]


def project_hash_of(repo, hash_value) -> str | None:
    """Stage 5.1 SG (the widgets session's request): the project hash the agents code gives the folder `repo`, so a repo
    never launched from the dashboard can still be matched with its agents. It is exactly what the launcher stores as a
    launch's `project` (launcher.Launcher._repo_project) and what the transcript adapters store for a session there:
    `hash_value(project_key(repo))`, the same canonical text (case folded and separators collapsed on a Windows path, a
    trailing separator dropped, a side-session worktree folded into its project). Pure string work: nothing is
    resolved, so a symlink or junction is its own project, as everywhere else. `hash_value` is the collector's salted
    hash (Salt.hash): the salt never leaves the collector, so a caller in another process asks the collector. None
    when `repo` names no project (a relative path, `.` or `..`, a control character...)."""
    key = project_key(repo)
    return hash_value(key) if key is not None else None


LAUNCH_DIR_RX = re.compile(r"h-[0-9a-f]{16}")  # a launch repo's folder under the worktrees root (launcher.repo_dir_name)


class LaunchFold:
    """wi-p: MissionControl's worktrees root (its text, e.g. launcher.default_worktrees_root()) and `repos()` -> {launch
    repo folder id `h-<16 hex>`: that repo's folder path}, asked only for a path already inside the root. Pure string
    work: the root is never opened, listed or resolved, and nothing is stored.
    wi-q: `loops` (a LoopFold, or None) also folds a loop's work folder into the loop's repo."""

    def __init__(self, root, repos, loops: "LoopFold | None" = None):
        self.root = _segments(root)  # None: an unusable root folds nothing
        self.repos = repos
        self.loops = loops

    def repo_of(self, path) -> str | None:
        """The launch repo folder for a path at any depth below `<root>\\h-<id>\\<name>`, or (wi-q) the loop repo's
        folder for a path in a known loop's work folder, else None."""
        repo = self._worktree_repo(path)
        if repo is None and self.loops is not None:
            repo = self.loops.repo_of(path)
        return repo

    def _worktree_repo(self, path) -> str | None:
        if self.root is None:
            return None
        split = _segments(path)
        if split is None:
            return None
        prefix, parts, _ = split
        root_prefix, root, _ = self.root
        n = len(root)
        # the prefix ("" a drive, "\\\\" UNC, "/" POSIX) also tells the separator and case rules apart
        if prefix != root_prefix or len(parts) < n + 2 or parts[:n] != root:
            return None  # outside the root, a sibling sharing a prefix, the root itself or an h-folder with no name below
        if not LAUNCH_DIR_RX.fullmatch(parts[n]):
            return None
        return self.repos().get(parts[n])


LOOP_WORK_DIR = "work"  # loop_wiring._ensure_dirs: <loops root>\<run id>\work, the eval's fixed working folder


class LoopFold:
    """wi-q: a loop's eval and grader sessions run with their cwd in `<loops root>\\<run id>\\work` (or below it: a
    loop script's `mc-loop-scratch-slot-N`), where the loops root is the launcher's own `<store folder>\\launch\\loops`
    (launcher LAUNCH_DIR / loop_wiring.LOOPS_DIR). `runs()` -> {loop run id: the loop repo's folder}, the run records the
    loop wiring saved; it is asked only for a path already in a run's work folder. Pure string work, as LaunchFold: the
    root and the work folder are never opened, listed or resolved, and nothing is stored."""

    def __init__(self, root, runs):
        self.root = _segments(root)  # an unusable root (None) folds no loop folder
        self.runs = runs

    def run_of(self, path) -> str | None:
        """The loop run id of a path at any depth in `<root>\\<uuid>\\work` (the work folder itself included), else
        None. Pure string work: `runs()` is not asked."""
        if self.root is None:
            return None
        found = _segments(path)
        if found is None:
            return None
        head, segs, _ = found
        root_head, top, _ = self.root
        depth = len(top)
        # the same rules as LaunchFold: the prefix kind and every root segment must match (case folded on Windows)
        if head != root_head or len(segs) <= depth + 1 or segs[:depth] != top:
            return None  # outside, a look-alike root (loops2), the root itself or a run folder with nothing below
        if segs[depth + 1] != LOOP_WORK_DIR or not UUID_RX.fullmatch(segs[depth]):
            return None  # a sibling of work (exports, out, notes, temp...) or a folder that is not a run id
        return segs[depth]

    def repo_of(self, path) -> str | None:
        """The loop repo's folder for a path in a known run's work folder, else None (an unknown run id too)."""
        run = self.run_of(path)
        return self.runs().get(run) if run is not None else None


def loop_run_of(path, launch: "LaunchFold | None") -> str | None:
    """wi-q: the loop run id when `path` is in a loop's work folder (string work only), for the adapter's stat."""
    loops = launch.loops if launch is not None else None
    return loops.run_of(path) if loops is not None else None


def launch_repo_path(path, launch: "LaunchFold | None"):
    """wi-p: the launch repo's folder when `path` is in one of its MissionControl worktrees (and that folder names a
    project), else `path` unchanged. The caller then hashes and suggests from the returned text as before."""
    if launch is None:
        return path
    repo = launch.repo_of(path)
    return repo if repo is not None and project_key(repo) is not None else path


def workspace_path(value) -> str | None:
    """The first `file://` URI of Antigravity's workspace list (a JSON-ish list in the DB, a list in a subagent file, or
    one URI) as a path, else None. Only decoded: never opened, listed or stored."""
    if isinstance(value, (list, tuple)):
        first = value[0] if value else None
    elif isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            import json
            try:
                items = json.loads(text)
            except (ValueError, RecursionError):
                return None
            first = items[0] if isinstance(items, list) and items else None
        else:
            # a comma list only when every item is a file: URI (review R5): a comma is legal inside one URI's path
            pieces = [piece.strip() for piece in text.split(",")]
            many = len(pieces) > 1 and all(piece.lower().startswith("file:") for piece in pieces)
            first = (pieces[0] if many else text) or None
    else:
        return None
    if not isinstance(first, str) or len(first) > MAX_PATH_CHARS:
        return None
    try:
        parts = urlsplit(first)
    except ValueError:
        return None
    if parts.scheme.lower() != "file" or parts.query or parts.fragment or _BAD_ESCAPE_RX.search(parts.path):
        return None
    try:
        path = unquote(parts.path, errors="strict")
    except UnicodeDecodeError:
        return None
    if _DRIVE_RX.fullmatch(parts.netloc):
        return parts.netloc + path  # file://c:/x (a common malformed form)
    if parts.netloc and parts.netloc.lower() != "localhost":
        return "\\\\" + parts.netloc + path.replace("/", "\\")  # file://server/share/x: a UNC path (hashed, never opened)
    if re.match(r"/[A-Za-z]:", path):
        path = path[1:]  # file:///c:/x -> c:/x
    return path or None


def clean_title(value) -> tuple[str | None, int]:
    """(the title as kept, redaction hits). None for anything that is not a non-empty string after cleaning."""
    if not isinstance(value, str) or not value:
        return None, 0
    text = unicodedata.normalize("NFKC", value[:4 * TITLE_MAX])
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c for c in text
                   if unicodedata.category(c) != "Cf")
    text = " ".join(text.split())
    if not text:
        return None, 0
    text, hits = redact(text)
    text = text[:TITLE_MAX].strip()
    return (text or None), hits
