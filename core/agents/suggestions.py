"""Stage 3 A3c: folder-name suggestions for unnamed projects, kept in the collector's MEMORY ONLY.

A project is a salted hash of its folder (core/agents/projects.py); Settings -> Projects shows an unnamed one as `#a1b2c3`.
While the collector reduces a folder to that hash (a transcript `cwd`, a desktop-index `cwd` / `worktreePath`, an
Antigravity workspace URI), it also offers the folder's own name as a suggestion: the user approved this on 2026-11-17 with
these limits, which this module and its callers keep:

  * memory only: a bounded map (MAX_ENTRIES, oldest first out) in the collector process. Never written to the store, the
    settings file, a log or any other file; nothing here logs, and the counts in `stats` are numbers only;
  * only the last segment of the FOLDED root (the folder project_key hashes, so a side-session worktree suggests its
    project's name), never a full path, a drive, a server or a share name, never a home folder (a folder directly under
    any `Users`, `Users$`, `home` or `Documents and Settings` folder at any depth, local, UNC or WSL: that segment is a
    user name), never an unfolded worktree's own name, and only if it passes agents_settings.clean_label
    unchanged (so it could be stored as a label as it is) and has nothing secret-shaped in it (redaction finds nothing);
  * served only to a signed request that says privacy is `off` (the collector's `/suggestions` route), capped in count;
  * a suggestion becomes a name only when the user accepts it, through the existing signed `/settings` route.

No path is ever opened, listed, resolved or followed here: the work is on the text only.
"""

from __future__ import annotations

import threading
from collections import Counter, OrderedDict

from . import projects
from .agents_settings import clean_label, valid_project_hash
from .redact import redact

MAX_ENTRIES = 512  # hashes kept (the oldest noted goes first)
MAX_ANSWER = 512  # suggestions one answer carries (each at most 40 characters: LABEL_TEXT_RX)
# Folders whose children are user names (compared case-folded, at ANY depth: a drive's Users folder, Unix and macOS
# home folders, /var's home, a share's users$ folder, WSL's home, a mounted drive's Users folder and old Windows'
# "Documents and Settings"; tests/test_agents_a3c.py has each shape). A project folder that really is named like that loses its suggestion: a miss, never a
# user name shown (review R2).
HOME_PARENTS = frozenset({"users", "users$", "home", "documents and settings"})
WORKTREE_PARTS = (".claude", "worktrees")  # compared case-folded


def _is_home(parts: list[str]) -> bool:
    """True when the folder sits directly in a folder of user homes (its own name is then a user name)."""
    return len(parts) >= 2 and parts[-2].casefold() in HOME_PARENTS


def _unfolded_worktree(parts: list[str]) -> bool:
    """True when a `.claude/worktrees/<name>` run is left in the folded root (the fold skips a worktree directly under a
    drive or share root): its last segment would be the worktree's own name, not a project's (review R3)."""
    folded = [p.casefold() for p in parts]
    return any(folded[i:i + 2] == list(WORKTREE_PARTS) for i in range(len(folded) - 2))


def derive(path) -> str | None:
    """The suggestion for a folder path, or None. See the module rules."""
    root = projects.folded_root(path)
    if root is None:
        return None
    prefix, parts = root
    if len(parts) <= projects.root_parts(prefix, parts):
        return None  # a drive root, `/` or a UNC `\\server\share`: no folder of its own to name
    if _is_home(parts) or _unfolded_worktree(parts):
        return None
    name = clean_label(parts[-1])
    if name is None or name != parts[-1]:
        return None  # characters a label may not hold (or a name cut short would not be the folder's name)
    if redact(name)[1]:
        return None  # secret-shaped
    return name


class SuggestionBook:
    """hash -> suggestion, bounded, thread-safe (the writer thread notes, the channel's handler thread answers)."""

    def __init__(self, cap: int = MAX_ENTRIES):
        self.cap = cap
        self._map: OrderedDict[str, str] = OrderedDict()
        self._lock = threading.Lock()
        self.stats: Counter = Counter()  # noted, unclean, evicted, cleared (numbers only)

    def note(self, project_hash, path) -> None:
        """Remember the suggestion for `path` under `project_hash` (the salted hash of projects.project_key(path)).
        A path with no clean suggestion is counted and forgotten at once."""
        if not valid_project_hash(project_hash):
            return
        name = derive(path)
        if name is None:
            self.stats["unclean"] += 1
            return
        with self._lock:
            self._map[project_hash] = name
            self._map.move_to_end(project_hash)
            while len(self._map) > self.cap:
                self._map.popitem(last=False)
                self.stats["evicted"] += 1
        self.stats["noted"] += 1

    def answer(self, privacy) -> dict[str, str]:
        """The suggestions for a request at `privacy`: every one known (the newest MAX_ANSWER) at `off`, else none."""
        if privacy != "off":
            return {}
        with self._lock:
            items = list(self._map.items())
        return dict(items[-MAX_ANSWER:])

    def clear(self) -> None:
        """A salt reset: every hash is a stale one now."""
        with self._lock:
            self._map.clear()
        self.stats["cleared"] += 1

    def __len__(self) -> int:
        with self._lock:
            return len(self._map)
